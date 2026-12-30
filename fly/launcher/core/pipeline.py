"""Run one wizard action in the background. Progress survives browser disconnection."""

from collections import OrderedDict
from contextlib import contextmanager, ExitStack
import secrets
import threading

from . import environment, release, source_access, targets
from .ssh import connect


@contextmanager
def exclusive(ex, cfg):
    lock = cfg.app_dir + "/.launcher-lock"
    environment.check(
        ex, f"mkdir {lock}", "已有运维任务，或上次操作异常退出。请核实目标锁"
    )
    try:
        yield
    finally:
        if not ex.run(f"rmdir {lock}").ok:
            raise ValueError("无法释放目标锁，请核对部署结果和目录权限")


def execute(cfg, phase, step, emit):
    with connect(cfg) as ex:
        with step("check"):
            environment.validate_platform(ex, cfg)
            environment.layout(ex, cfg)
            if phase == "deploy":
                if cfg.mode == "vps" and (not cfg.key_path or cfg.password):
                    raise ValueError("首次密码接入需先准备环境并验证 SSH 密钥")
                publication = release.Publication(ex, cfg, emit)
                publication.inspect()
        if phase == "prepare":
            if cfg.mode == "vps":
                with step("key"):
                    environment.prepare_ssh(ex, cfg)
                    targets.save(cfg, prepared=True)
            with step("tools"):
                environment.prepare_tools(ex, cfg)
                targets.save(cfg, prepared=True)
            if cfg.mode == "vps":
                with step("source"):
                    source_access.ensure_key(ex, cfg)
                    emit("部署公钥已就绪。重新检查环境后可复制公钥并授权 GitHub 只读访问。")
            return
        environment.layout(ex, cfg, create=True)
        with exclusive(ex, cfg):
            # Resolve main once. Changing the remote during a build cannot mix versions.
            with ExitStack() as sources:
                source = None
                if cfg.mode == "vps":
                    with step("source"):
                        source = sources.enter_context(source_access.checkout(ex, cfg, emit))
                for unit in publication.units:
                    with step(unit):
                        publication.staged[unit] = release.stage(ex, cfg, unit, emit, source=source)
            try:
                with step("activate"):
                    publication.preflight()
                    publication.activate(publication.units[0])
                if "dashboard" in publication.units and cfg.mode == "vps":
                    from . import domain

                    with step("domain"):
                        emit(domain.apply(ex, cfg))
                if cfg.scope == "all":
                    with step("activate_runtime"):
                        # Publish and remember the working reader and its route
                        # before disturbing the engine that protects open positions.
                        publication.commit_dashboard()
                        targets.save(cfg)
                        publication.activate("runtime")
            except Exception:
                publication.rollback()
                raise
            with step("save"):
                if cfg.scope != "all":
                    targets.save(cfg)
                for unit in publication.units:
                    try:
                        if not release.prune(ex, cfg, unit, publication.previous[unit]):
                            emit("清理旧版本失败，请核查磁盘空间")
                    except Exception:
                        emit("发布已完成，未能确认旧版本清理情况")


def message(exc):
    if type(exc) is ValueError:
        return str(exc)[:480]
    if isinstance(exc, TimeoutError):
        return "操作超时，请先核对目标状态"
    return f"操作失败（{type(exc).__name__}），请检查环境和服务日志"


class Job:
    def __init__(self, cfg, phase):
        self.key = secrets.token_hex(16)
        self.phase = phase
        self.target = cfg.id
        self.events = []
        self.condition = threading.Condition()
        self.current = "check"
        steps = {"check": "检查目标与部署目录"}
        if phase == "prepare":
            if cfg.mode == "vps":
                steps["key"] = "验证 SSH 运维密钥"
            steps["tools"] = "准备运行依赖"
            if cfg.mode == "vps":
                steps["source"] = "准备 GitHub 只读部署密钥"
        else:
            if cfg.mode == "vps":
                steps["source"] = "从 GitHub 获取 main 版本"
            if cfg.scope != "runtime":
                steps["dashboard"] = "构建并预检 Dashboard"
            if cfg.scope != "dashboard":
                steps["runtime"] = "打包并预检模拟引擎"
            steps["activate"] = "切换并检查 Dashboard" if cfg.scope == "all" else "切换版本并检查服务"
            if cfg.mode == "vps" and cfg.scope != "runtime":
                steps["domain"] = "核对域名与 HTTPS"
            if cfg.scope == "all":
                steps["activate_runtime"] = "切换并检查模拟引擎"
            steps["save"] = "清理旧版" if cfg.scope == "all" else "保存目标并清理旧版"
        self.add("begin", steps=[dict(id=k, title=v) for k, v in steps.items()])

    def add(self, kind, **data):
        with self.condition:
            self.events.append(dict(type=kind, **data))
            self.condition.notify_all()

    def stream(self):
        index = 0
        while True:
            with self.condition:
                self.condition.wait_for(lambda: len(self.events) > index, timeout=8)
                event = self.events[index] if len(self.events) > index else None
            yield event
            if event:
                index += 1
                if event["type"] == "end":
                    return

    @contextmanager
    def step(self, sid):
        self.current = sid
        self.add("step", id=sid, status="running")
        yield
        self.add("step", id=sid, status="done")

    def run(self, cfg):
        try:
            execute(
                cfg,
                self.phase,
                self.step,
                lambda line: self.add("log", step=self.current, line=line),
            )
        except Exception as exc:
            reason = message(exc)
            self.add("step", id=self.current, status="error", error=reason)
            self.add(
                "end", ok=False, error=reason, phase=self.phase, failed=self.current
            )
        else:
            self.add(
                "end",
                ok=True,
                phase=self.phase,
                url=cfg.url,
                artifacts={"targetId": cfg.id},
            )


class Queue:
    def __init__(self):
        self.jobs = OrderedDict()
        self.busy = threading.Lock()

    @contextmanager
    def reserve(self):
        if not self.busy.acquire(blocking=False):
            raise ValueError("已有部署或运维任务正在执行")
        try:
            yield
        finally:
            self.busy.release()

    def start(self, cfg, phase):
        if not self.busy.acquire(blocking=False):
            raise ValueError("已有部署或运维任务正在执行")

        def task():
            try:
                job.run(cfg)
            finally:
                self.busy.release()

        try:
            job = Job(cfg, phase)
            self.jobs[job.key] = job
            if len(self.jobs) > 24:
                self.jobs.popitem(last=False)
            threading.Thread(target=task, daemon=False).start()
        except Exception:
            self.busy.release()
            raise
        return {"jobId": job.key}
