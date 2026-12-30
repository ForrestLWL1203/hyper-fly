"""Validate the same target fields on the wizard, saved targets and operations."""

from dataclasses import dataclass, field, fields
from pathlib import Path
import re
import hashlib

PROJECT = Path(__file__).resolve().parents[3]
LOCAL_DIR = str(PROJECT / "run" / "launcher" / "hyper-fly")
VPS_DIR = "/opt/hyper-fly"
PORT = 8820
UNITS = ("dashboard", "runtime")
DNS = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def _port(value):
    if not re.fullmatch(r"[0-9]{1,5}", str(value)) or not 1 <= int(value) <= 65535:
        raise ValueError("端口无效")
    return int(value)


def _path(path):
    if not re.fullmatch(r"/[\w.\-/]+", path, re.ASCII) or any(
        seg in ("", ".", "..") for seg in path.split("/")[1:]
    ):
        raise ValueError("请输入不含空格、相对路径或特殊字符的绝对目录")
    return path


@dataclass
class DeployConfig:
    mode: str = "local"
    name: str = ""
    host: str = ""
    user: str = "root"
    ssh_port: int = 22
    key_path: str = ""
    host_fingerprint: str = ""
    password: str = field(default="", repr=False)
    app_dir: str = LOCAL_DIR
    port: int = PORT
    domain: str = ""
    dash_user: str = "admin"
    dash_password: str = field(default="", repr=False)
    scope: str = "all"
    confirm_runtime: bool = False

    @classmethod
    def parse(cls, data):
        values = {f.name: data[f.name] for f in fields(cls) if f.name in data}
        for key, value in values.items():
            if key == "confirm_runtime":
                if type(value) is not bool:
                    raise ValueError("确认值无效")
            elif key in ("port", "ssh_port"):
                values[key] = _port(value)
            elif not isinstance(value, str) or len(value) > 1024:
                raise ValueError("配置字段无效")
        cfg = cls(**values)
        if cfg.mode not in ("local", "vps") or cfg.scope not in (*UNITS, "all"):
            raise ValueError("目标类型或发布范围无效")
        cfg.app_dir = _path(
            values.get("app_dir") or (VPS_DIR if cfg.mode == "vps" else LOCAL_DIR)
        )
        if cfg.mode == "local":
            if Path(cfg.app_dir).resolve() == PROJECT or Path(
                cfg.app_dir
            ).resolve() != Path(cfg.app_dir):
                raise ValueError(
                    "本地部署需使用独立的真实目录，请勿使用源码目录或软链接"
                )
            path = Path(cfg.app_dir)
            if path.is_relative_to(PROJECT) and not path.is_relative_to(
                PROJECT / "run"
            ):
                raise ValueError("项目内的部署目录只能放在 run 下")
            cfg.host = cfg.key_path = cfg.password = cfg.host_fingerprint = ""
            cfg.domain = cfg.dash_password = ""
        else:
            cfg.host = cfg.host.strip().lower()
            cfg.domain = cfg.domain.strip().lower()
            if (
                len(cfg.host) > 253
                or not re.fullmatch(rf"{DNS}(?:\.{DNS})*", cfg.host)
                or cfg.user != "root"
            ):
                raise ValueError("请使用 VPS 主机名或 IPv4 地址和 root 账号")
            if cfg.host_fingerprint and not re.fullmatch(
                r"SHA256:[\w+/\-]{43}", cfg.host_fingerprint, re.ASCII
            ):
                raise ValueError("请填写完整的 SSH SHA256 主机指纹")
            if cfg.key_path:
                cfg.key_path = str(Path(cfg.key_path).expanduser())
                if not Path(cfg.key_path).is_absolute():
                    raise ValueError("SSH 私钥路径必须为绝对路径")
            if cfg.domain:
                if len(cfg.domain) > 253 or not re.fullmatch(
                    rf"(?:{DNS}\.)+[a-z]{{2,63}}", cfg.domain
                ):
                    raise ValueError("域名格式无效，请勿包含协议或端口")
                if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,63}", cfg.dash_user):
                    raise ValueError("访问账号格式无效")
                if cfg.dash_password and (
                    len(cfg.dash_password) < 12
                    or len(cfg.dash_password.encode()) > 72
                    or not cfg.dash_password.isprintable()
                ):
                    raise ValueError("访问密码至少 12 字符，最多 72 字节，不含控制字符")
        cfg.name = cfg.name.strip() or cfg.host or "本机"
        return cfg

    @property
    def id(self):
        key = self.app_dir if self.mode == "local" else f"{self.host}:{self.ssh_port}"
        return self.mode + "-" + hashlib.sha256(key.encode()).hexdigest()[:16]

    def public(self):
        return {
            "id": self.id,
            **{
                k: getattr(self, k)
                for k in (
                    "name",
                    "mode",
                    "host",
                    "user",
                    "ssh_port",
                    "key_path",
                    "host_fingerprint",
                    "app_dir",
                    "port",
                    "domain",
                    "dash_user",
                )
            },
        }

    @property
    def url(self):
        return (
            f"https://{self.domain}" if self.domain else f"http://127.0.0.1:{self.port}"
        )
