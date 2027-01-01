"""Loopback Dashboard. Single-account controls require explicit server opt-in."""

from argparse import ArgumentParser
import gzip
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import secrets
from select import select
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fly.model import MANUAL_ACTIONS, integer, keys, validate_manual
from fly.precision import decimal
from fly.replay import load_json
from fly.strategies import STRATEGIES
from .board import Board
from . import accounts, auth, settings
from .secrets import WrappingKey
from .mapper import receipt
from .routes import ROUTES, filters
from .decisions import _text


STREAM_SECONDS = 3
log = logging.getLogger(__name__)

_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


def _command(raw):
    data = load_json(raw.decode("utf-8"))
    if isinstance(data, dict) and data.get("action") in ("close", "cancel"):
        action = data["action"]
        keys(
            data,
            "action revision confirmed planId accountVersion"
            + (" orderId" if action == "cancel" else ""),
        )
        if data["confirmed"] is not True:
            raise ValueError
        params = dict(plan_id=data["planId"], account_version=data["accountVersion"])
        if action == "cancel":
            params["order_id"] = data["orderId"]
        validate_manual(dict(action=MANUAL_ACTIONS[action], **params))
        return action, integer(data["revision"]), params
    keys(data, "action revision", "confirmed strategy")
    action = data["action"]
    if action not in ("start", "pause", "resume", "stop", "switch"):
        raise ValueError
    if action in ("stop", "switch"):
        if data.get("confirmed") is not True:
            raise ValueError
    elif "confirmed" in data:
        raise ValueError
    if action == "switch":
        if data.get("strategy") not in STRATEGIES:
            raise ValueError
    elif "strategy" in data:
        raise ValueError
    return (
        action,
        integer(data["revision"]),
        ({"strategy": data["strategy"]} if action == "switch" else {}),
    )


def _static_files(directory):
    """Freeze the built UI for this release. Request paths never reach the filesystem."""
    web = Path(directory).resolve(strict=True)
    files = {}
    for path in web.rglob("*"):
        name = path.relative_to(web)
        if not (
            str(name) in ("index.html", "hyper-mark.svg")
            or (name.parts[0] == "assets" and path.suffix in (".js", ".css", ".svg"))
            or (name.parts[0] == "fonts" and path.suffix == ".woff2")
        ):
            continue
        if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
            raise ValueError("INVALID_STATIC_FILE")
        files["/" + name.as_posix()] = (_TYPES[path.suffix], path.read_bytes())
    if "/index.html" not in files:
        raise ValueError("MISSING_DASHBOARD_BUILD")
    files["/"] = files["/index.html"]
    return files


def _gzip_allowed(header):
    for item in header.split(","):
        name, sep, option = item.strip().lower().partition(";")
        if name.strip() != "gzip":
            continue
        if not sep:
            return True
        quality = re.fullmatch(r"q=(0(?:[.][0-9]{0,3})?|1(?:[.]0{0,3})?)", option.strip())
        return bool(quality and float(quality[1]) > 0)
    return False


class _Handler(BaseHTTPRequestHandler):
    server_version = "HyperFly"
    sys_version = ""
    timeout = 5
    site = None

    def log_message(self, *args):
        # Do not log arbitrary paths, headers, request bodies or exception data.
        pass

    def _send(self, status, payload, *, cookie=None):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        # Keep control tokens out of compression. Streams must flush each frame.
        compress = (
            status == 200
            and len(body) >= 512
            and self.path.partition("?")[0]
            in ("/api/positions", "/api/decisions", "/api/position", "/api/decision")
            and _gzip_allowed(self.headers.get("Accept-Encoding", ""))
        )
        if compress:
            body = gzip.compress(body, compresslevel=3, mtime=0)
        self._reply(status, "application/json; charset=utf-8", body, compressed=compress, cookie=cookie)

    def _reply(self, status, content_type, body, policy="default-src 'none'", *,
               compressed=False, download=None, cookie=None):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", content_type)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if status == 429 and self.path == "/api/session/login":
            self.send_header("Retry-After", "60")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        if compressed:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if status != 204:
            self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", policy)
        if status == 405:
            self.send_header("Allow", "GET")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        if code == 501:
            return self._send(405, {"error": "READ_ONLY"})
        return self._send(code, {"error": "INVALID_REQUEST"})

    def _allowed(self, *, write=False):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host")
        # A top-level link from the Launcher crosses ports or domains. Allow
        # only the built landing page, never a cross-site API fetch or iframe.
        landing = (
            self.path.partition("?")[0] in ("/", "/index.html")
            and self.headers.get_all("Sec-Fetch-Mode", []) == ["navigate"]
            and self.headers.get_all("Sec-Fetch-Dest", []) == ["document"]
        )
        origins = self.headers.get_all("Origin", [])
        expected = f"http://{host}"
        # Caddy overwrites this header with a constant for its configured
        # HTTPS site. Keep the browser Origin untouched and compare it here.
        proxy = self.headers.get_all("X-HyperFly-Origin", [])
        if proxy:
            if len(proxy) != 1 or not re.fullmatch(r"https://[a-z0-9.-]+", proxy[0]):
                return False
            expected = proxy[0]
        return (
            host in hosts
            and len(self.headers.get_all("Host", [])) == 1
            and (
                landing or self.headers.get_all("Sec-Fetch-Site", []) in ([], ["none"], ["same-origin"])
            )
            and (origins == [expected] or (not write and not origins))
        )

    def _session_valid(self):
        return self.site is None or self.server.sessions.valid(self.site, self.session_token)

    def _session_context(self):
        self.site, self.client_ip = auth.proxy(self.headers)
        self.session_token = auth.cookie_token(self.headers)

    def _session_change(self):
        if self.site is None:
            return self._send(403, {"error": "当前入口未启用网页登录"})
        try:
            data = load_json(self._json_body(1024).decode("utf-8"))
            if self.path == "/api/session/logout":
                if data != {}:
                    raise ValueError
                self.server.sessions.revoke(self.session_token)
                return self._send(200, {"ok": True}, cookie=auth.cookie(""))
            status, cookie = self.server.sessions.login(
                self.site, self.client_ip, self.session_token, data,
            )
        except (ValueError, RecursionError, TimeoutError):
            return self._send(400, {"error": "请检查登录信息"})
        if status == 429:
            return self._send(429, {"error": "尝试次数过多，请稍后再试"})
        if status == 401:
            return self._send(401, {"error": "账号或密码错误"})
        return self._send(200, {"ok": True}, cookie=cookie)

    def do_GET(self):
        if not self._allowed():
            return self._send(403, {"error": "FORBIDDEN"})
        try:
            path = urlsplit(self.path)
            if path.scheme or path.netloc or path.fragment:
                return self._send(404, {"error": "NOT_FOUND"})
            if path.path.startswith("/api/"):
                self._session_context()
                if path.path == "/api/session" and not path.query:
                    return self._send(200, {
                        "required": self.site is not None, "authenticated": self._session_valid(),
                    })
                if not self._session_valid():
                    return self._send(401, {"error": "请先登录"})
                if path.path == "/api/session/check":
                    if self.site is None:
                        return self._send(403, {"error": "FORBIDDEN"})
                    return self._reply(204, "application/json", b"")
            route = path.path.removeprefix("/api/")
            if not path.path.startswith("/api/") or route not in ROUTES:
                asset = getattr(self.server, "assets", {}).get(path.path)
                if asset:
                    return self._reply(200, *asset, policy=_POLICY)
                return self._send(404, {"error": "NOT_FOUND"})
            token = getattr(self.server, "control_token", None)
            query = filters(route, path.query, bool(token))
        except ValueError:
            return self._send(400, {"error": "INVALID_REQUEST"})
        try:
            if route in ("account", "credential-wrap-key"):
                if not token:
                    return self._send(405, {"error": "READ_ONLY"})
                result = (accounts.public(self.server.root) if route == "account"
                          else self.server.wrapper.public())
                return self._send(200, result)
            strategy = query.get("strategy", "aggressive")
            board = getattr(self.server, "boards", {}).get(strategy)
            if board is None or board.root != self.server.root:
                board = Board(self.server.root, token, strategy=strategy)
            if route == "root-prompt":
                if self.server.root.is_symlink():
                    raise FileNotFoundError
                return self._reply(
                    200, "text/markdown; charset=utf-8", settings.root_prompt(board.out, strategy),
                    download=f"HyperFly-{strategy}-Root-Prompt.md",
                )
            if route == "events":
                return self._events(board, query)
            data = board.get(route, query, force=route in ("dashboard", "exposure"))
            if data is None:
                return self._send(404, {"error": "NOT_FOUND"})
            return self._send(200, data)
        except FileNotFoundError:
            return self._send(404, {"error": "NO_ACCOUNT"})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            log.warning("dashboard.read_failed route=%s reason=%s", route, type(exc).__name__)
            return self._send(503, {"error": "SNAPSHOT_UNAVAILABLE"})

    def _events(self, board, query):
        # One latest-state stream, independent of page/filters. No per-client
        # backlog. Reconnection always starts with the complete current header.
        if not board.streams.acquire(blocking=False):
            return self._send(503, {"error": "STREAM_LIMIT"})
        started = False
        try:
            current = board.get("status", query)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            started = True
            self.close_connection = True
            self.wfile.write(b"retry: 3000\n")
            previous, heartbeat, seq = None, 0, 0
            while True:
                if not self._session_valid():
                    self.wfile.write(b"event: expired\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                # As in the previous HyperEcho orders stream and Poly-Fight,
                # initialise once, then publish changed fields and a visible
                # heartbeat. A gap in the connection sequence forces a new base.
                patch = {
                    k: v
                    for k, v in current.items()
                    if k != "now" and (previous is None or v != previous.get(k))
                }
                # Optional status fields disappear from normal snapshots. SSE
                # must clear a displayed warning explicitly on its falling edge.
                if previous and "modelAlert" in previous and "modelAlert" not in current:
                    patch["modelAlert"] = None
                now = monotonic()
                if patch:
                    event = "status" if previous is None else "delta"
                    seq += 1
                    message = dict(patch, now=current["now"], sequence=seq)
                    data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode())
                    previous = current
                elif now >= heartbeat:
                    self.wfile.write(f"event: heartbeat\ndata: {current['now'] or 0}\n\n".encode())
                if patch or now >= heartbeat:
                    self.wfile.flush()
                    heartbeat = now + 12
                # A closed tab or view change releases the stream slot immediately.
                if select([self.connection], [], [], STREAM_SECONDS)[0]:
                    return
                current = board.get("status", query)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            if not started:
                raise
        except Exception as exc:
            if not started:
                raise
            log.warning("dashboard.stream_interrupted reason=%s", type(exc).__name__)
            # Once HTTP headers are sent a read or socket failure ends the
            # stream. EventSource retries with a fresh authenticated request.
        finally:
            board.streams.release()

    def _json_body(self, limit):
        lengths = self.headers.get_all("Content-Length", [])
        if (
            len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get_content_type() != "application/json"
            or self.headers.get_all("Transfer-Encoding")
            or len(lengths) != 1
            or not re.fullmatch("[1-9][0-9]{0,3}", lengths[0])
            or int(lengths[0]) > limit
        ):
            raise ValueError
        body = self.rfile.read(int(lengths[0]))
        if len(body) != int(lengths[0]):
            raise ValueError
        return body

    def do_POST(self):
        token = getattr(self.server, "control_token", None)
        session_action = self.path in ("/api/session/login", "/api/session/logout")
        if not token and not session_action:
            return self._send(405, {"error": "READ_ONLY"})
        if not self._allowed(write=True):
            return self._send(403, {"error": "FORBIDDEN"})
        try:
            self._session_context()
        except ValueError:
            return self._send(403, {"error": "FORBIDDEN"})
        if session_action:
            return self._session_change()
        if not self._session_valid():
            return self._send(401, {"error": "请先登录"})
        if self.path not in ("/api/control", "/api/settings", "/api/account"):
            return self._send(404, {"ok": False, "error": "无效的控制接口"})
        supplied = self.headers.get_all("X-HyperFly-Token", [])
        if (
            len(supplied) != 1
            or not supplied[0].isascii()
            or not hmac.compare_digest(supplied[0], token)
        ):
            return self._send(403, {"ok": False, "error": "控制会话无效，请刷新页面"})
        try:
            body = self._json_body(8192 if self.path == "/api/account" else 1024)
            if self.path == "/api/account":
                request = accounts.parse(load_json(body.decode("utf-8")))
            elif self.path == "/api/settings":
                revision, profiles, general, wave_mode = settings.parse_patch(load_json(body.decode("utf-8")))
            else:
                action, revision, params = _command(body)
        except (ValueError, RecursionError, TimeoutError):
            if self.path == "/api/account":
                return self._send(400, {"error": "请检查账户设置和凭证格式"})
            if self.path == "/api/settings":
                return self._send(400, {"error": "请检查风险上限、复盘条件和波浪辅助设置"})
            return self._send(400, {"ok": False, "error": "操作、风格、状态版本或确认信息无效"})
        if self.path == "/api/account":
            return self._account(request)
        try:
            from fly import control

            if self.server.root.is_symlink():
                raise OSError
            if self.path == "/api/settings":
                engine = control.view(self.server.root)
                if not engine["online"]:
                    return self._send(503, {"error": "交易服务离线，请稍后重试"})
                if wave_mode is not None and engine.get("wave_settings") != 1:
                    return self._send(409, {"error": "请先升级模拟引擎，再调整波浪辅助"})
                if engine.get("profile_leverage") != 2 and any(
                    decimal(p["exposure_multiple"]) > 5 for p in profiles.values()
                ):
                    return self._send(409, {"error": "请先升级模拟引擎，再提高最大名义敞口"})
                result = settings.update(self.server.root, revision, profiles, general, wave_mode)
                for board in self.server.boards.values():
                    board.invalidate()
                return self._send(200, result)
            status = control.submit(self.server.root, action, revision, **params)
            for board in getattr(self.server, "boards", {}).values():
                board.invalidate()
            result = receipt(status, token)
        except ValueError as exc:
            if self.path == "/api/settings":
                if str(exc) == "STALE_SETTINGS":
                    return self._send(409, {"error": "参数已在其他页面修改，请重新加载"})
                if str(exc) == "EXPOSURE_EXCEEDS_CONTRACT":
                    return self._send(400, {"error": "最大名义敞口超过合约上限，请核对最新设置"})
                if str(exc) == "WAVE_REQUIRES_PLAN_MODE":
                    return self._send(400, {"error": "仅计划模式支持波浪辅助设置"})
                return self._send(503, {"error": "配置暂不可用，请重新加载"})
            message = _text(str(exc))
            if type(exc) is not ValueError or not re.search("[\u4e00-\u9fff]", message):
                message = "交易状态已变化，请刷新后重试"
            return self._send(409, {"ok": False, "error": message})
        except Exception as exc:
            if self.path == "/api/settings":
                log.warning("dashboard.save_failed route=settings reason=%s", type(exc).__name__)
                return self._send(503, {"error": "无法确认保存结果，请重新加载"})
            return self._send(503, {"ok": False, "error": "无法确认指令状态，请刷新查看"})
        return self._send(202, result)

    def _account(self, request):
        # Do not queue duplicate paid verifications on double click or across tabs.
        if not self.server.account_guard.acquire(blocking=False):
            return self._send(429, {"error": "账户设置正在验证，请稍后重试"})
        try:
            result = accounts.update(self.server.root, request, self.server.wrapper)
        except Exception as exc:
            status, message = accounts.failure(exc)
            log.warning("dashboard.account_failed action=%s status=%d reason=%s",
                        request["action"], status, type(exc).__name__)
            return self._send(status, {"error": message})
        finally:
            self.server.account_guard.release()
        return self._send(200, result)


def create_server(root, port=8786, *, static=None, control=False):
    # The Dashboard can be deployed before the first paper engine start.
    path = Path(root)
    if path.is_symlink() or (control and path.parent.is_symlink()):
        raise ValueError("INVALID_SESSION_DIRECTORY")
    path = path.resolve(strict=static is None and not control)
    assets = _static_files(static) if static is not None else {}
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    server.root = path
    server.assets = assets
    server.sessions = auth.Sessions()
    server.control_token = secrets.token_urlsafe(32) if control else None
    server.wrapper = WrappingKey() if control else None
    server.account_guard = Lock()
    server.boards = {
        key: Board(path, server.control_token, strategy=key)
        for key in (("aggressive",) if control else STRATEGIES)
    }
    return server


def main():
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True, help="Paper session directory")
    parser.add_argument("--port", type=int, default=8786)
    parser.add_argument("--static", type=Path, help="Built Dashboard client directory")
    parser.add_argument("--control", action="store_true", help="Enable single-account operator commands")
    args = parser.parse_args()
    pending = (
        (args.static is not None or args.control)
        and args.root.parent.is_dir()
        and not args.root.exists()
    )
    if not (pending or args.root.is_dir()) or not 1 <= args.port <= 65535:
        parser.error("Expected a paper directory and a valid port")
    with create_server(args.root, args.port, static=args.static, control=args.control) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
