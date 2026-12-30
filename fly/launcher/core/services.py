"""Independent HyperFly process lifecycles. Stopping a service never submits orders."""

import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time

if __name__ != "__main__":
    from fly.credentials import public_environment
    from .model import UNITS
    from .ssh import ExecResult, _q

_LOG_BYTES = 2_000_000
_STOP_SECONDS = 90
_RESTART_SECONDS = 5
_START_WINDOW = 120
_START_BURST = 4
# Do not keep a bad deployment alive during _start (0.6s) + release.healthy (1.2s).
_LOCAL_RUNTIME_WARMUP = 2.0


def _check(unit, op=None):
    if unit not in UNITS or op not in (None, "start", "stop", "restart"):
        raise ValueError("无效的服务或操作")


def _lines(n):
    if type(n) is not int or not 1 <= n <= 500:
        raise ValueError("日志行数应在 1 至 500 之间")
    return n


def _command(cfg, unit):
    root = f"{cfg.app_dir}/run/account"
    cwd = f"{cfg.app_dir}/{unit}/current"
    args = [f"{cwd}/.venv/bin/python", "-B", "-m"]
    if unit == "dashboard":
        args += [
            "fly.dashboard",
            "--root",
            root,
            "--port",
            str(cfg.port),
            "--static",
            f"{cwd}/web",
            "--control",
        ]
    else:
        args += ["fly.deployed", "--root", root]
    return cwd, args


def for_mode(ex, cfg):
    if cfg.mode == "local":
        return LocalServices(cfg)
    if cfg.mode == "vps":
        return SystemdServices(ex, cfg)
    raise ValueError("未知部署方式")


class SystemdServices:
    def __init__(self, ex, cfg):
        if not re.fullmatch(r"/[a-zA-Z0-9_./-]+", cfg.app_dir) or ".." in Path(cfg.app_dir).parts:
            raise ValueError("VPS 部署路径无效")
        if type(cfg.port) is not int or not 1 <= cfg.port <= 65535:
            raise ValueError("服务端口无效")
        self.ex, self.cfg = ex, cfg
        self.marker = f"# HyperFly Launcher {cfg.app_dir}"

    def _guard(self, unit, *, allow_new=False):
        """Never replace or control a same-named unit belonging to a different installation."""
        path = f"/etc/systemd/system/hyper-fly-{unit}.service"
        absent = "true" if allow_new else "exit 1"
        return (
            f"p={_q(path)}; "
            'if [ -L "$p" ]; then exit 1; '
            'elif [ -f "$p" ]; then '
            f'grep -qxF {_q(self.marker)} "$p" || exit 1; '
            'elif [ -e "$p" ]; then exit 1; '
            f"else {absent}; fi; "
        )

    def install(self, unit):
        _check(unit)
        cwd, cmd = _command(self.cfg, unit)
        name = f"hyper-fly-{unit}.service"
        content = f"""{self.marker}
[Unit]
Description=HyperFly {unit}
After=network-online.target
StartLimitIntervalSec={_START_WINDOW}
StartLimitBurst={_START_BURST}

[Service]
Type=exec
WorkingDirectory={cwd}
ExecStart={" ".join(cmd)}
Environment=PYTHONUNBUFFERED=1
UMask=0077
NoNewPrivileges=yes
Restart=on-failure
RestartSec={_RESTART_SECONDS}
TimeoutStopSec={_STOP_SECONDS}

[Install]
WantedBy=multi-user.target
"""
        # Stage adjacent to the unit. Re-check ownership before the atomic rename.
        tmp = f"/etc/systemd/system/.{name}.{secrets.token_hex(12)}"
        self.ex.put_text(tmp, content, 0o644)
        cmd = (
            f"set -e; tmp={_q(tmp)}; "
            """trap 'unlink "$tmp" 2>/dev/null || :' EXIT; """
            + self._guard(unit, allow_new=True)
            + 'if ! cmp -s "$tmp" "$p"; then mv -f "$tmp" "$p"; systemctl daemon-reload; fi'
        )
        # Both processes are resident. A fresh runtime remains idle until
        # a Dashboard start instruction, never on service activation alone.
        cmd += f"; systemctl is-enabled --quiet {name} || systemctl enable {name}"
        return self.ex.run(cmd, timeout=60)

    def status(self):
        states = {}
        for unit in UNITS:
            name = f"hyper-fly-{unit}.service"
            result = self.ex.run(
                self._guard(unit, allow_new=True)
                + 'if [ ! -f "$p" ]; then echo missing; '
                + f"else systemctl show {name} --property=ActiveState --value; fi",
                timeout=10,
            )
            state = result.out.strip()
            if not result.ok or not state:
                raise RuntimeError(f"无法确认 {name} 所属目录或运行状态")
            if state in ("activating", "reloading", "deactivating", "refreshing"):
                state = "active"  # Include pending automatic restarts in the deployment interlock.
            states[unit] = state if state in ("active", "inactive", "missing") else "failed"
        return states

    def action(self, op, unit):
        _check(unit, op)
        if not op:
            raise ValueError("缺少服务操作")
        return self.ex.run(
            self._guard(unit) + f"systemctl {op} hyper-fly-{unit}.service",
            timeout=_STOP_SECONDS + 30,
        )

    def logs(self, unit, lines=120):
        _check(unit)
        return self.ex.run(
            self._guard(unit)
            + f"journalctl --unit=hyper-fly-{unit}.service -n {_lines(lines)} -o cat --no-pager",
            timeout=20,
        )


def _owned_file(path):
    import stat

    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
        os.close(fd)
        raise ValueError("服务状态文件不安全")
    return os.fdopen(fd, "r+b", buffering=0)


def _locked(handle, *, observer=False):
    import fcntl

    try:
        mode = fcntl.LOCK_SH if observer else fcntl.LOCK_EX
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True


def _record(handle, value):
    handle.seek(0)
    handle.write(value)
    handle.truncate()


def _log(path, data):
    """Keep the pipe draining even if the disk is full. Rotation is per service."""
    try:
        if path.exists() and path.lstat().st_size + len(data) > _LOG_BYTES:
            path.replace(str(path) + ".1")
        with _owned_file(path) as out:
            out.seek(0, os.SEEK_END)
            out.write(data)
    except (OSError, ValueError):
        pass


def _stopping(path, token):
    try:
        if path.exists():
            with _owned_file(path) as stop:
                return stop.read(64) == token
    except (OSError, ValueError):
        pass
    return False


def _child(lock_fd, command, log, stop, token):
    """Only the supervisor that spawned this child may signal it."""
    import selectors

    requested = False
    with selectors.DefaultSelector() as poller:
        # The child retains the lock even if this supervisor dies unexpectedly.
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, pass_fds=(lock_fd,)
        ) as child:
            _log(
                log,
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {command[3]} pid={child.pid}\n".encode(),
            )
            poller.register(child.stdout, selectors.EVENT_READ)
            while poller.get_map() or child.poll() is None:
                if not requested and _stopping(stop, token):
                    child.terminate()
                    requested = True
                if poller.select(0.25):
                    data = os.read(child.stdout.fileno(), 8192)
                    if data:
                        _log(log, data)
                    else:
                        poller.unregister(child.stdout)
    return child.returncode, requested


def _watch(lock_fd, prefix, command):
    """Hold one operator identity and deployment interlock across runtime retries."""
    import signal

    os.umask(0o077)
    token = os.pread(lock_fd, 64, 0)
    stop = Path(prefix + ".stop")
    log = Path(prefix + ".log")
    runtime = command[3] == "fly.deployed"
    starts = []
    recovering = False
    clean = False
    with os.fdopen(lock_fd, "r+b", buffering=0) as lock:
        while True:
            if _stopping(stop, token):
                clean = True
                break
            if recovering:
                # The working directory pins the original release. A replacement
                # of current must never launch its interpreter with the old code.
                try:
                    same_release = Path(command[0]).parents[2].samefile(".")
                except OSError:
                    same_release = False
                if not same_release:
                    _log(log, b"[supervisor] release changed, retry cancelled\n")
                    break
            started = time.monotonic()
            starts.append(started)
            try:
                code, requested = _child(lock_fd, command, log, stop, token)
            except OSError as exc:
                _log(log, f"[supervisor] launch error errno={exc.errno}\n".encode())
                code, requested = None, False
            clean = code == 0 or (requested and code == -signal.SIGTERM)
            if clean or requested or not runtime:
                break
            now = time.monotonic()
            if not recovering and (code is None or now - started < _LOCAL_RUNTIME_WARMUP):
                break
            recovering = True
            retry_at = now + _RESTART_SECONDS
            starts = [stamp for stamp in starts if retry_at - stamp < _START_WINDOW]
            if len(starts) >= _START_BURST:
                _log(log, f"[supervisor] exit={code}, restart limit reached\n".encode())
                break
            _log(log, f"[supervisor] exit={code}, restarting in {_RESTART_SECONDS}s\n".encode())
            while (delay := retry_at - time.monotonic()) > 0 and not _stopping(stop, token):
                time.sleep(min(delay, 0.2))
        _record(lock, b"inactive" if clean else b"failed")
        return 0 if clean else 1


class LocalServices:
    """Detached supervisor per unit. Lock ownership survives a new Launcher session."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.base = Path(cfg.app_dir) / "run" / "services"
        if self.base.is_symlink() or self.base.parent.is_symlink():
            raise ValueError("服务状态目录不能是软链接")

    def install(self, unit):
        _check(unit)
        if os.name != "posix":
            return ExecResult(1, "本地服务需要 macOS 或 Linux")
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.base.is_symlink() or self.base.parent.is_symlink():
            return ExecResult(1, "服务状态目录不能是软链接")
        if not self._installed(unit):
            return ExecResult(1, f"{unit} 的 Python 运行环境不存在")
        return ExecResult(0, "已准备本地服务")

    def _installed(self, unit):
        return os.access(_command(self.cfg, unit)[1][0], os.X_OK)

    def _state(self, unit):
        lock = self.base / f"{unit}.lock"
        if lock.exists():
            with _owned_file(lock) as handle:
                if _locked(handle, observer=True):
                    return "active"
                if handle.read(64) not in (b"", b"inactive"):
                    return "failed"
        return "inactive" if self._installed(unit) else "missing"

    def status(self):
        return {unit: self._state(unit) for unit in UNITS}

    def _start(self, unit):
        ready = self.install(unit)
        if not ready.ok:
            return ready
        cwd, args = _command(self.cfg, unit)
        prefix = str(self.base / unit)
        with _owned_file(prefix + ".lock") as lock:
            # A simultaneous status read may hold a short shared lock.
            if _locked(lock):
                time.sleep(0.05)
                if _locked(lock):
                    return ExecResult(0, f"{unit} 已在运行")
            _record(lock, secrets.token_hex(16).encode())
            env = dict(public_environment(), PYTHONUNBUFFERED="1")
            env.pop("PYTHONPATH", None)
            env.pop("PYTHONHOME", None)
            proc = subprocess.Popen(
                [
                    args[0],
                    "-IB",
                    str(Path(__file__).resolve()),
                    str(lock.fileno()),
                    prefix,
                    *args,
                ],
                cwd=cwd,
                env=env,
                pass_fds=(lock.fileno(),),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        try:
            proc.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, daemon=True).start()
            return ExecResult(0, f"{unit} 已启动")
        return ExecResult(1, f"{unit} 启动失败，请查看服务日志")

    def _stop(self, unit):
        if self._state(unit) != "active":
            return ExecResult(0, f"{unit} 已停止")
        with _owned_file(self.base / f"{unit}.lock") as lock:
            token = lock.read(64)
            if not _locked(lock, observer=True):
                return ExecResult(0, f"{unit} 已停止")
            if not re.fullmatch(b"[0-9a-f]{32}", token):
                return ExecResult(1, "无法确认本地进程身份")
            with _owned_file(self.base / f"{unit}.stop") as stop:
                _record(stop, token)
            deadline = time.monotonic() + _STOP_SECONDS
            while _locked(lock, observer=True):
                if time.monotonic() >= deadline:
                    return ExecResult(1, f"{unit} 尚未退出，未强制结束")
                time.sleep(0.05)
        return ExecResult(0, f"{unit} 已停止")

    def action(self, op, unit):
        _check(unit, op)
        if not op:
            raise ValueError("缺少服务操作")
        if op in ("stop", "restart"):
            result = self._stop(unit)
            if op == "stop" or not result.ok:
                return result
        return self._start(unit)

    def logs(self, unit, lines=120):
        _check(unit)
        lines = _lines(lines)
        path = self.base / f"{unit}.log"
        if not path.exists():
            return ExecResult(0, "")
        with _owned_file(path) as log:
            log.seek(max(0, os.fstat(log.fileno()).st_size - 256_000))
            return ExecResult(
                0,
                b"\n".join(log.read(256_000).splitlines()[-lines:]).decode("utf-8", "replace"),
            )


if __name__ == "__main__":
    sys.exit(_watch(int(sys.argv[1]), sys.argv[2], sys.argv[3:]))
