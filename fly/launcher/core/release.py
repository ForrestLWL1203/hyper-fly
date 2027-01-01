"""Build narrow, versioned release snapshots before touching any running service."""

from dataclasses import replace
import hashlib
import io
import re
import secrets
import subprocess
import time
import zipfile

from .environment import python, check
from .model import PROJECT
from .ssh import _q


# Run in the target interpreter. Check versions and the actual backends used by
# login, credential wrapping and Agent verification before reusing local site packages.
_DASHBOARD_DEPS = """from importlib.metadata import version
from bcrypt import checkpw
from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.PublicKey import RSA
from eth_keys import keys
from eth_hash.auto import keccak
for name, low, high in (
    ('bcrypt', (4, 0), (6, 0)),
    ('pycryptodome', (3, 20), (4, 0)),
    ('eth-keys', (0, 7), (0, 8)),
    ('eth-hash', (0, 7), (1, 0)),
):
    if not low <= tuple(map(int, version(name).split('.')[:2])) < high:
        raise SystemExit(1)
keccak(b'')
"""


def build_web():
    result = subprocess.run(
        ["npm", "run", "build"],
        cwd=PROJECT / "dashboard",
        capture_output=True,
        timeout=240,
    )
    if result.returncode:
        raise ValueError("Dashboard 构建失败，请检查本机 npm run build 输出")


def bundle(unit, project=PROJECT):
    files = {}

    def add(src, relative):
        if (
            not src.is_file()
            or src.is_symlink()
            or src.resolve() != src
            or src.stat().st_nlink != 1
        ):
            raise ValueError(f"发布文件缺失或链接不安全 {relative}")
        files[relative] = src.read_bytes()

    roots = [
        child
        for child in (project / "fly").iterdir()
        if child.name not in {"launcher", "__pycache__"}
    ]
    for src in (
        src
        for node in roots
        for src in (node.rglob("*.py") if node.is_dir() else [node])
        if src.suffix == ".py"
    ):
        rel = src.relative_to(project)
        if "launcher" in rel.parts or (unit == "runtime" and "dashboard" in rel.parts):
            continue
        if any(name.startswith(".") for name in rel.parts):
            continue
        add(src, rel.as_posix())
    for path in (
        "fly/models/catalog.toml",
        "fly/news/schedule_seed.json",
        "fly/runtime/default.json",
        "requirements-market.txt",
        "memory/current.md",
        "memory/aggressive.md",
        "memory/conservative.md",
        *(
            f"prompts/btc/{stem}.md"
            for stem in (
                "proactive",
                "protected",
                "system",
                "aggressive",
                "conservative",
            )
        ),
    ):
        add(project / path, path)
    if unit == "dashboard":
        add(project / "fly/dashboard/requirements.txt", "fly/dashboard/requirements.txt")
        root = project / "dashboard/dist/client"
        for src in root.rglob("*"):
            name = src.relative_to(root)
            if (
                name.as_posix() in ("index.html", "hyper-mark.svg")
                or (name.parts[0] == "assets" and src.suffix in (".js", ".css", ".svg"))
                or (name.parts[0] == "fonts" and src.suffix == ".woff2")
            ):
                add(src, "web/" + name.as_posix())
        if "web/index.html" not in files or not any(
            k.endswith(".js") and k.startswith("web/assets/") for k in files
        ):
            raise ValueError("Dashboard 构建产物不完整")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name in sorted(files):
            archive.writestr(
                zipfile.ZipInfo(name), files[name], compress_type=zipfile.ZIP_DEFLATED
            )
    return out.getvalue()


def current(ex, cfg, unit):
    folder = f"{cfg.app_dir}/{unit}"
    result = check(
        ex,
        f"if test -L {folder}/current; then readlink {folder}/current; else test ! -e {folder}/current; fi",
        "当前版本路径异常",
    )
    if result and not re.fullmatch(r"releases/[0-9a-f]{12}-[0-9a-f]{12}", result):
        raise ValueError("无法识别当前版本，请核对部署目录")
    return result


def _policy(ex, cfg, unit, rel):
    """Read the package's supported journal format, not its Git revision.

    Releases preceding the explicit marker are upgrade sources only. Some of
    them can decode a new checkpoint but cannot replay its command history.
    """
    if not rel:
        return 0
    probe = (
        "from fly import model; "
        "print(getattr(model, 'LEDGER_REVISION', getattr(model, 'CURRENT_POSITION_POLICY', 0)))"
    )
    result = check(
        ex,
        f"cd {cfg.app_dir}/{unit}/{rel} && .venv/bin/python -EsSB -c {_q(probe)}",
        f"无法核验 {unit} 账本版本",
    )
    if not re.fullmatch(r"[0-9]{1,6}", result):
        raise ValueError(f"{unit} 账本版本无效")
    return int(result)


def _export_git(ex, unit, source, folder):
    """Build the checked-out revision on the target using its own bundle allowlist."""
    root, sha = source
    if unit == "dashboard":
        check(
            ex,
            f"cd {_q(root + '/dashboard')} && npm ci --ignore-scripts --no-audit --no-fund && npm run build",
            "VPS 前端构建失败，请检查 Node.js、npm、网络与可用内存",
            timeout=600,
        )
    # Only package files selected for this unit. Never install a .git directory,
    # node_modules, tests, the Launcher or its SSH credentials under current/.
    script = (
        "import io, sys, zipfile; from pathlib import Path; "
        "from fly.launcher.core.release import bundle; "
        "unit, dst, sha = sys.argv[1:]; "
        "zipfile.ZipFile(io.BytesIO(bundle(unit))).extractall(dst); "
        "Path(dst, 'REVISION').write_text(sha + chr(10))"
    )
    check(
        ex,
        f"umask 077 && cd {_q(root)} && python3 -EsSB -c {_q(script)} {_q(unit)} {_q(folder)} {sha}",
        "VPS 发布清单构建失败，请检查该提交的运行资源",
        timeout=120,
    )


def stage(ex, cfg, unit, emit, *, source=None):
    if unit not in ("dashboard", "runtime"):
        raise ValueError("组件无效")
    if cfg.mode == "vps":
        if (not source or not re.fullmatch(r"/root/\.hyper-fly-src-[0-9a-f]{32}", source[0])
                or not re.fullmatch("[0-9a-f]{40}", source[1])):
            raise ValueError("缺少已核验的 GitHub 版本，拒绝使用工作区")
        version = source[1][:12]
        emit(f"{unit} · Git {version}")
    else:
        if unit == "dashboard":
            build_web()
        data = bundle(unit)
        digest = hashlib.sha256(data).hexdigest()
        version = digest[:12]
        emit(f"{unit} · {version} · {len(data) / 1000000:.2f} MB")
    rel = f"releases/{version}-{secrets.token_hex(6)}"
    folder = f"{cfg.app_dir}/{unit}/{rel}"
    check(
        ex,
        f"umask 077 && mkdir -p {cfg.app_dir}/{unit}/releases && mkdir {folder}",
        "无法创建独立版本目录",
    )
    py = python(cfg)
    if cfg.mode == "vps":
        _export_git(ex, unit, source, folder)
    else:
        ex.put_bytes(folder + "/bundle.zip", data)
        unpack = (
            "import hashlib,zipfile,pathlib,sys; p=pathlib.Path('bundle.zip'); "
            f"hashlib.sha256(p.read_bytes()).hexdigest() == '{digest}' or sys.exit(1); "
            "zipfile.ZipFile(p).extractall(); p.unlink()"
        )
        check(ex, f"cd {folder} && {py} -B -c {_q(unpack)}", "本地包校验或解压失败")
    if unit == "dashboard":
        deps = _DASHBOARD_DEPS
        requirements = "fly/dashboard/requirements.txt"
        label = "Dashboard 登录和账户验证"
    else:
        deps = "import websockets; assert websockets.__version__.split('.')[0]=='16'"
        requirements = "requirements-market.txt"
        label = "模拟引擎行情"

    def create_venv(options):
        check(
            ex,
            f"cd {folder} && {py} -B -m venv {options} .venv",
            "无法创建独立 Python 环境，请检查 venv",
            timeout=120,
        )

    # The Launcher can itself be running inside a venv. Only libraries visible
    # in the new release interpreter are safe to reuse for offline deployments.
    need_pip = True
    if cfg.mode == "local":
        create_venv("--without-pip --system-site-packages")
        need_pip = not ex.run(f"cd {folder} && .venv/bin/python -B -c {_q(deps)}").ok
    if need_pip:
        # Reconfigure the fresh local venv without system packages or create
        # an isolated VPS venv directly. Never install into the parent Python.
        create_venv("")
        emit(f"安装{label}依赖")
        check(
            ex,
            f"cd {folder} && .venv/bin/python -m pip install --disable-pip-version-check -q -r {requirements}",
            f"{label}依赖安装失败，请检查软件源及网络",
            timeout=240,
        )
    if unit == "dashboard":
        ex.put_text(folder + "/PORT", str(cfg.port))
        probe = _DASHBOARD_DEPS + (
            "from fly.dashboard import auth\n"
            "from fly.dashboard.__main__ import _static_files; _static_files('web')"
        )
    else:
        probe = (
            "import fly.deployed,fly.runtime.mode,websockets; from fly.decision.context import Texts; "
            "from fly.strategies import STRATEGIES; [Texts.read(trader=s) for s in STRATEGIES]"
        )
    check(
        ex,
        f"cd {folder} && .venv/bin/python -B -c {_q(probe)}",
        f"{unit} 入口、依赖或资源预检失败",
    )
    return rel


def switch(ex, cfg, unit, rel):
    # os.replace acts on the symlink itself, including on macOS.
    code = "import os; " + (
        f"os.symlink({rel!r},'.next-{rel[-12:]}'); os.replace('.next-{rel[-12:]}','current')"
        if rel
        else "os.unlink('current')"
    )
    check(
        ex, f"cd {cfg.app_dir}/{unit} && {python(cfg)} -B -c {_q(code)}", "切换版本失败"
    )


def http_status(ex, cfg):
    # Ignore host HTTP proxy settings and never follow redirects.
    probe = f"""import http.client
conn=http.client.HTTPConnection('127.0.0.1',{cfg.port},timeout=2)
conn.request('GET','/')
r=conn.getresponse()
print(r.status if r.getheader('Server','').startswith('HyperFly') and b'HyperFly' in r.read(8192) else 0)
"""
    result = ex.run(f"{python(cfg)} -B -c {_q(probe)}", timeout=5)
    return result.out.strip() if result.ok else "—"


def ensure(result, reason):
    if not result.ok:
        raise ValueError(reason)


def healthy(ex, cfg, svc, unit):
    for _ in range(10):
        time.sleep(0.3)
        if svc.status()[unit] != "active":
            break
        # A systemd unit in auto-restart counts as busy for deployment
        # interlocks, but is not a healthy process.
        if (
            cfg.mode == "vps"
            and not ex.run(
                f"systemctl is-active --quiet hyper-fly-{unit}.service", timeout=10
            ).ok
        ):
            continue
        if unit == "dashboard":
            if http_status(ex, cfg) == "200":
                return
        elif _ >= 3:
            return
    raise ValueError(f"{unit} 启动检查失败，请查看日志")


def prune(ex, cfg, unit, previous):
    # Retain the previous successful release. Never descend into run/ or unknown paths.
    script = f"""from pathlib import Path
import re,shutil
base=Path.cwd()
keep={{(base/'current').resolve(),(base/{previous!r}).resolve()}}
for p in (base/'releases').iterdir():
    if p not in keep and re.fullmatch('[0-9a-f]{{12}}-[0-9a-f]{{12}}',p.name) and not p.is_symlink() and p.is_dir():
        shutil.rmtree(p)
"""
    return ex.run(f"cd {cfg.app_dir}/{unit} && {python(cfg)} -B -c {_q(script)}").ok


class Publication:
    """Track only components actually switched, including their old running states."""

    def __init__(self, ex, cfg, emit):
        from . import services

        self.ex, self.cfg, self.emit = ex, cfg, emit
        self.svc = services.for_mode(ex, cfg)
        self.units = ("dashboard", "runtime") if cfg.scope == "all" else (cfg.scope,)
        self.previous = {}
        self.staged = {}
        self.changed = []
        self.was_active = {}
        self.old_cfg = cfg
        self.incompatible_dashboard = False
        self.policy_change = False
        self.runtime_started = False

    def inspect(self):
        states = self.svc.status()
        if (
            "runtime" in self.units
            and states["runtime"] == "active"
            and not self.cfg.confirm_runtime
        ):
            raise ValueError("引擎正在运行，重启期间模拟保护会中断，请重新确认")
        for unit in self.units:
            self.previous[unit] = current(self.ex, self.cfg, unit)
            if unit == "dashboard" and self.previous[unit]:
                value = check(
                    self.ex,
                    f"cat {self.cfg.app_dir}/dashboard/current/PORT",
                    "旧版 Dashboard 端口不可用",
                )
                if not value.isdigit() or not 1 <= int(value) <= 65535:
                    raise ValueError("旧版 Dashboard 端口无效")
                self.old_cfg = replace(self.cfg, port=int(value))

    def preflight(self):
        """Check both sides under the deployment lock before stopping a service."""
        versions = {}
        for unit in ("dashboard", "runtime"):
            rel = current(self.ex, self.cfg, unit)
            if unit in self.previous and self.previous[unit] != rel:
                raise ValueError("发布期间目标版本已变动，请重新检查")
            versions[unit] = _policy(self.ex, self.cfg, unit, rel)
        installed = versions["runtime"]
        self.incompatible_dashboard = bool(
            self.previous.get("dashboard") and versions["dashboard"] < installed
        )
        for unit in self.units:
            versions[unit] = _policy(self.ex, self.cfg, unit, self.staged[unit])
            if not versions[unit]:
                raise ValueError(f"{unit} 未声明账本版本，不能安全发布")
        if versions["runtime"] < installed:
            raise ValueError("旧引擎无法回放新版账本，已阻止降级")
        if versions["dashboard"] < versions["runtime"]:
            raise ValueError("请先升级 Dashboard 或完整发布，当前页面不支持目标引擎的账本")
        self.policy_change = versions["runtime"] > installed

    def commit_dashboard(self):
        # Domain configuration and PORT now refer to this version. Keep the
        # compatible reader even if engine activation subsequently fails.
        self.changed.remove("dashboard")

    def _start(self, unit):
        ensure(self.svc.action("start", unit), f"{unit} 启动失败，请检查日志")
        healthy(self.ex, self.cfg, self.svc, unit)

    def activate(self, unit):
        if current(self.ex, self.cfg, unit) != self.previous[unit]:
            raise ValueError("发布期间目标版本已变动，请重新检查")
        active = self.svc.status()[unit] == "active"
        self.was_active[unit] = active
        if active:
            if unit == "runtime" and not self.cfg.confirm_runtime:
                raise ValueError("引擎已启动，需确认后更新")
            ensure(self.svc.action("stop", unit), f"{unit} 未能正常退出，已中止切换")
        self.changed.append(unit)
        switch(self.ex, self.cfg, unit, self.staged[unit])
        ensure(self.svc.install(unit), f"{unit} 服务安装失败")
        if active or not self.previous[unit]:
            if unit == "runtime":
                # A timeout or failed health check does not prove that the
                # process never wrote to the journal.
                self.runtime_started = True
            try:
                self._start(unit)
            except Exception:
                if (unit != "runtime" or not self.policy_change
                        or self.svc.status()[unit] not in ("failed", "inactive")
                        or current(self.ex, self.cfg, unit) != self.staged[unit]):
                    raise
                self.emit("新版引擎未运行，使用同一版本重试一次")
                self._start(unit)
        else:
            self.emit(f"{unit} 保持停止")

    def rollback(self):
        from . import services

        if self.runtime_started and self.policy_change:
            # Never interrupt a possibly healthy writer or point a subsequent
            # systemd restart at a binary unable to replay its new entries.
            self.emit("引擎可能已写入新版账本，保留新引擎和 Dashboard，禁止自动降级")
            return

        old = services.for_mode(self.ex, self.old_cfg)
        failures = []
        for unit in reversed(self.changed):
            try:
                if unit == "dashboard" and self.incompatible_dashboard:
                    self.emit("旧 Dashboard 无法读取当前账本，已阻止自动降级")
                    failures.append(unit)
                    continue
                rel = current(self.ex, self.cfg, unit)
                if rel == self.staged[unit]:
                    if self.svc.status()[unit] != "missing":
                        ensure(self.svc.action("stop", unit), "停止异常")
                    switch(self.ex, self.cfg, unit, self.previous[unit])
                elif rel != self.previous[unit]:
                    raise ValueError("目标版本已变动")
                if self.previous[unit]:
                    ensure(old.install(unit), "配置还原失败")
                    if self.was_active[unit]:
                        ensure(old.action("start", unit), "启动旧版失败")
                        healthy(self.ex, self.old_cfg, old, unit)
                self.emit(f"{unit} 已撤回本次发布")
            except Exception:
                failures.append(unit)
        if failures:
            raise ValueError("回退未完成，请检查目标服务与日志 " + ", ".join(failures))
