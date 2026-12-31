"""Edge-triggered observations. These produce no trading commands or model calls."""

from collections import deque
from copy import deepcopy

from statistics import median

from fly.model import check, identifier, integer, keys
from fly.precision import decimal, positive
from .model import VENUES, change, rounded

# New BTC strategy watches are price levels or execution/risk checks. Keep
# faster metrics readable in historical checkpoints and standalone replays.
STRATEGY_WATCH_METRICS = frozenset({
    "price",
    "mark",
    "mid",
    "spread_bps",
    "venue_spread_bps",
    "oi_change_5m_pct",
})
WATCH_METRICS = STRATEGY_WATCH_METRICS | {
    "volume_1m",
    "buy_quote_1m",
    "sell_quote_1m",
    "cvd_1m",
    "change_10s_pct",
    "change_1m_pct",
}


MARKET_SHOCKS = frozenset({"mid_10s_bps", "mid_1m_bps", "binance_shock"})


def priority(observations, *, state=None):
    """Managed strategies subscribe only to AI-selected conditions.
    Preserve the raw classification for archives and legacy scenarios.
    """
    managed = state is not None and bool(state.config.strategy)
    level = "context"
    for hit in observations:
        if hit["reason"] == "watch":
            if not managed or hit.get("metric") in STRATEGY_WATCH_METRICS:
                level = "condition"
        elif not managed and hit["reason"] in MARKET_SHOCKS:
            return "urgent"
    return level


PRICE_METRICS = frozenset(("price", "mid", "mark"))
# The price path can be observed locally. These describe the separate
# question for the model, never a signal or an authorization to trade.
WATCH_CHECKS = {"flow": "主动成交", "depth": "盘口深度", "oi": "持仓量"}

WATCH_SKIP_REASONS = (
    ("incomplete", "缺少方向或核对内容"),
    ("format", "提醒格式无效"),
    ("missing", "缺少价格条件字段"),
    ("extra", "提醒含多余字段"),
    ("source", "价格来源无效"),
    ("operator", "比较符无效"),
    ("path", "价格顺序无效"),
    ("price", "提醒价格无效"),
    ("split", "疑似拆分同一价格路径"),
    ("reviewed", "同向提醒已复核"),
)


def idle_price(c):
    return c.get("venue", "hl") == "hl" and c["metric"] in PRICE_METRICS


def validate_watch(p, now, *, idle=False, allow_check=False):
    keys(p, "conditions", "until_ms")
    conditions = p["conditions"]
    check(type(conditions) is list and len(conditions) <= 64, "INVALID_CONDITIONS")
    if "until_ms" in p:
        check(integer(p["until_ms"]) > now, "WATCH_EXPIRED")
    optional = "venue then direction" if idle else "venue"
    if idle and allow_check:
        optional += " check"
    seen = set()
    for c in conditions:
        keys(c, "id metric operator value", optional)
        identifier(c["id"])
        check(c["id"] not in seen, "DUPLICATE_WATCH")
        seen.add(c["id"])
        check(
            c.get("venue", "hl") in VENUES
            and c["metric"] in WATCH_METRICS
            and c["operator"] in ("<=", ">="),
            "UNSUPPORTED_WATCH",
        )
        first = decimal(c["value"])
        if "direction" in c or "then" in c:
            check(idle_price(c) and first > 0, "UNSUPPORTED_WATCH")
        if "direction" in c:
            check(c["direction"] in ("LONG", "SHORT"), "INVALID_WATCH_DIRECTION")
        if "check" in c:
            check("direction" in c and isinstance(c["check"], str)
                  and c["check"] in WATCH_CHECKS, "INVALID_WATCH_CHECK")
        if "then" in c:
            path = c["then"]
            check(type(path) is list and 1 <= len(path) <= 2, "INVALID_WATCH_PATH")
            # Each subsequent price is a reversal, not another independent alert.
            down = c["operator"] == ">="
            for value in path:
                level = positive(value)
                check(level < first if down else level > first, "INVALID_WATCH_PATH")
                first, down = level, not down


class Edge:
    def __init__(self):
        self.active = {}

    def hit(self, key, side, observed, threshold, **evidence):
        prior = self.active.get(key)
        if not side:
            self.active.pop(key, None)
        else:
            self.active[key] = side
            if prior != side:
                return {
                    "reason": key,
                    "observed": rounded(observed),
                    "threshold": rounded(threshold),
                    **evidence,
                }


def sign(x):
    return 1 if x > 0 else -1


class Impulse:
    """Compare the change with a floor and prior, non-overlapping absolute returns."""

    def __init__(self, span, floor):
        self.span = span
        self.floor = decimal(floor)
        self.samples = deque()
        self.returns = deque(maxlen=120)
        self.base = None
        self.threshold = self.floor
        self.pct = None

    def add(self, t, mid):
        if not self.samples or t // 1000 != self.samples[-1][0] // 1000:
            self.samples.append((t, mid))
        while len(self.samples) > 1 and self.samples[1][0] <= t - self.span:
            self.samples.popleft()
        if self.base is None:
            self.base = (t, mid)
        self.pct = change(mid, self.samples[0][1])
        if t - self.base[0] >= self.span:
            self.returns.append(abs(change(mid, self.base[1]) * 100))
            self.base = (t, mid)
            if len(self.returns) >= 20:
                self.threshold = max(self.floor, median(self.returns) * 5)
        return self.pct * 100


class Detector:
    def __init__(self, policy):
        self.rules = policy
        self.edge = Edge()
        self.reset_book()
        self.minute = None
        self.trends = {}

    def reset_book(self):
        self.fast = Impulse(10000, self.rules.jump_10s_bps)
        self.slow = Impulse(60000, self.rules.jump_1m_bps)
        for key in ("mid_10s_bps", "mid_1m_bps", "top5_loss_10s_pct"):
            self.edge.active.pop(key, None)

    def on_book(self, depth, t):
        hits = []
        for horizon, impulse in (("10s", self.fast), ("1m", self.slow)):
            bps = impulse.add(t, depth.mid)
            hit = self.edge.hit(
                f"mid_{horizon}_bps",
                sign(bps) if abs(bps) >= impulse.threshold else 0,
                bps,
                impulse.threshold,
                span_ms=t - impulse.samples[0][0],
                reference_samples=len(impulse.returns),
            )
            if hit:
                hits.append(hit)
        losses = depth.losses(t)
        if losses:
            worst = max(losses)
            threshold = decimal(self.rules.depth_loss_pct)
            hit = self.edge.hit(
                "top5_loss_10s_pct",
                int(worst >= threshold),
                worst,
                threshold,
                bid_loss=rounded(losses[0]),
                ask_loss=rounded(losses[1]),
            )
            if hit:
                hits.append(hit)
        return hits

    def on_trade(self, flow, candles, t):
        hits = []
        multiple = flow.relative_volume(t)
        recent = flow.total[60]
        if multiple is not None and recent.qty:
            imbalance = 100 * (recent.buy - recent.sell) / recent.qty
            lim = decimal(self.rules.volume_multiple)
            vol = self.edge.hit("volume_1m_multiple", int(multiple >= lim), multiple, lim)
            threshold = decimal(self.rules.flow_imbalance_pct)
            direction = sign(imbalance) if abs(imbalance) >= threshold and multiple >= 1 else 0
            flow_hit = self.edge.hit(
                "flow_1m_imbalance_pct",
                direction,
                imbalance,
                threshold,
                volume_multiple=rounded(multiple),
            )
            hits.extend(h for h in (vol, flow_hit) if h)
        minute = t // 60000
        if self.minute != minute:
            self.minute = minute
            self.trends = candles.trends(t)
            for name, tr in self.trends.items():
                bps = decimal(tr["change_pct"]) * 100
                eff = decimal(tr["efficiency"])
                threshold = decimal(getattr(self.rules, f"trend_{name}_bps"))
                direction = (
                    sign(bps)
                    if abs(bps) >= threshold and eff >= decimal(self.rules.trend_efficiency)
                    else 0
                )
                hit = self.edge.hit(
                    f"path_{name}_bps",
                    direction,
                    bps,
                    threshold,
                    efficiency=rounded(eff),
                    min_efficiency=self.rules.trend_efficiency,
                )
                if hit:
                    hits.append(hit)
        return hits

    def on_oi(self, pct):
        if pct is not None:
            bps = pct * 100
            level = decimal(self.rules.oi_5m_bps)
            return self.edge.hit("oi_5m_bps", sign(bps) if abs(bps) >= level else 0, bps, level)


class Watch:
    def __init__(self):
        self.replace({"conditions": []}, 0)

    def to_dict(self):
        conditions = [dict(c, value=format(decimal(c["value"]), "f")) for c in self.conditions]
        return dict(
            version=1,
            seq=self.seq,
            conditions=conditions,
            until_ms=self.until,
            active=sorted(self.edge.active),
            **({"steps": dict(self.steps)} if self.steps else {}),
        )

    @classmethod
    def from_dict(cls, data, *, allowed_metrics=None):
        keys(data, "version seq conditions until_ms active", "steps")
        check(integer(data["version"]) == 1, "INVALID_WATCH_VERSION")
        payload = dict(conditions=deepcopy(data["conditions"]))
        if data["until_ms"] is not None:
            payload["until_ms"] = data["until_ms"]
        # An already expired watch stays expired. Do not extend its deadline.
        validate_watch(payload, now=0, idle=True, allow_check=True)
        watch = cls()
        watch.replace(payload, integer(data["seq"]))
        ids = {c["id"] for c in watch.conditions}
        check(isinstance(data["active"], list), "INVALID_WATCH_EDGES")
        for name in data["active"]:
            identifier(name)
            check(name in ids and name not in watch.edge.active, "INVALID_WATCH_EDGES")
            watch.edge.active[name] = 1
        steps = data.get("steps", {})
        check(type(steps) is dict, "INVALID_WATCH_STEPS")
        paths = {c["id"]: len(c["then"]) for c in watch.conditions if "then" in c}
        for name, step in steps.items():
            check(name in paths and name not in watch.edge.active
                  and integer(step, minimum=1) <= paths[name], "INVALID_WATCH_STEPS")
            watch.steps[name] = step
        if allowed_metrics is not None:
            watch.conditions = [c for c in watch.conditions if c["metric"] in allowed_metrics]
            keep = {c["id"] for c in watch.conditions}
            watch.edge.active = {k: v for k, v in watch.edge.active.items() if k in keep}
            watch.steps = {k: v for k, v in watch.steps.items() if k in keep}
        return watch

    def replace(self, payload, seq):
        self.conditions = payload["conditions"]
        self.until = payload.get("until_ms")
        self.seq = seq
        self.edge = Edge()
        self.steps = {}

    def enabled(self, t):
        return bool(self.conditions and (self.until is None or t < self.until))

    def before_trade(self, market, t):
        # The first new print can itself reveal the transport outage. Check
        # before it replaces the timeout watermark and starts a new window.
        if self.steps and not market.venues["hl"].flow_connected(t):
            for c in self.conditions:
                if c["metric"] == "price":
                    self.steps.pop(c["id"], None)

    def evaluate(self, market, *, as_of=None):
        now = market.now if as_of is None else integer(as_of, minimum=market.now)
        if not self.enabled(now):
            return []
        hits = []
        for c in self.conditions:
            v = c.get("venue", "hl")
            name = c["metric"]
            if name == "price" and not market.venues[v].flow_connected(now):
                self.steps.pop(c["id"], None)
                continue
            value = (
                market.spread(now) if name == "venue_spread_bps" else market.venues[v].metric(name, now)
            )
            if value is None:
                # A stale last price cannot advance a path. A healthy but
                # quiet tape does not invalidate an observed prior leg.
                if name != "price":
                    self.steps.pop(c["id"], None)
                continue
            key = c["id"]
            step = self.steps.get(key, 0)
            tail = c.get("then", ())
            threshold = tail[step - 1] if step else c["value"]
            level = decimal(threshold)
            above = (c["operator"] == ">=") != bool(step % 2)
            met = value >= level if above else value <= level
            item = self.edge.hit(
                c["id"],
                int(met),
                value,
                level,
                metric=name,
                operator=">=" if above else "<=",
                venue=v,
                watch_seq=self.seq,
            )
            if item:
                if step < len(tail):
                    self.steps[key] = step + 1
                    self.edge.active.pop(key, None)
                    continue
                if tail:
                    self.steps.pop(key, None)
                    item["path"] = [c["value"], *tail]
                if "direction" in c:
                    item["direction"] = c["direction"]
                if "check" in c:
                    item["check"] = c["check"]
                item["watch_id"] = item["reason"]
                item["reason"] = "watch"
                item["threshold"] = threshold
                hits.append(item)
        return hits
