"""Small parameter DTOs. No history, order index, model response or prompt in JSON."""

from contextlib import nullcontext
from decimal import localcontext

from fly.decision.context import Texts
from fly.model import check, integer, keys
from fly.precision import CONTEXT, decimal, positive
from fly.runtime.compact_state import is_compact, references
from fly.runtime.options import Options, ReviewOptions, read_options
from fly.runtime.preferences import WAVE_MODES, read_preferences, save_preferences
from fly.runtime.risk_settings import risk_preset
from fly.store import _unpack
from fly.strategies import STRATEGIES, payload
from . import mapper
from .decisions import _text
from .reader import _CHANNEL, _calendar_health, _model, _status, validated_path


def _number(value):
    return format(decimal(value).normalize(), "f")


def _input(raw, divisor=1):
    check(isinstance(raw, str) and len(raw) <= 24, "INVALID_RISK")
    return _number(positive(raw) / divisor)


def parse_patch(data):
    keys(data, "revision", "general risk waveMode")
    revision = integer(data["revision"])
    wave_mode = data.get("waveMode")
    if "waveMode" in data:
        check(wave_mode in WAVE_MODES, "INVALID_WAVE_MODE")
    general = None
    if "general" in data:
        v = data["general"]
        keys(v, "review ask mode hours min rounds")
        check(integer(v["rounds"], minimum=1) < 2**53, "INVALID_ROUNDS")
        general = ReviewOptions(
            enabled=v["review"], ask_ai=v["ask"], mode=v["mode"], hours=v["hours"],
            rounds=v["rounds"], min_hours=v["min"],
        )
    profiles = {}
    if "risk" in data:
        keys(data["risk"], "", " ".join(STRATEGIES))
        check(data["risk"], "EMPTY_RISK")
        with localcontext(CONTEXT):
            for name, values in data["risk"].items():
                keys(values, "first exposure risk")
                profile = dict(
                    first_multiple=_input(values["first"], 100),
                    exposure_multiple=_input(values["exposure"]),
                    risk_fraction=_input(values["risk"], 100),
                )
                risk_preset(name, profile)
                profiles[name] = profile
    check(profiles or general is not None or wave_mode is not None, "EMPTY_SETTINGS")
    return revision, profiles, general, wave_mode


def _risk(style, profiles, initial):
    if style in profiles:
        preset = risk_preset(style, profiles[style])
    elif initial and initial.get("strategy") == style:
        preset = initial
    else:
        preset = payload(style)
    return dict(
        first=_number(positive(preset["first_multiple"]) * 100),
        exposure=_number(preset["exposure_target"]),
        risk=_number(positive(preset["risk_target"]["value"]) * 100),
        adds=integer(preset["adverse_limit"]),
    )


def _read(out):
    # Delay the import so Board can dispatch settings requests before _sync.
    from .board import _Read

    return _Read(validated_path(out))


def _has_account(out):
    path = out / "paper.sqlite"
    check(not out.is_symlink() and not path.is_symlink(), "INVALID_ACCOUNT")
    return path.exists()


def _contract_limit(reader=None):
    # Tiers can change after Init. Read the current cut without rebuilding
    # orders, fills or any other trade history for the settings page.
    if reader is None:
        return int(payload("aggressive")["tiers"][0]["maxLeverage"])
    row = reader.db.execute("SELECT batch,payload FROM checkpoint WHERE id=1").fetchone()
    check(row and row[0] == reader.last_batch, "INVALID_CHECKPOINT")
    raw = row[1]
    state = references(raw)[0] if is_compact(raw) else _unpack(raw)
    return state.config.contract_leverage


def parameters(out, saved=None):
    saved = saved or read_preferences(out)
    equity, initial, legacy = "5000", None, Options("")
    wave_mode = None
    if _has_account(out):
        with _read(out) as reader:
            limit = _contract_limit(reader)
            cp = reader.checkpoint()
            if "plan_clock" in cp["runtime"]:
                wave_mode = saved.wave_mode or cp["runtime"]["plan_clock"].get("wave_mode", "OFF")
                check(wave_mode in WAVE_MODES, "INVALID_WAVE_MODE")
            # Both singleton rows and the first Init use existing PK / unique indexes.
            account, mark = reader.db.execute(
                "SELECT a.payload,m.mark FROM account a,market_state m WHERE a.id=1 AND m.id=1"
            ).fetchone()
            equity = _number(_unpack(account).equity(decimal(mark)))
            if len(saved.profiles) < len(STRATEGIES):
                first = reader.db.execute(
                    "SELECT payload FROM inputs WHERE batch=1 AND ordinal=0"
                ).fetchone()
                check(first, "MISSING_INIT")
                initial = _unpack(first[0]).payload
            if not saved.review and (out / "settings.json").exists():
                legacy = read_options(out, cp["recorder"]["session"])
    else:
        limit = _contract_limit()
    review = saved.effective(legacy).review
    result = dict(
        revision=saved.revision,
        equity=equity,
        maxLeverage=str(limit),
        risk={style: _risk(style, saved.profiles, initial) for style in STRATEGIES},
        general=dict(
            review=review.enabled, ask=review.ask_ai, mode=review.mode,
            rounds=review.rounds, hours=review.hours, min=review.min_hours,
        ),
    )
    if wave_mode is not None:
        result["waveMode"] = wave_mode
    return result


def update(out, revision, profiles, general, wave_mode=None):
    with localcontext(CONTEXT):
        # Only validate edited styles. Existing targets can exceed a newly
        # reduced contract limit, and must remain readable and editable.
        if profiles or wave_mode is not None:
            with (_read(out) if _has_account(out) else nullcontext()) as reader:
                if wave_mode is not None:
                    check(reader is not None and "plan_clock" in reader.checkpoint()["runtime"],
                          "WAVE_REQUIRES_PLAN_MODE")
                if profiles:
                    limit = _contract_limit(reader)
                    check(
                        all(decimal(p["exposure_multiple"]) <= limit for p in profiles.values()),
                        "EXPOSURE_EXCEEDS_CONTRACT",
                    )
        saved = save_preferences(out, revision, profiles=profiles, review=general, wave_mode=wave_mode)
        return parameters(out, saved)


def root_prompt(out, strategy):
    check(strategy in STRATEGIES, "INVALID_STRATEGY")
    text = None
    if _has_account(out):
        with _read(out) as reader:
            cp = reader.checkpoint()
        rt = cp["runtime"]
        check(rt["trader"] in STRATEGIES, "INVALID_STRATEGY")
        if strategy == rt["trader"]:
            text = cp["style"]
        else:
            other = rt.get("strategy_state", {}).get("inactive", {}).get(strategy)
            if other is not None:
                text = other["style"]
    # Validate the committed strategy and export only its portable trading text.
    return (Texts.read(trader=strategy, saved_style=text).style + "\n").encode("utf-8")


def header(out, token, now):
    """Use the engine heartbeat and singleton checkpoint, never the position/decision caches."""
    from fly import control

    info = control.view(out) if token else None
    active = info["strategy"] if info else None
    status = dict(now=None, accountVersion=0, versions=dict(settings=read_preferences(out).revision))
    health = dict.fromkeys(("book", "mark", "binance", "ai", "calendar"), "已停止")
    if _has_account(out):
        with _read(out) as reader:
            cp = reader.checkpoint()
            status["accountVersion"] = reader.db.execute("SELECT version FROM account WHERE id=1").fetchone()[0]
        rt = cp["runtime"]
        active = rt["trader"]
        check(active in STRATEGIES, "INVALID_STRATEGY")
        if info:
            for attempt in range(2):
                target = info.get("target") if info["pending"] == "switch" else None
                if active in (info["strategy"], target):
                    break
                check(not attempt, "MISMATCHED_ACCOUNT")
                newer = control.view(out)
                check(newer["revision"] != info["revision"], "MISMATCHED_ACCOUNT")
                info = newer
        status["now"] = cp["now"]
        monitor = _status(out / "status.json", cp["recorder"]["session"], now)
        running = not rt["closing"] and (not info or info["mode"] != "STOPPED")
        if running:
            for field, channel in (("book", "hl_book"), ("mark", "hl_mark"), ("binance", "binance_book")):
                health[field] = _CHANNEL.get(monitor.get(channel), "失联" if not monitor else "待机")
            health["ai"] = "决策中" if cp["in_flight"] else "待机"
            if not monitor.get("running"):
                health["ai"] = "失联"
            elif monitor.get("paused_until_ms") or (
                info and info["mode"] == "PAUSED" and not decimal(monitor.get("qty_btc") or "0")
            ):
                health["ai"] = "暂停"
            health["calendar"] = _calendar_health(cp, monitor.get("calendar"))
        if not info:
            status.update(model=_model(cp), running=running and bool(monitor.get("running")))
    elif not info:
        raise FileNotFoundError
    else:
        check(info["mode"] == "STOPPED" or info["pending"] == "start", "MISSING_LEDGER")
    if info:
        status.update(model=_text(info["model"], 96) or "未知", control=mapper.control(info, token))
        if not info["online"]:
            health.update(dict.fromkeys(health, "失联"))
            health["calendar"] = "已停止"
        elif info["pending"] in ("stop", "switch") or info["mode"] == "STOPPING":
            health["ai"] = "已停止"
    status.update(health=health, strategy=active)
    if status["now"] is not None and (info or running):
        mapper.apply_model_alert(status, monitor, rt)
    return mapper.status(status, None, "settings")
