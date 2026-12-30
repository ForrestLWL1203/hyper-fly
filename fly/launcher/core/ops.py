"""Service operations are explicitly separate from any order or position controls."""

import re
from . import environment, release, services, targets
from .model import UNITS
from .pipeline import exclusive
from .ssh import _q, connect


def _mode(ex, cfg):
    if not ex.exists(cfg.app_dir + "/run/runtime.json"):
        if ex.exists(f"{cfg.app_dir}/run/account/costs.sqlite"):
            return "配置缺失"
        return "未启用模型"
    probe = f"""import json
with open('{cfg.app_dir}/run/runtime.json') as f:
    obj=json.load(f)
print(obj['mode'] if obj['mode'] in ('api','mock','disabled') else 'invalid')
"""
    result = ex.run(f"{environment.python(cfg)} -B -c {_q(probe)}")
    return {"api": "API · 按配置计费", "mock": "未启用模型", "disabled": "未启用模型"}.get(
        result.out.strip(), "配置异常"
    )


def status(cfg):
    with connect(cfg) as ex:
        environment.layout(ex, cfg)
        states = services.for_mode(ex, cfg).status()
        versions = {
            name: release.current(ex, cfg, name).removeprefix("releases/")[:12] or "—"
            for name in UNITS
        }
        http = release.http_status(ex, cfg) if states["dashboard"] == "active" else "—"
        tunnel = ""
        if cfg.mode == "vps" and not cfg.domain:
            known = _q("UserKnownHostsFile=" + str(targets.host_file(cfg)))
            tunnel = (
                f"ssh -N -o StrictHostKeyChecking=yes -o {known} -o IdentitiesOnly=yes "
                f"-L 127.0.0.1:{cfg.port}:127.0.0.1:{cfg.port} "
                f"-p {cfg.ssh_port} -i {_q(cfg.key_path)} {cfg.user}@{cfg.host}"
            )
        return dict(
            ok=True,
            services=states,
            versions=versions,
            url=cfg.url,
            tunnel=tunnel,
            dashboardHttp=http,
            runtimeMode=_mode(ex, cfg),
        )


def run(cfg, data, *, logs=False):
    unit = data.get("unit")
    op = data.get("op")
    if unit not in UNITS or (not logs and op not in ("start", "stop", "restart")):
        raise ValueError("服务或操作无效")
    if not logs and unit == "runtime" and not cfg.confirm_runtime:
        raise ValueError("请确认模拟引擎操作。停机期间不会执行模拟保护")
    with connect(cfg) as ex:
        environment.layout(ex, cfg)
        svc = services.for_mode(ex, cfg)
        if logs:
            result = svc.logs(unit, data.get("lines", 120))
            release.ensure(result, "无法读取服务日志")
            return dict(
                ok=True,
                detail=re.sub(r"sk-[\w-]{10,}", "[已隐藏]", result.out[-240000:]),
            )
        with exclusive(ex, cfg):
            if not release.current(ex, cfg, unit):
                raise ValueError("请先部署所选组件")
            result = svc.action(op, unit)
            release.ensure(result, "操作失败，请核对服务状态和日志")
            if op != "stop":
                release.healthy(ex, cfg, svc, unit)
            elif svc.status()[unit] == "active":
                raise ValueError("尚未确认服务退出，请稍后复查")
            return dict(
                ok=True,
                detail={
                    "start": "服务已启动",
                    "restart": "服务已重启",
                    "stop": "服务已停止",
                }[op],
            )
