"""Single-account operator settings. Probe outside locks, recheck revision at commit."""

from hashlib import sha256
import json
import re
from secrets import token_hex
from time import time_ns

from fly import control, model_access as access
from fly.credentials import KEYS
from fly.model import check, keys
from fly.models import catalog
from fly.replay import load_json
from .agent_verify import verify_agent
from .model_probe import probe_model
from . import secrets


_ACTIONS = {
    "saveKey": "provider envelope",
    "verifyKey": "provider",
    "enable": "provider confirmed",
    "saveAgent": "main agent envelope",
    "verifyAgent": "",
    "cancelEnable": "confirmed",
}
_MESSAGES = {
    "INVALID_ENVELOPE": "凭证未能解密，请刷新页面后重试",
    "STALE_ACCOUNT": "账户配置已更新，请重新核对",
    "UNVERIFIED": "该模型的 API Key 尚未验证通过",
    "MISSING_KEY": "请先配置 API Key",
    "SAME_MODEL": "该模型已启用或等待生效",
    "PROBE_AUTH": "API Key 无效或没有访问权限",
    "PROBE_BALANCE": "模型账户余额或可用额度不足，请补充后重新验证",
    "PROBE_MODEL": "该模型不可用，请检查模型配置和访问权限",
    "PROBE_REPLY": "模型没有返回完整有效的验证结果，请重试",
    "PROBE_LIMIT": "服务商限制了请求，请检查额度或稍后重试",
    "PROBE_TIMEOUT": "验证超时，请稍后重试",
    "PROBE_NETWORK": "暂时无法连接模型服务，请稍后重试",
    "AGENT_ADDRESS": "请检查主账户和 Agent 地址，二者必须不同",
    "AGENT_PRIVATE_KEY": "Agent 私钥格式无效",
    "AGENT_KEY_MISMATCH": "私钥与 Agent 地址不匹配",
    "AGENT_NOT_MASTER": "请填写主账户地址",
    "AGENT_NOT_UNIFIED": "仅支持 Unified 主账户",
    "AGENT_OWNER_MISMATCH": "Agent 不属于该主账户",
    "AGENT_NOT_AUTHORIZED": "主账户未授权该具名 Agent",
    "AGENT_EXPIRED": "Agent 授权已过期，请更换",
    "AGENT_UNAVAILABLE": "暂时无法查询授权，请稍后重试",
    "AGENT_DEPENDENCY": "请在 Launcher 更新看板验证依赖",
    "MAIN_LOCKED": "更换 Agent 时不能修改主账户",
    "NO_AGENT": "请先设置 Agent",
}
_WALLET = "account.agent.json"
_KEK = "account.agent.wrap"


def failure(exc):
    code = str(exc) if type(exc) is ValueError else ""
    if code in _MESSAGES:
        return (409 if code == "STALE_ACCOUNT" else 422), _MESSAGES[code]
    return 503, "无法确认账户配置，请刷新后重试"


def parse(body):
    keys(body, "revision action", "provider confirmed main agent envelope")
    action = body["action"]
    check(type(action) is str and action in _ACTIONS, "INVALID_ACTION")
    keys(body, "revision action " + _ACTIONS[action])
    check(
        type(body["revision"]) is str and re.fullmatch("[0-9a-f]{32}", body["revision"]),
        "INVALID_REVISION",
    )
    if "provider" in body:
        check(type(body["provider"]) is str and body["provider"] in KEYS, "INVALID_PROVIDER")
    if action in ("enable", "cancelEnable"):
        check(body["confirmed"] is True, "MISSING_CONFIRMATION")
    if action == "saveAgent":
        for field in ("main", "agent"):
            check(
                type(body[field]) is str and re.fullmatch("0x[0-9a-f]{40}", body[field]), "AGENT_ADDRESS"
            )
    if "envelope" in body:
        keys(body["envelope"], "iv wrapped ciphertext")
    return body


def _now():
    return time_ns() // 1_000_000


def _wallet(folder):
    try:
        data = load_json(access.read(folder / _WALLET, secret=True))
    except FileNotFoundError:
        return None
    keys(data, "main agent expires verified box")
    for field in ("main", "agent"):
        check(type(data[field]) is str and re.fullmatch("0x[0-9a-f]{40}", data[field]), "INVALID_WALLET")
    check(
        type(data["expires"]) is int
        and 0 < data["expires"] <= 253402300799999
        and type(data["verified"]) is bool,
        "INVALID_WALLET",
    )
    return data


def _catalog(folder, cfg):
    return folder / cfg["config"] if "config" in cfg else catalog.DEFAULT


def _stamp(path):
    try:
        info = path.lstat()
        return (info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        return None


def revision(root, now=None):
    """Cheap SSE check. No model probes, key material, wallet decryption or ledger scan."""
    now = _now() if now is None else now
    folder = root.parent
    cfg = access.runtime_config(root)
    info = control.view(root)
    wallet = _wallet(folder)
    paths = [folder / "runtime.json", _catalog(folder, cfg), folder / _WALLET, folder / _KEK]
    for provider in KEYS:
        paths.extend([folder / f"{provider}.key", access.proof_path(root, provider)])
    signature = [
        info["model"],
        info.get("model_ref"),
        bool(wallet and wallet["expires"] <= now),
        *map(_stamp, paths),
    ]
    return sha256(json.dumps(signature).encode()).hexdigest()[:32]


def _wallet_payload(folder, data, now):
    if not data:
        return None
    return dict(
        main=data["main"],
        agent=data["agent"][:6] + "…" + data["agent"][-4:],
        expires=data["expires"],
        verified=data["verified"]
        and data["expires"] > now
        and (folder / _KEK).is_file()
        and not (folder / _KEK).is_symlink(),
    )


def _snapshot(root):
    now = _now()
    rev = revision(root, now)
    cfg = access.runtime_config(root)
    _, profiles = catalog.load(_catalog(root.parent, cfg))
    selected = cfg.get("provider")
    info = control.view(root)
    loaded = info.get("model_ref")
    active = (
        loaded.split(":")[0]
        if loaded
        else next((p for p, item in profiles.items() if item.model == info["model"]), None)
    )
    models = {}
    pending = selected if selected != active else None
    for provider, profile in profiles.items():
        entry = models[provider] = dict(model=profile.model)
        try:
            secret = access.provider_key(root, provider)
        except FileNotFoundError:
            continue
        # Never reveal a full short value, including manually provisioned test keys.
        entry["tail"] = secret[-4:] if len(secret) >= 8 else "****"
        ref = access.identity(profile, secret)
        record = access.verification(root, provider, ref)
        if record:
            entry.update(verified=record["verified"], at=record["at"])
        if provider == selected == active and loaded and loaded != ref:
            pending = selected
    wallet = _wallet(root.parent)
    check(rev == revision(root, now), "STALE_ACCOUNT")
    dto = dict(
        revision=rev,
        active=active,
        pending=pending,
        models=models,
        wallet=_wallet_payload(root.parent, wallet, now),
    )
    return dto, cfg, profiles, wallet


def public(root):
    with access.locked(root, shared=True):
        return _snapshot(root)[0]


def _wallet_key(folder, create=False):
    path = folder / _KEK
    if create and not path.exists() and not path.is_symlink():
        access.write(path, token_hex(32))
    return bytes.fromhex(access.read(path, secret=True))


def _store_agent(folder, fields, secret):
    box = secrets.encrypt(secret, _wallet_key(folder, create=True), fields)
    access.write(folder / _WALLET, dict(fields, box=box))


def _model_result(root, profile, secret, replace, valid):
    folder = root.parent
    record = dict(at=_now(), verified=valid, ref=access.identity(profile, secret))
    proof = access.proof_path(root, profile.provider)
    previous = None
    if replace:
        try:
            old_ref = access.identity(profile, access.provider_key(root, profile.provider))
            if old_ref != record["ref"]:
                previous = access.verification(root, profile.provider, old_ref)
        except FileNotFoundError:
            pass
    proof.parent.mkdir(mode=0o700, exist_ok=True)
    # Keep the previous receipt valid until the atomic key rename commits.
    # Recovery after either rename selects only the actual key on disk.
    access.write(proof, [record, previous] if previous else [record])
    if replace:
        access.write(folder / f"{profile.provider}.key", secret)
        if previous:
            access.write(proof, [record])


def update(root, body, wrapper):
    action, expected = body["action"], body["revision"]
    provider = body.get("provider")
    with access.locked(root, shared=True):
        dto, cfg, profiles, wallet = _snapshot(root)
        check(expected == dto["revision"], "STALE_ACCOUNT")
        if action == "enable":
            check(dto["models"][provider].get("verified") is True, "UNVERIFIED")
            check(provider not in (dto["active"], dto["pending"]), "SAME_MODEL")
        elif action == "cancelEnable":
            active = dto["active"]
            check(dto["pending"] and dto["pending"] != active, "STALE_ACCOUNT")
            if active:
                check(dto["models"][active].get("verified") is True, "UNVERIFIED")
                # Revoking a switch may restore only the very same loaded key.
                ref = control.view(root).get("model_ref")
                check(
                    ref and ref == access.identity(profiles[active], access.provider_key(root, active)),
                    "UNVERIFIED",
                )
            else:
                check(
                    control.view(root)["model"] == "本地模拟" or not (root / "costs.sqlite").exists(),
                    "UNVERIFIED",
                )
        elif action == "verifyKey":
            check("tail" in dto["models"][provider], "MISSING_KEY")
            secret = access.provider_key(root, provider)
        elif action == "verifyAgent":
            check(wallet, "NO_AGENT")
            fields = {k: wallet[k] for k in ("main", "agent", "verified", "expires")}
            secret = secrets.decrypt(wallet["box"], _wallet_key(root.parent), fields)
        elif action == "saveAgent":
            check(not wallet or wallet["main"] == body["main"], "MAIN_LOCKED")
    if "envelope" in body:
        secret = wrapper.unseal(body)

    # A provider may take seconds to reply. Do not block status, emergency
    # controls, startup or snapshots while waiting for it.
    error = None
    if action in ("verifyKey", "saveKey"):
        try:
            probe_model(profiles[provider], secret)
        except ValueError as exc:
            # A timeout, rate limit or malformed reply is not evidence of
            # revocation. Preserve prior verification; never create a new one.
            if action == "saveKey" or str(exc) not in ("PROBE_AUTH", "PROBE_MODEL"):
                raise
            error = exc
    elif action in ("saveAgent", "verifyAgent"):
        source = wallet if action == "verifyAgent" else body
        main, agent = source["main"], source["agent"]
        try:
            expiry = verify_agent(main, agent, secret)
            check(expiry > _now(), "AGENT_EXPIRED")
        except ValueError as exc:
            if action == "saveAgent" or str(exc) in ("AGENT_UNAVAILABLE", "AGENT_DEPENDENCY"):
                raise
            error = exc
            expiry = wallet["expires"]

    with access.locked(root):
        check(expected == revision(root), "STALE_ACCOUNT")
        if action == "enable":
            access.write(root.parent / "runtime.json", dict(cfg, mode="api", provider=provider))
        elif action == "cancelEnable":
            restored = dict(cfg, provider=active) if active else dict(mode="mock")
            if "strategy" in cfg:
                restored["strategy"] = cfg["strategy"]
            access.write(root.parent / "runtime.json", restored)
        elif provider:
            _model_result(root, profiles[provider], secret, action == "saveKey", error is None)
        else:
            fields = dict(main=main, agent=agent, expires=expiry, verified=error is None)
            _store_agent(root.parent, fields, secret)
        if error:
            raise error
        return _snapshot(root)[0]
