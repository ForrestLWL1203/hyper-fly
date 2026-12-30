"""Identical command and file interface for local processes and fingerprint-pinned SSH."""

from dataclasses import dataclass
import base64
import hashlib
import hmac
import os
from pathlib import Path
import shlex
import subprocess
import time

from . import targets

_q = shlex.quote


@dataclass
class ExecResult:
    code: int
    out: str

    @property
    def ok(self):
        return self.code == 0


class Executor:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def exists(self, path):
        return self.run("test -e " + _q(str(path))).ok

    def put_text(self, path, text, mode=0o644):
        self.put_bytes(path, text.encode(), mode)

    def put_text_if_changed(self, path, text, mode=0o644):
        current = self.run("cat " + _q(str(path)))
        if current.ok and current.out == text:
            return False
        self.put_text(path, text, mode)
        return True


class LocalExecutor(Executor):
    def run(self, cmd, on_line=None, timeout=60):
        result = subprocess.run(
            cmd,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        if on_line:
            for line in result.stdout.splitlines():
                on_line(line)
        return ExecResult(result.returncode, result.stdout)

    def put_bytes(self, path, data, mode=0o600):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
        with os.fdopen(fd, "wb") as f:
            os.fchmod(fd, mode)
            f.write(data)

    def close(self):
        pass


def _fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class SSHExecutor(Executor):
    def __init__(self, cfg):
        try:
            import paramiko
        except ImportError:
            raise ValueError(
                "VPS 需要 SSH 依赖，请使用 launcher.command 或安装 fly/launcher/requirements.txt"
            ) from None

        # Honour pins from older Launcher versions even when the connection
        # comes from the new-target form or a stale tab.
        saved_pin = (targets.get(cfg.id) or {}).get("host_fingerprint")

        class Pin(paramiko.MissingHostKeyPolicy):
            def missing_host_key(self, client, hostname, key):
                observed = _fingerprint(key)
                for pin in (saved_pin, cfg.host_fingerprint):
                    if pin and not hmac.compare_digest(pin, observed):
                        raise ValueError(targets.HOST_CHANGED)
                targets.check_host(cfg, key)

        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(Pin())
        try:
            self.client.connect(
                cfg.host,
                username=cfg.user,
                port=cfg.ssh_port,
                password=cfg.password or None,
                key_filename=cfg.key_path or None,
                timeout=12,
                auth_timeout=15,
                banner_timeout=12,
                allow_agent=False,
                look_for_keys=False,
            )
            key = self.client.get_transport().get_remote_server_key()
            targets.check_host(cfg, key, remember=True)
            cfg.host_fingerprint = _fingerprint(key)
        except Exception as exc:
            self.close()
            if isinstance(exc, ValueError) and str(exc) == targets.HOST_CHANGED:
                raise
            raise ValueError(
                f"SSH 连接失败，请检查地址和凭据（{type(exc).__name__}）"
            ) from None

    def run(self, cmd, on_line=None, timeout=60):
        deadline = time.monotonic() + (timeout or 60)
        out = bytearray()
        with self.client.get_transport().open_session(timeout=15) as channel:
            channel.set_combine_stderr(True)
            channel.settimeout(timeout)
            channel.exec_command(cmd)
            while True:
                if time.monotonic() > deadline:
                    raise TimeoutError("VPS 命令超时")
                if channel.recv_ready():
                    out.extend(channel.recv(32768))
                elif channel.exit_status_ready():
                    break
                else:
                    time.sleep(0.04)
            result = ExecResult(
                channel.recv_exit_status(), out.decode(errors="replace")
            )
            if on_line:
                for line in result.out.splitlines():
                    on_line(line)
            return result

    def put_bytes(self, path, data, mode=0o600):
        with self.client.open_sftp() as sftp:
            sftp.get_channel().settimeout(60)
            with sftp.file(str(path), "wb") as f:
                f.set_pipelined(True)
                f.write(data)
            sftp.chmod(str(path), mode)

    def close(self):
        self.client.close()


def connect(cfg):
    return LocalExecutor() if cfg.mode == "local" else SSHExecutor(cfg)
