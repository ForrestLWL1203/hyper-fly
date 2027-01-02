"""Synthetic execution checks, never signals or estimates of an investment edge."""

from fly.market.candles import HOUR, MINUTE
from .replay import Window

T = 1_800_000_000_000


def _event(at, kind, **data):
    return dict(venue="hl", kind=kind, recv_ms=T + at, exchange_ms=T + at, payload=data)


def _quote(at, mark, *, side="SELL", trade=True):
    yield _event(at, "context", mark=str(mark))
    yield _event(at, "book", book_id=f"b{at}", bids=[[str(mark-1), "1"]], asks=[[str(mark+1), "1"]])
    if trade:
        yield _event(at, "trade", side=side, px=str(mark), qty="0.2", tid=f"t{at}")


def _start():
    # Four fully closed hours available at the first cut, before any reply.
    bars = [[T - i * HOUR, "49410", "51200" if i == 4 else "50300", "48300", "49450", "1"]
            for i in (4, 3, 2, 1)]
    yield _event(0, "seed", interval="1h", rows=bars)
    yield from _quote(0, 49499)


def _path():
    yield from _start()
    yield from _quote(1900, 49419)
    yield from _quote(1980, 49418)


def _wait(item):
    if "proposal_id" in item:
        reply = dict(action="WAIT", why="未登记其他机会")
        if "OPEN" in item["actions"]:
            reply["intent"] = "NO_SETUP"
        return reply
    reply = dict(action="WAIT", why="维持原有安排", review="观察计划执行")
    if item["held"]:
        reply["plan_state"] = "valid"
    if "management" not in item:
        reply["next_min"] = 5 if item["held"] else 15
    return reply


def _entry(item, long):
    base = dict(action="OPEN", direction="LONG" if long else "SHORT",
                why="按固定样例验证授权与成交", leverage=5, qty="0.040", execution="IOC",
                limit_px="49500" if long else "50290", ttl_ms=30000,
                basis_tf="4h", horizon_min=240)
    stop, target = ("48300", "50300") if long else ("51200", "49500")
    ref = "1h.low" if long else "4h.high"
    if long:
        base["trigger"] = dict(operator="<=", value="49420", ttl_ms=60000)
    if "proposal_id" not in item:
        return dict(base, next_min=5, invalid_if="原结构失效",
                    plan=dict(stop_mark_px=stop, take_profit=dict(limit_px=target)))
    plan = dict(base, method="PULLBACK", anchor=ref, structure_tf=ref.split(".")[0],
                invalidation=dict(ref=ref, confirm="MARK"), on_horizon="EXIT",
                stop_mark_px=stop, counter="结构失效", adds=[], no_add_reason="固定数量对照",
                targets=[dict(execution="GTC", limit_px=target, share_bps=10000)])
    if item.get("baseline") in ("B", "C", "D"):
        plan["supporting_methods"] = [dict(method="RANGE", ref="1h.high",
                                           effect="核对区间边缘，保持原案")]
    return plan


class Script:
    """Precommitted model answers. No access to future packets or other ledgers."""

    def __init__(self, *, wait=False, reverse=False):
        self.wait = wait
        self.reverse = reverse
        self.sent = self.managed = False

    def __call__(self, item):
        if item["held"]:
            self.managed = True
        elif not self.wait and "OPEN" in item["actions"]:
            if not self.sent:
                self.sent = True
                return _entry(item, True)
            if self.reverse and self.managed:
                self.reverse = False
                return _entry(item, False)
        return _wait(item)


def _wave_path(*, continuation=False):
    # 11 closed UTC 4h bars. The 1h and 4h extrema are strictly confirmed
    # before the first cut. Keep the same latest 4h trading anchors as _start.
    lows = {36: "44000", 14: "47000", 6: "48000", 5: "48200"}
    highs = {24: "54000", 20: "53000", 10: "52500", 9: "52200", 8: "51800",
             7: "51600", 6: "49300", 5: "51400"}
    bars = [[T - i * HOUR, "49200", highs.get(i, "50300"), lows.get(i, "48600"), "49210", "1"]
            for i in range(44, 4, -1)]
    start = next(_start())
    offset = 4 * MINUTE if continuation else 0
    yield _event(offset, "seed", interval="1h", rows=bars + start["payload"]["rows"])
    if continuation:
        # A new complete 5m close will be visible after the primary fill.
        minutes = [[T + i * MINUTE, "49410", "50300", "48300", "49450", "1"] for i in range(-5, 4)]
        yield _event(offset, "seed", interval="1m", rows=minutes)
    for ms, mark in ((0, 49499), (1900, 49419), (1980, 49418), (2800, 49510)):
        yield from _quote(offset + ms, mark)
    # Both plans can see the same entry and the same post-fill quote. Only a
    # tightened stop would be crossed before the subsequent target sweep.
    for ms, mark in ((4300, 49200), (4500, 49201), (5100, 50000), (5200, 50001), (5400, 50002)):
        yield from _quote(offset + ms, mark)
    if continuation:
        for ms in range(7500, 66000, 2500):
            yield from _quote(offset + ms, 50020)
        offset += MINUTE
    yield from _quote(offset + 6500, 50299)
    yield _event(offset + 6600, "trade", tid="sweep", px="50301", side="BUY", qty="0.2")
    yield from _quote(offset + 6700, 50301)


class WaveScript(Script):
    """Precommitted responses. Test one optional intervention per window."""

    def __init__(self, case="protect"):
        super().__init__()
        self.case = case

    def __call__(self, item):
        if item["held"] and item.get("management", {}).get("reason") == "ENTRY":
            if self.case == "protect" and "PROTECT" in item["actions"]:
                reply = dict(action="PROTECT", why="样例收紧保护，验证新边界优先", plan_state="valid",
                             stop_mark_px="49250")
                if refs := item["management"].get("wave_refs"):
                    reply["wave"] = dict(ref=refs[0], impact="PROTECT",
                                         why="样例回撤已收回，收紧已有保护，跌破前低则佐证失效")
                return reply
            if self.case == "reduce" and "REDUCE" in item["actions"]:
                return dict(action="REDUCE", why="样例锁定部分浮盈", plan_state="valid",
                            execution="IOC", limit_px="49500", qty="0.01")
        reply = super().__call__(item)
        if self.case == "continue" and item.get("management", {}).get("reason") == "HORIZON":
            reply.update(continuation=dict(evidence="5m.close", invalidation="5m.low", minutes=10),
                         why="样例首成后五分钟收盘站回入场上方，维持计划")
        if reply["action"] != "OPEN" or "proposal_id" not in item:
            return reply
        if self.case == "continue":
            reply.update(horizon_min=1, repeat_if="形成新的独立回撤", structure_tf="5m",
                         anchor="5m.low", invalidation=dict(ref="5m.low", confirm="MARK"))
            if item.get("baseline") == "D":
                reply["on_horizon"] = "REVIEW"
        if self.case == "trend" and item.get("baseline") == "D":
            reply.pop("no_add_reason")
            reply["adds"] = [dict(kind="TREND", execution="IOC", qty="0.006", at_px="50000",
                                  limit_px="50100", stop_mark_px="49800", ttl_ms=60000, targets="SHARED")]
        if self.case == "adverse" and item.get("baseline") == "D":
            # ADVERSE is also permitted on C. Vary just the optional authorization.
            reply.pop("no_add_reason")
            reply["adds"] = [dict(kind="ADVERSE", execution="GTC", qty="0.006", limit_px="49250",
                                  rest_ttl_ms=600000, targets="SHARED")]
        wave = item.get("wave", {})
        if wave.get("status") == "AVAILABLE":
            evidence = wave["packet"]["frames"].get("1h")
            if evidence:
                if self.case == "conflict":
                    reply = dict(action="WAIT", intent="PASS", method=reply["method"],
                                 direction=reply["direction"], blocker="EVIDENCE",
                                 why="两种结构的失效边界冲突", change="突破前高后重估")
                impact = "WAIT" if self.case == "conflict" else "ENTRY"
                why = ("样例分歧抑制本次开仓，突破前高后重估" if self.case == "conflict" else
                       "样例回撤支持原入场，跌破回撤低点将推翻该佐证")
                reply["wave"] = dict(ref=evidence["ref"], impact=impact, why=why)
        return reply


def examples(*, waves=False):
    # All sessions are independent. The first window includes *two* consecutive
    # rounds in one ledger. Do not pool these overlapping synthetic timelines.
    tape = [*_path(), *_quote(4300, 50299),
            _event(4400, "trade", tid="sweep", px="50301", side="BUY", qty="0.2"),
            *_quote(4500, 50301), *_quote(6500, 50300), *_quote(8000, 51201),
            *_quote(8200, 51202)]
    yield "two_rounds", Window(tape, T + 11000), lambda: Script(reverse=True)
    yield "beyond_limit", Window([*_start(), *_quote(1900, 49419), *_quote(1980, 49600),
                                  *_quote(4000, 49600)], T + 7000), Script
    idle = [*_start(), *(row for t in range(3000, 66001, 3000) for row in _quote(t, 49499))]
    yield "unreached", Window(idle, T + 67000), Script
    yield "open_at_cut", Window(list(_path()), T + 4700), Script
    # Keep the market fresh across the legacy 30-minute minimum for this WAIT.
    idle.extend(row for t in range(69000, 1803001, 3000) for row in _quote(t, 49499))
    yield "flat_wait", Window(idle, T + 1805000), lambda: Script(wait=True)
    if waves:
        for case in ("protect", "conflict", "trend", "adverse", "reduce", "continue"):
            tape = list(_wave_path(continuation=case == "continue"))
            yield "wave_" + case, Window(tape, tape[-1]["recv_ms"] + 1800), lambda name=case: WaveScript(name)
