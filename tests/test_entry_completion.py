"""Paper first-entry completion. All times are receive times in milliseconds."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.engine import step_group
from fly.model import Event
from fly.store import Store
from fly.strategies import payload


FIRST = 2_000
DUE = FIRST + 30_000
ACK = DUE + 30
ARRIVE = ACK + 100


class Paper:
    """Use default risk, latency and freshness settings. Keep both streams alive."""

    def __init__(self, *, short=False, policy=True, qty="0.02", risk="80", ttl=60000, legs=None):
        self.s = None
        self.groups = []
        self.short = short
        self.tick(100, ("Init", payload("aggressive")))
        self.quote(200)
        order = dict(
            direction="SHORT" if short else "LONG",
            plan=dict(
                allow_adverse_add=True,
                max_added_qty="0.05",
                stop_mark_px="101000" if short else "99000",
                risk_usd=risk,
            ),
        )
        if legs:
            order.update(plan_id="plan", batch_id="ladder", legs=legs)
        else:
            order.update(execution="ALO", limit_px="100000", qty=qty, rest_ttl_ms=ttl)
        if policy:
            order["complete_entry"] = True
        self.command(1000, "OPEN", **order)
        self.tick(1100)

    def tick(self, when, *items):
        if self.s and self.s.book_ms >= 0:
            while when - min(self.s.book_ms, self.s.mark_ms) > 2000:
                self.quote(min(self.s.book_ms, self.s.mark_ms) + 2000)
        seq = self.s.seq if self.s else 0
        group = [
            Event.parse(dict(event_id=f"e{i}", seq=i, recv_ms=when, kind=k, payload=p))
            for i, (k, p) in enumerate(items or [("Clock", {})], seq + 1)
        ]
        self.groups.append(group)
        self.s, rows = step_group(self.s, group)
        return rows

    def command(self, when, action, **fields):
        cmd = dict(
            action=action,
            command_id=action.lower(),
            decision_id="decision-" + action.lower(),
            snapshot_id="snapshot-" + action.lower(),
            account_version=self.s.version,
            config_version=self.s.config_version,
            valid_until_ms=when + 5000,
            **fields,
        )
        return self.tick(when, ("Command", cmd))

    def quote(self, when, *, bid=99999, ask=100001, size="1", mark=100000):
        book = dict(book_id=f"b{when}", bids=[[str(bid), size]], asks=[[str(ask), size]])
        self.tick(when, ("Mark", dict(mark=str(mark))), ("Book", book))

    def fill(self, when, qty, px="100000", *, aggressor=None):
        trade = dict(
            coin="BTC",
            tid=f"t{when}",
            block_time=when,
            px=px,
            qty=qty,
            aggressor=aggressor or ("BUY" if self.short else "SELL"),
        )
        self.tick(when, ("Trade", trade))

    @property
    def order(self):
        return self.s.orders["open"]

    @property
    def chasers(self):
        return [o for o in self.s.orders.values() if o.execution == "IOC" and not o.reduce_only]


class EntryCompletionTests(TestCase):
    def test_first_fill_starts_timer_and_later_fills_do_not_restart_it(self):
        paper = Paper()
        paper.fill(FIRST, "0.004")
        self.assertEqual(paper.s.plan.stop, 99000)
        paper.fill(DUE - 1, "0.003")
        self.assertEqual(paper.order.status, "PARTIAL")
        paper.tick(DUE)
        self.assertEqual(paper.order.status, "CANCEL_PENDING")
        paper.fill(ACK - 1, "0.001")
        self.assertFalse(paper.chasers)
        paper.tick(ACK)
        (child,) = paper.chasers
        self.assertEqual(child.status, "PENDING")
        self.assertEqual(child.intent_id, paper.order.intent_id)
        self.assertEqual(child.parent, paper.order.order_id)
        self.assertEqual(child.qty, D("0.012"))
        self.assertEqual(paper.order.canceled, child.qty)
        paper.tick(ARRIVE)
        state = paper.s
        self.assertEqual([f["role"] for f in state.fills], ["maker"] * 3 + ["taker"])
        self.assertEqual(state.account.qty, D("0.02"))
        self.assertEqual(state.plan.opening_notional, D("2000.012"))
        self.assertEqual(state.plan.added, 0)
        self.assertFalse(state.plan.adverse_intents)
        self.assertEqual((state.plan.stop, state.plan.protection_version), (99000, 1))
        self.assertFalse(state.gaps)

    def test_ninety_percent_threshold_is_cumulative_and_cancels_immediately(self):
        for final in ("0.00001", "0.001"):
            with self.subTest(final=final):
                paper = Paper()
                paper.fill(FIRST, "0.01799")
                self.assertEqual(paper.order.status, "PARTIAL")
                paper.fill(FIRST + 5, final)
                self.assertEqual(paper.order.status, "CANCEL_PENDING")
                paper.tick(FIRST + 35)
                self.assertEqual(paper.order.status, "CANCELED")
                paper.tick(ARRIVE)
                self.assertFalse(paper.chasers)
                self.assertEqual(paper.s.account.qty, D("0.01799") + D(final))

    def test_print_at_deadline_or_cancel_confirmation_counts_before_timer(self):
        for when in (DUE, ACK - 1, ACK):
            for total in ("0.01799", "0.018", "0.02"):
                with self.subTest(when=when, total=total):
                    paper = Paper()
                    paper.fill(FIRST, "0.01")
                    paper.fill(when, str(D(total) - D("0.01")))
                    paper.tick(ARRIVE)
                    self.assertEqual(paper.order.filled, D(total))
                    if total == "0.01799":
                        (child,) = paper.chasers
                        self.assertEqual(child.filled, D("0.00201"))
                        self.assertEqual(paper.s.account.qty, D("0.02"))
                    else:
                        self.assertFalse(paper.chasers)
                        self.assertEqual(paper.s.account.qty, D(total))

    def test_new_policy_does_not_chase_empty_fully_filled_or_legacy_entries(self):
        for fill, policy, status in (
            (None, True, "RESTING"),
            ("0.02", True, "FILLED"),
            ("0.005", False, "PARTIAL"),
        ):
            with self.subTest(fill=fill, policy=policy):
                paper = Paper(policy=policy)
                if fill:
                    paper.fill(FIRST, fill)
                paper.tick(ARRIVE)
                self.assertEqual(paper.order.status, status)
                paper.tick(62000)
                self.assertFalse(paper.s.live())
                self.assertFalse(paper.chasers)
                self.assertEqual(paper.s.account.qty, D(fill or "0"))

    def test_only_the_first_executed_opening_intent_can_chase(self):
        leg = dict(execution="ALO", rest_ttl_ms=60000, qty="0.01")
        fast = dict(leg, intent_id="fast", limit_px="100000")
        slow = dict(leg, intent_id="slow", limit_px="99999")
        paper = Paper(legs=[slow, fast])
        paper.fill(FIRST, "0.003")
        paper.tick(ARRIVE)
        (child,) = paper.chasers
        self.assertEqual((child.intent_id, child.filled), ("fast", D("0.007")))
        self.assertEqual(paper.s.orders["open/slow"].status, "RESTING")
        # Both orders get prints, but only the first one established the position.
        paper = Paper(legs=[fast, dict(slow, limit_px="100000")])
        paper.fill(FIRST, "0.013")
        paper.tick(ARRIVE)
        self.assertEqual(paper.s.plan.primary_intent, "fast")
        self.assertEqual(paper.s.orders["open/slow"].status, "PARTIAL")
        self.assertFalse(paper.chasers)

    def test_earlier_original_expiry_is_not_extended(self):
        paper = Paper(ttl=5000)
        paper.fill(FIRST, "0.005")
        paper.tick(6100)
        self.assertEqual(paper.order.status, "CANCEL_PENDING")
        paper.tick(ARRIVE)
        self.assertEqual(paper.s.account.qty, D("0.005"))
        self.assertFalse(paper.chasers)
        self.assertFalse(paper.s.live())

    def test_limit_is_measured_from_original_price_in_both_directions(self):
        for short in (True, False):
            for distance in (65, 300, 301):
                with self.subTest(short=short, distance=distance):
                    paper = Paper(short=short)
                    paper.fill(FIRST, "0.005")
                    paper.quote(DUE - 1, bid=100000 - distance, ask=100000 + distance)
                    rows = paper.tick(ARRIVE)
                    direction = -1 if short else 1
                    if distance > 300:
                        self.assertFalse(paper.chasers)
                        self.assertIn("ENTRY_PRICE_MOVED", [r.get("reason") for r in rows])
                    else:
                        (child,) = paper.chasers
                        self.assertEqual(child.limit_px, 100000 + direction * distance)
                    expected = D("0.02") if distance <= 300 else D("0.005")
                    self.assertEqual(paper.s.account.qty, direction * expected)
                    self.assertEqual(paper.s.plan.stop, 100000 - direction * 1000)

    def test_price_uses_depth_at_cancel_ack_and_does_not_follow_later_quotes(self):
        paper = Paper()
        paper.fill(FIRST, "0.005")
        paper.tick(DUE)
        levels = [["100050", "0.003"], ["100100", "0.012"], ["100150", "1"]]
        paper.tick(ACK, ("Book", dict(book_id="depth", bids=[["99999", "1"]], asks=levels)))
        (child,) = paper.chasers
        self.assertEqual(child.limit_px, 100100)
        paper.quote(ARRIVE, ask=100101)
        self.assertEqual(paper.s.account.qty, D("0.005"))
        self.assertFalse(paper.s.live())

    def test_partial_ioc_cannot_repeat_when_book_refills(self):
        paper = Paper()
        paper.fill(FIRST, "0.005")
        paper.quote(ACK, size="0.004")
        paper.tick(ARRIVE)
        paper.quote(ARRIVE + 1)
        paper.tick(64000)
        (child,) = paper.chasers
        self.assertEqual((child.filled, child.canceled), (D("0.004"), D("0.011")))
        self.assertEqual(paper.s.account.qty, D("0.009"))
        self.assertFalse(paper.s.live())

    def test_risk_recheck_blocks_unsafe_chase_without_disarming_existing_stop(self):
        for options, reason in (
            (dict(qty="0.05"), "FIRST_LIMIT"),
            (dict(risk="24"), "RISK_BUDGET"),
        ):
            with self.subTest(options=options):
                paper = Paper(**options)
                paper.fill(FIRST, "0.005")
                self.assertEqual(paper.s.account.qty, D("0.005"))
                paper.quote(DUE - 1, ask=100300)
                rows = paper.tick(ARRIVE)
                self.assertEqual([r["reason"] for r in rows if r["kind"] == "REJECTED"], [reason])
                self.assertEqual(paper.s.account.qty, D("0.005"))
                self.assertEqual(paper.s.plan.stop, 99000)
                self.assertFalse(paper.s.live())

    def test_under_minimum_notional_remainder_is_never_rounded_up(self):
        paper = Paper(qty="0.00050")
        paper.fill(FIRST, "0.00044")
        paper.tick(DUE)
        rows = paper.tick(ARRIVE)
        self.assertIn("MIN_NOTIONAL", [row.get("reason") for row in rows])
        self.assertFalse(paper.chasers)
        self.assertEqual(paper.s.account.qty, D("0.00044"))

    def test_tightened_stop_exits_actual_completed_quantity(self):
        paper = Paper()
        paper.fill(FIRST, "0.005")
        paper.command(FIRST + 1, "PROTECT", stop_mark_px="99500")
        paper.tick(ARRIVE)
        self.assertEqual((paper.s.plan.stop, paper.s.account.qty), (99500, D("0.02")))
        paper.quote(ARRIVE + 1, mark=99500, bid=99499, ask=99501)
        paper.tick(ARRIVE + 101)
        self.assertEqual(paper.s.account.qty, 0)
        self.assertEqual(paper.s.fills[-1]["qty"], D("0.02"))
        self.assertEqual([r["reason"] for r in paper.s.rounds], ["STOP"])

    def test_pause_stop_and_immediate_close_revoke_completion(self):
        for action in ("PAUSE", "FLATTEN_STOP", "STOP", "CLOSE"):
            for when in (DUE, ACK, ARRIVE):
                with self.subTest(action=action, when=when):
                    paper = Paper()
                    paper.fill(FIRST, "0.005")
                    paper.tick(when - 1)
                    if action == "STOP":
                        paper.quote(when, mark=99000, bid=98999, ask=99001)
                    elif action == "CLOSE":
                        paper.command(when, "CLOSE", execution="IOC", limit_px="99999", qty="0.005")
                    else:
                        paper.tick(when, ("Control", {"action": action}))
                    paper.tick(ARRIVE + 500)
                    self.assertFalse(any(o.filled for o in paper.chasers))
                    self.assertFalse(paper.s.live())
                    if action == "PAUSE":
                        self.assertEqual(paper.s.account.qty, D("0.005"))
                        self.assertEqual(paper.s.plan.stop, 99000)
                    else:
                        self.assertEqual(paper.s.account.qty, 0)
                        self.assertIsNone(paper.s.plan)

    def test_intervening_target_fill_or_market_trim_never_gets_bought_back(self):
        for execution in ("ALO", "IOC"):
            with self.subTest(execution=execution):
                paper = Paper()
                paper.fill(FIRST, "0.005")
                if execution == "ALO":
                    paper.quote(FIRST + 1, ask=100201)
                    paper.command(
                        FIRST + 2,
                        "REDUCE",
                        execution="ALO",
                        qty="0.002",
                        limit_px="100200",
                        rest_ttl_ms=60000,
                    )
                    paper.fill(FIRST + 200, "0.002", "100200", aggressor="BUY")
                    paper.tick(FIRST + 231)
                    self.assertEqual(paper.order.status, "CANCELED")
                    paper.fill(FIRST + 260, "0.005")
                else:
                    paper.tick(ACK)
                    paper.command(
                        ACK + 1, "REDUCE", execution="IOC", qty="0.002", limit_px="99999"
                    )
                paper.tick(ARRIVE + 100)
                self.assertFalse(any(o.filled for o in paper.chasers))
                self.assertEqual(paper.s.account.qty, D("0.003"))
                self.assertEqual(paper.s.plan.stop, 99000)

    def test_market_gap_revokes_completion_even_if_connection_returns_in_time(self):
        for when in (ACK - 1, ARRIVE - 1):
            with self.subTest(when=when):
                paper = Paper()
                paper.fill(FIRST, "0.005")
                paper.tick(when, ("Gap", dict(stream="Book", active=True)))
                paper.quote(when + 1)
                paper.tick(ARRIVE + 100)
                self.assertFalse(any(o.filled for o in paper.chasers))
                self.assertEqual(paper.s.account.qty, D("0.005"))
                self.assertFalse(paper.s.live())

    def test_restart_at_each_stage_preserves_one_chase_and_identical_accounting(self):
        paper = Paper()
        paper.fill(FIRST, "0.004")
        paper.tick(DUE)
        paper.fill(ACK - 1, "0.003")
        paper.tick(ACK)
        paper.tick(ARRIVE)
        path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        groups = iter(paper.groups)
        for end in (FIRST, DUE, ACK - 1, ACK, ARRIVE):
            with Store(path) as db:
                for group in groups:
                    db.apply_group(group)
                    if group[0].recv_ms == end:
                        break
                self.assertEqual(db.state.now, end)
        with Store(path) as recovered:
            self.assertTrue(recovered.verify())
            self.assertEqual(recovered.state.account, paper.s.account)
            self.assertEqual(recovered.state.fills, paper.s.fills)
            self.assertEqual(recovered.state.account.qty, D("0.02"))
