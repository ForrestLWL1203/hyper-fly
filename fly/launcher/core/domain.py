"""Update only HyperFly's site in a shared VPS Caddyfile.

This module also runs as a short-lived helper on the VPS. Existing sites,
credentials and command diagnostics stay on that host.
"""

import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from tempfile import NamedTemporaryFile
from types import SimpleNamespace


_SKIP = "未设置域名，可通过 SSH 隧道访问 Dashboard"
_ERROR = "[HyperFly] "
_MARKER = "HyperFly Launcher"
_BCRYPT = r"\$2[aby]\$\d\d\$[./a-zA-Z0-9]{53}"


def _site(domain, port, user, password_hash):
    upstream = f"127.0.0.1:{port}"
    # Replace client assertions on both hops. Use Authorization for the
    # internal credential so Caddy's default credential redaction applies.
    headers = f"""        header_up Host {upstream}
        header_up X-HyperFly-Origin https://{domain}
        header_up X-HyperFly-Client {{remote_host}}
        header_up Authorization "HyperFly {user}:{password_hash}"
        header_down -Authorization"""
    # A release predating sessions returns 404 on the auth subrequest, so a
    # Dashboard rollback cannot expose its APIs. forward_auth issues a GET
    # and leaves the original request body for the actual application.
    return f"""{domain} {{
    @protected {{
        not {{
            method GET
            path / /index.html /hyper-mark.svg /assets/* /fonts/* /api/session
        }}
        not {{
            method POST
            path /api/session/login /api/session/logout
        }}
    }}
    forward_auth @protected {upstream} {{
        uri /api/session/check?
{headers}
    }}
    reverse_proxy {upstream} {{
{headers}
    }}
}}"""


def _previous(site):
    # Only upgrade the two exact legacy Basic Auth layouts we emitted.
    legacy = re.fullmatch(
        r"(?P<domain>[a-z0-9.-]+)\s+\{\s+basic_?auth\s+\{\s+(?P<user>[a-zA-Z0-9_.-]+)\s+"
        rf"(?P<hash>{_BCRYPT})\s+\}}\s+reverse_proxy\s+(?P<upstream>127\.0\.0\.1:\d+)\s+\{{\s+"
        r"header_up Host (?P=upstream)\s+header_up "
        r"(?:-Origin|X-HyperFly-Origin https://(?P=domain))\s+header_up -Authorization\s+\}\s+\}",
        site,
    )
    if legacy:
        return legacy
    # Recreate and verify the entire managed site before using its hash.
    # Accept reindentation, but preserve manual changes by refusing to edit.
    name = re.match(r"([a-z0-9.-]+) \{", site)
    port = re.search(r"reverse_proxy 127\.0\.0\.1:(\d+)", site)
    auth = re.search(
        rf'header_up Authorization "HyperFly (?P<user>[a-zA-Z0-9_.-]+):(?P<hash>{_BCRYPT})"',
        site,
    )
    if name and port and auth:
        expected = _site(name[1], port[1], auth["user"], auth["hash"])
        if [s.strip() for s in site.splitlines()] == [s.strip() for s in expected.splitlines()]:
            return auth
    raise ValueError("HyperFly 域名配置已被手动修改，请先核对管理段")


def _edit(text, cfg):
    # Own exactly one pair of whole-line markers and its separating newline.
    # Any unexpected boundaries must be resolved before updating shared sites.
    marker = re.escape(f"{_MARKER} {cfg.app_dir}")
    block = re.search(rf"(?:\A|\n)# BEGIN {marker}\n(.*?)\n# END {marker}(?:\n|\Z)", text, re.S)
    if _MARKER in text and (not block or text.count(_MARKER) != 2):
        raise ValueError("Caddyfile 管理标记不完整或属于其他目录，请先核对")
    previous = _previous(block[1]) if block else None
    before, after = (text[: block.start()], text[block.end() :]) if block else (text, "")
    if not cfg.domain:
        # Another site may have been appended after our marker since install.
        separator = "\n" if before and after and not before.endswith("\n") else ""
        return before + separator + after
    domain = re.escape(cfg.domain)
    wildcard = r"\*\." + re.escape(cfg.domain.partition(".")[2])
    others = re.sub(r"(?m)#.*$", "", before + after)
    if re.search(rf"(?i)(?<![\w.-])(?:{domain}|{wildcard})\.?(?![\w.-])", others):
        raise ValueError("目标域名已用于其他 Caddy 站点，请更换域名")
    if previous and previous["user"] != cfg.dash_user and not cfg.password_hash:
        raise ValueError("变更 Dashboard 访问账号时请重新设置密码")
    password_hash = cfg.password_hash or (previous and previous["hash"])
    if not password_hash or not re.fullmatch(_BCRYPT, password_hash):
        raise ValueError("首次启用域名需设置 Dashboard 访问密码")
    site = _site(cfg.domain, cfg.port, cfg.dash_user, password_hash)
    return before + f"\n# BEGIN {_MARKER} {cfg.app_dir}\n{site}\n# END {_MARKER} {cfg.app_dir}\n" + after


def _run(*command):
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)


def _activate(op):
    try:
        return (
            _run("systemctl", op, "caddy").returncode == 0
            and _run("systemctl", "is-active", "--quiet", "caddy").returncode == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def _same_file(path, meta):
    current = path.lstat()
    return (
        os.path.samestat(current, meta)
        and current.st_size == meta.st_size
        and current.st_ctime_ns == meta.st_ctime_ns
    )


def _write(path, data, meta, *, validate):
    with NamedTemporaryFile(dir=path.parent, prefix=".hyper-fly-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if meta:
                os.fchown(f.fileno(), meta.st_uid, meta.st_gid)
            os.fchmod(f.fileno(), meta.st_mode & 0o644 if meta else 0o644)
            if (
                validate
                and _run(
                    "caddy", "validate", "--config", str(tmp), "--adapter", "caddyfile"
                ).returncode
            ):
                raise ValueError("Caddy 配置校验失败，原站点未修改")
            # An unrelated deployment may not honor our directory lock.
            if meta is None:
                if os.path.lexists(path):
                    raise ValueError("Caddyfile 已被其他进程创建，请重新检查")
            elif not _same_file(path, meta):
                raise ValueError("Caddyfile 已被其他进程修改，请重新检查")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _configure(path, cfg):
    meta = path.lstat() if os.path.lexists(path) else None
    if meta and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1):
        raise ValueError("Caddyfile 必须是独立的常规文件")
    old = path.read_bytes() if meta else b""
    text = old.decode("utf-8")
    if not cfg.domain and _MARKER not in text:
        return _SKIP
    new = _edit(text, cfg).encode("utf-8")
    active = _run("systemctl", "is-active", "--quiet", "caddy").returncode == 0
    if old == new:
        if not active and not _activate("start"):
            raise ValueError("域名配置未变化，Caddy 启动失败")
        return "已有域名配置一致，已保留现有密码"
    _write(path, new, meta, validate=True)
    installed = path.lstat()
    if not _activate("reload" if active else "start"):
        if not _same_file(path, installed):
            raise ValueError("Caddy 重载失败且配置再次变更，请人工核对共享站点")
        if meta:
            _write(path, old, installed, validate=False)
        else:
            path.unlink()
        if active and not _activate("reload"):
            raise ValueError("已还原原始配置，但 Caddy 未能重新加载，请检查 VPS")
        raise ValueError("Caddy 启用失败，已还原原始配置")
    if cfg.domain:
        return f"已配置 https://{cfg.domain}，请确认 DNS 指向和 80/443 端口"
    return "已移除 HyperFly 域名，可通过 SSH 隧道访问 Dashboard"


def _remote(params):
    import fcntl

    cfg = SimpleNamespace(**params)
    path = Path("/etc/caddy/Caddyfile")
    try:
        if not cfg.domain and not os.path.lexists(path.parent):
            return print(_SKIP)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(_configure(path, cfg))
        finally:
            os.close(fd)
    except ValueError as error:
        if type(error) is ValueError:
            raise SystemExit(_ERROR + str(error)) from None
        raise SystemExit(_ERROR + "无法解析 Caddyfile，请检查配置文件编码") from None
    except (OSError, subprocess.TimeoutExpired):
        raise SystemExit(_ERROR + "域名配置失败，请检查 Caddy 服务、文件权限和并发修改") from None


def apply(ex, cfg):
    """Keep the password on the Launcher. Only a one-way bcrypt hash crosses SSH."""
    if cfg.mode != "vps" or cfg.scope == "runtime":
        return "无需变更域名"
    password_hash = ""
    if cfg.domain and cfg.dash_password:
        try:
            import bcrypt
        except ImportError:
            raise ValueError("配置域名需要安装 Launcher 的 bcrypt 依赖") from None
        password_hash = bcrypt.hashpw(cfg.dash_password.encode(), bcrypt.gensalt()).decode("ascii")
    params = dict(
        app_dir=cfg.app_dir,
        domain=cfg.domain,
        port=cfg.port,
        dash_user=cfg.dash_user if cfg.domain else "",
        password_hash=password_hash,
    )
    # Do not put credentials or the hash on the process command line.
    tool = f"{cfg.app_dir}/run/.domain-{secrets.token_hex(12)}.py"
    code = Path(__file__).read_text(encoding="utf-8") + f"\n_remote({params!r})\n"
    try:
        ex.put_text(tool, code, 0o600)
        result = ex.run(f"trap 'unlink {tool}' EXIT; python3 -I -B {tool}", timeout=140)
    except Exception:
        raise ValueError("无法确认域名配置结果，请检查 VPS 连接和 Caddy 服务") from None
    if not result.ok:
        detail = result.out.strip()
        if not detail.startswith(_ERROR) or "\n" in detail:
            raise ValueError("无法应用域名配置，请检查 VPS 和 Caddy 服务")
        raise ValueError(detail.removeprefix(_ERROR))
    return result.out.strip()
