"""Local control plane. SSH credentials are only accepted with a same-origin session token."""

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
from urllib.parse import urlsplit, parse_qs

from . import views
from .core import environment, ops, pipeline, targets
from .core.model import DeployConfig, LOCAL_DIR, PORT, VPS_DIR, PROJECT

WEB = Path(__file__).resolve().parent / "web"
PUBLIC = PROJECT / "dashboard/public"
STATIC = {
    "/hyper-mark.svg": (PUBLIC / "hyper-mark.svg", "image/svg+xml"),
    "/geist-bold.woff2": (PUBLIC / "fonts/geist/Geist-Bold.woff2", "font/woff2"),
    "/geist-mono.woff2": (
        PUBLIC / "fonts/geist-mono/geist-mono-latin-400-normal.woff2",
        "font/woff2",
    ),
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "application/javascript"),
    **{
        "/vendor/" + name: ("vendor/" + name, "application/javascript")
        for name in (
            "react-18.3.1.production.min.js",
            "react-dom-18.3.1.production.min.js",
        )
    },
}


def resolve(data):
    saved = targets.get(data.get("id")) if data.get("id") else None
    if data.get("id") and not saved:
        raise ValueError("找不到保存的目标")
    cfg = DeployConfig.parse({**(saved or {}), **data})
    if saved and (cfg.id != saved["id"] or cfg.app_dir != saved["app_dir"]):
        raise ValueError("目标地址、端口或目录变动，请添加新目标")
    if cfg.scope == "runtime" and saved:
        for name in ("port", "domain", "dash_user"):
            setattr(cfg, name, saved[name])
        cfg.dash_password = ""
    return cfg


class Handler(BaseHTTPRequestHandler):
    timeout = 15
    server_version = "HyperFlyLauncher"
    sys_version = ""

    def log_message(self, *args):
        pass

    def _headers(self, code, kind, size=None):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.end_headers()

    def _json(self, value, code=200):
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        self._headers(code, "application/json", len(body))
        self.wfile.write(body)

    def _error(self, reason, status=400):
        self._json(dict(ok=False, error=reason), status)

    def _allowed(self):
        host = self.headers.get("Host")
        return (
            self.headers.get_all("Host") == [host]
            and host
            in (
                f"127.0.0.1:{self.server.server_port}",
                f"localhost:{self.server.server_port}",
            )
            and self.headers.get_all("Origin", []) in ([], [f"http://{host}"])
            and self.headers.get_all("Sec-Fetch-Site", [])
            in ([], ["same-origin"], ["none"])
        )

    def _token(self, token):
        return (
            isinstance(token, str)
            and token.isascii()
            and hmac.compare_digest(token, self.server.token)
        )

    def do_GET(self):
        if not self._allowed():
            return self._error("仅限本机同源访问", 403)
        if self.path in STATIC:
            name, mime = STATIC[self.path]
            body = (WEB / name).read_bytes()
            self._headers(200, mime, len(body))
            self.wfile.write(body)
            return
        if self.path == "/api/meta":
            return self._json(
                dict(
                    token=self.server.token,
                    localDir=LOCAL_DIR,
                    localPort=PORT,
                    vpsDir=VPS_DIR,
                    targets=[views.target(row) for row in targets.load()],
                )
            )
        if self.path.startswith("/api/events/"):
            path = urlsplit(self.path)
            if not self._token(parse_qs(path.query).get("token", [None])[0]):
                return self._error("会话过期", 403)
            job = self.server.queue.jobs.get(path.path.removeprefix("/api/events/"))
            if not job:
                return self._error("任务不存在", 404)
            self._headers(200, "text/event-stream")
            try:
                for item in job.stream():
                    ev = views.event(item)
                    line = (
                        "data: "
                        + json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
                        if ev
                        else ": keepalive"
                    )
                    self.wfile.write((line + "\n\n").encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            return
        return self._error("资源不存在", 404)

    def do_POST(self):
        if not self._allowed() or not self._token(self.headers.get("X-Launcher-Token")):
            return self._error("会话过期，请重新打开 Launcher", 403)
        if self.headers.get_content_type() != "application/json":
            return self._error("请求类型无效")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 32768:
                raise ValueError("请求长度无效")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("配置无效")
            result = self._post(data)
        except Exception as exc:
            return self._error(pipeline.message(exc))
        self._json(result)

    def _post(self, data):
        queue = self.server.queue
        if self.path.startswith("/api/ops/") or self.path == "/api/targets/remove":
            if not data.get("id"):
                raise ValueError("请选择运维目标")
            cfg = resolve(
                {key: data[key] for key in ("id", "confirm_runtime") if key in data}
            )
            if self.path == "/api/ops/status":
                return views.status(ops.status(cfg))
            if self.path == "/api/ops/logs":
                return views.detail(ops.run(cfg, data, logs=True))
            if self.path == "/api/ops/action":
                with queue.reserve():
                    return views.detail(ops.run(cfg, data))
            if self.path == "/api/targets/remove":
                with queue.reserve():
                    targets.remove(cfg.id)
                return {"ok": True}
        cfg = resolve(data)
        if self.path == "/api/environment/audit":
            return views.audit(environment.audit(cfg))
        if self.path in ("/api/environment/prepare", "/api/deploy"):
            phase = "deploy" if self.path == "/api/deploy" else "prepare"
            if phase == "deploy" and not data.get("id") and cfg.scope != "all":
                raise ValueError("首次发布请选择完整部署")
            return {"jobId": queue.start(cfg, phase)["jobId"]}
        raise ValueError("无效操作")


def create_server(port=8798):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.token = secrets.token_urlsafe(32)
    srv.queue = pipeline.Queue()
    return srv
