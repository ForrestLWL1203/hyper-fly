"""Read-only diagnosis is deliberately separate from package and SSH key installation."""

from dataclasses import replace
import subprocess
import sys

from . import targets
from .model import PROJECT
from .ssh import _q, connect

MARKER = "hyper-fly/v1"


def _node_ready(ex):
    # Match @vitejs/plugin-react in dashboard/package-lock.json. Many apt
    # releases offer Node 18 even though both binaries appear on PATH.
    result = ex.run("command -v npm >/dev/null && node -p process.versions.node")
    if not result.ok:
        return False
    try:
        major, minor, _ = map(int, result.out.strip().split("."))
    except ValueError:
        return False
    return (major == 20 and minor >= 19) or (major, minor) >= (22, 12)


def python(cfg):
    return _q(sys.executable) if cfg.mode == "local" else "python3"


def check(ex, cmd, message, timeout=60):
    result = ex.run(cmd, timeout=timeout)
    if not result.ok:
        raise ValueError(message)
    return result.out.strip()


def validate_platform(ex, cfg):
    if cfg.mode == "vps":
        check(
            ex,
            'test "$(uname -s)" = Linux && test "$(id -u)" = 0 && '
            "test -d /run/systemd/system && command -v apt-get && command -v systemctl",
            "VPS 需使用 root 和带 systemd、apt 的 Debian 或 Ubuntu",
        )


def layout(ex, cfg, *, create=False):
    root = cfg.app_dir
    # An unrelated non-empty directory must never become a deployment target.
    safe = " && ".join(
        f"test ! -L {p}"
        for p in (
            root,
            root + "/.hyper-fly",
            root + "/run",
            *[
                root + "/" + part + suffix
                for part in ("runtime", "dashboard")
                for suffix in ("", "/releases")
            ],
        )
    )
    command = (
        f'test ! -e {root} || (test -d {root} && cd {root} && test "$(pwd -P)" = {root} && '
        f'(test -z "$(ls -A)" || (test -f .hyper-fly && test "$(cat .hyper-fly)" = {MARKER})))'
    )
    check(
        ex,
        f"({safe}) && ({command})",
        "部署目录已有其他内容或使用了软链接，请选择独立的空目录",
    )
    if create:
        check(
            ex,
            f"umask 077 && mkdir -p {root}/run && printf '%s' {MARKER} > {root}/.hyper-fly",
            "无法初始化部署目录",
        )


def audit(cfg):
    checks = []
    deploy_key = None

    def add(title, ok, detail, fail, *, can_fix=False):
        checks.append(
            dict(
                title=title,
                status="ok" if ok else ("warn" if can_fix else "error"),
                detail=detail if ok else fail,
            )
        )

    with connect(cfg) as ex:
        validate_platform(ex, cfg)
        add(
            "连接与权限",
            True,
            "本机进程" if cfg.mode == "local" else "SSH 指纹匹配 · root · systemd",
            "",
        )
        layout(ex, cfg)
        add("独立部署目录", True, cfg.app_dir, "")
        if cfg.mode == "vps":
            add(
                "免密运维",
                bool(cfg.key_path and not cfg.password),
                "已使用 SSH 密钥",
                "请先准备环境，安装并验证专属运维密钥",
                can_fix=True,
            )
        py = python(cfg)
        valid = ex.run(
            f"{py} -B -c 'import sys,venv,fcntl; assert sys.version_info >= (3,11)'"
        ).ok
        add(
            "Python 3.11+",
            valid,
            "可运行单账户模拟引擎",
            "请准备 Python 3.11 或更新版本和 venv",
            can_fix=cfg.mode == "vps",
        )
        if cfg.mode == "vps":
            ok = ex.run(
                "dpkg-query -W -f='${Status}' python3-venv | grep -q 'install ok installed'"
            ).ok
            add("Python 虚拟环境", ok, "已安装", "需安装 python3-venv", can_fix=True)
            from . import source_access

            if valid and ex.run("command -v git && command -v ssh && command -v ssh-keygen").ok:
                readable, detail, public_key = source_access.audit(ex, cfg)
            else:
                readable, detail, public_key = False, "请准备 Git、SSH 客户端和 Python 环境", ""
            add("GitHub · main", readable, detail, detail, can_fix=not public_key)
            if not readable and public_key:
                deploy_key = dict(publicKey=public_key, url=source_access.KEY_URL)
            if cfg.domain and cfg.scope != "runtime":
                ok = ex.run("command -v caddy").ok
                add(
                    "域名与 HTTPS",
                    ok,
                    f"{cfg.domain} · 请确认 DNS 和 80/443 端口",
                    "需安装 Caddy 并确认 DNS 和 80/443 端口",
                    can_fix=True,
                )
        if cfg.scope != "runtime":
            local = cfg.mode == "local"
            ok = _node_ready(ex)
            add(
                "本机前端构建" if local else "VPS 前端构建",
                ok,
                "使用 dashboard 的锁文件与 Vite 构建",
                "请在构建端准备 npm 和 Node.js 20.19.x 或 22.12+",
                can_fix=not local and not ex.run("command -v node && command -v npm").ok,
            )
            if ok and local:
                add(
                    "前端依赖",
                    (PROJECT / "dashboard/node_modules/.bin/vite").exists(),
                    "可用",
                    "准备环境时将执行 npm ci",
                    can_fix=True,
                )
            if valid:
                prog = (
                    "import socket; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',%d))"
                    % cfg.port
                )
                free = ex.run(f"{py} -B -c {_q(prog)}").ok
                if not free and ex.exists(cfg.app_dir + "/dashboard/current"):
                    from . import services

                    free = (
                        services.for_mode(ex, cfg).status().get("dashboard") == "active"
                        and ex.run(
                            f'test "$(cat {cfg.app_dir}/dashboard/current/PORT)" = {cfg.port}'
                        ).ok
                    )
                add(
                    "Dashboard 端口",
                    free,
                    f"127.0.0.1:{cfg.port} 可用或由当前实例占用",
                    "端口已被其它进程占用",
                )
        if cfg.scope != "dashboard":
            mode = (
                "首次部署仅启动待命服务，交易需在监控台启动"
                if not ex.exists(cfg.app_dir + "/runtime/current")
                else "保留模拟账户、复盘及模型配置"
            )
            add("模拟引擎", True, mode, "")
        installed = ex.exists(cfg.app_dir + "/runtime/current")
        active = False
        if installed:
            from . import services

            active = services.for_mode(ex, cfg).status()["runtime"] == "active"
    return dict(
        ok=True,
        checks=checks,
        installed=installed,
        runtimeActive=active,
        ready=all(row["status"] == "ok" for row in checks),
        **({"deployKey": deploy_key} if deploy_key else {}),
    )


def prepare_ssh(ex, cfg):
    if cfg.key_path and not cfg.password:
        return
    key, pub = targets.ensure_key(cfg)
    check(
        ex,
        "umask 077 && mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && "
        "chmod 600 ~/.ssh/authorized_keys && "
        f"(grep -Fqx -- {_q(pub)} ~/.ssh/authorized_keys || printf '\\n%s\\n' {_q(pub)} >> ~/.ssh/authorized_keys)",
        "运维公钥安装失败",
    )
    with connect(replace(cfg, key_path=key, password="")) as verified:
        validate_platform(verified, cfg)
    cfg.key_path = key
    cfg.password = ""


def prepare_tools(ex, cfg):
    if cfg.mode == "vps":
        pkgs = "python3 python3-venv git openssh-client ca-certificates"
        if cfg.scope != "runtime" and not ex.run("command -v node && command -v npm").ok:
            pkgs += " nodejs npm"
        if cfg.domain and cfg.scope != "runtime" and not ex.run("command -v caddy").ok:
            pkgs += " caddy"
        check(
            ex,
            f"set -e; missing=''; for p in {pkgs}; do "
            "dpkg-query -W -f='${Status}' \"$p\" 2>/dev/null | grep -q 'install ok installed' || missing=\"$missing $p\"; done; "
            'if test -n "$missing"; then export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && apt-get install -y $missing; fi',
            "VPS 软件包准备失败，请检查 apt 软件源和版本",
            timeout=600,
        )
    check(
        ex,
        f"{python(cfg)} -B -c 'import sys,fcntl,venv; assert sys.version_info >= (3,11)'",
        "需要 Python 3.11+ 和 venv",
    )
    if (
        cfg.mode == "local" and cfg.scope != "runtime"
        and not (PROJECT / "dashboard/node_modules/.bin/vite").exists()
    ):
        result = subprocess.run(
            ["npm", "ci", "--no-audit", "--no-fund"],
            cwd=PROJECT / "dashboard",
            capture_output=True,
            timeout=360,
        )
        if result.returncode:
            raise ValueError("本机前端依赖安装失败，请检查 Node.js、npm 和网络")
