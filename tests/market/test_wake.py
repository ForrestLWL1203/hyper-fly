"""Synthetic receipt-time checks. No network or model required."""

import json
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from fly.market.journal import Archive, replay
from fly.market.model import Policy
from fly.market.paper import simulate
from fly.store import Store
from fly.wake import WakePolicy, WakeScheduler
from tests.market.test_paper import SCRIPT, T, book, line, mark, stream, trade


def clock(at):
    return line(at, "clock", {}, venue="system", exchange_ms=None)


def wait(at=10, cid="wait", **options):
    return dict(
        kind="Command",
        offset_ms=at,
        delay_ms=10,
        ttl_ms=5000,
        payload=dict(command_id=cid, action="WAIT"),
        **options,
    )


def cancel(at, *, review=True):
    return dict(
        wait(at, "cancel"),
        payload=dict(command_id="cancel", action="CANCEL", order_id="open"),
        review_after_cancel=review,
    )


class PaperWakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.init, self.order = map(json.loads, SCRIPT.read_text().splitlines())
        self.order["payload"].update(execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.market = Policy()
        self.db = self.root / "paper.sqlite"

    def paper(self, *items, commands, wake=None):
        path = self.root / "script.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in (self.init, *commands)))
        out = simulate(stream(*items), path, self.db, policy=self.market, wake_policy=wake)
        with Store(self.db, readonly=True) as db:
            self.assertTrue(db.verify())
        return out

    def test_example_replays_real_order_limit_and_current_not_future_depth(self):
        data = self.root / "input.sqlite"
        replay(data, SCRIPT.with_name("near_miss.jsonl"))
        with Archive(data) as archive:
            out = simulate(
                archive.paper_rows(),
                SCRIPT.with_name("paper_alo.jsonl"),
                self.db,
                policy=archive.policy,
            )
        (request,) = out["wakeups"]
        self.assertTrue(request["urgent"])
        self.assertEqual((request["at_ms"], request["through_cursor"]), (T + 910, 5))
        (event,) = request["observations"]
        self.assertEqual(event["reason"], "ALO_NEAR_MISS")
        self.assertEqual(
            (event["limit_px"], event["closest_px"], event["current_px"]), ("44444", "44448", "44492")
        )
        quote = event["ioc_preview"]
        self.assertEqual(D(quote["avg_px"]), D("44492.4"))
        self.assertEqual(D(quote["extra_fee_usd"]), D("0.1335498"))
        self.assertEqual(out["status"]["order_details"]["open"]["status"], "RESTING")
        self.assertEqual(out["status"]["fills"]["count"], 0)
        self.assertIsNone(out["next_check_ms"])

    def test_partial_then_timer_and_completed_during_sleep(self):
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(400, "a", "0.004"),
            book(500),
            trade(600, "b", "0.003"),
            book(750),
            trade(1200, "c", "0.005"),
            commands=[self.order],
            wake=WakePolicy(stall_ms=500),
        )
        first, last = out["wakeups"]
        self.assertEqual(first["at_ms"], T + 1100)
        self.assertEqual(first["reasons"], ["ALO_STALLED"])
        self.assertEqual(D(first["observations"][0]["ioc_preview"]["fillable_btc"]), D(".005"))
        self.assertEqual(last["at_ms"], T + 1200)
        self.assertEqual(last["reasons"], ["ALO_FILLED"])
        self.assertEqual(len(out["status"]["order_details"]), 1)
        self.assertNotIn("ioc_preview", last["observations"][0])

    def test_explicit_cancel_can_ask_to_review_confirmed_remainder(self):
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(400, "a", "0.004"),
            book(450),
            trade(520, "b", "0.003"),
            clock(700),
            commands=[self.order, cancel(500)],
        )
        (request,) = out["wakeups"]
        self.assertEqual(request["at_ms"], T + 540)
        (event,) = request["observations"]
        self.assertEqual(event["reason"], "ALO_CANCELED")
        self.assertEqual(D(event["canceled"]), D(".005"))
        self.assertEqual(D(event["filled"]), D(".005"))
        self.assertEqual(len(out["status"]["order_details"]), 1)

    def test_fill_while_cancel_in_flight_supersedes_cancel_notification(self):
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(520, "a", "0.012"),
            clock(700),
            commands=[self.order, cancel(500)],
        )
        self.assertEqual([w["reasons"] for w in out["wakeups"]], [["ALO_FILLED"]])

    def test_late_cancel_decision_after_miss_cannot_override_a_new_fill(self):
        late = cancel(620)
        late["delay_ms"] = 100
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            book(400),
            book(500, "48058", "48060"),
            book(600, "48060", "48062"),
            trade(650, "fill", "0.012"),
            clock(800),
            commands=[self.order, late],
        )
        self.assertEqual([w["reasons"] for w in out["wakeups"]], [["ALO_NEAR_MISS"], ["ALO_FILLED"]])
        self.assertEqual(out["decisions"][-1]["reason"], "STALE_DECISION")
        self.assertEqual(out["status"]["order_details"]["open"]["status"], "FILLED")
        self.assertIsNone(out["next_check_ms"])

    def test_replacement_waits_for_cancel_and_cannot_exceed_final_remainder(self):
        def replace(at, cid, qty):
            return dict(
                wait(at, cid),
                payload=dict(
                    command_id=cid,
                    action="ADD",
                    execution="IOC",
                    qty=qty,
                    limit_px="48005",
                    replaces_order_id="open",
                ),
            )

        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            trade(400, "a", "0.004"),
            book(450),
            trade(530, "b", "0.003"),
            book(545),
            clock(900),
            commands=[
                self.order,
                cancel(500),
                replace(511, "early", "0.008"),
                replace(550, "oversized", "0.008"),
                replace(600, "chase", "0.005"),
                replace(750, "duplicate", "0.001"),
            ],
        )
        self.assertEqual(
            [d["reason"] for d in out["decisions"][2:]],
            ["INVALID_REPLACEMENT", "REPLACEMENT_TOO_LARGE", "OK", "ALREADY_REPLACED"],
        )
        self.assertEqual(D(out["status"]["account"]["qty"]), D(".010"))
        self.assertEqual(out["status"]["order_details"]["chase"]["parent"], "open")

    def test_without_explicit_request_no_second_wake_on_cancel(self):
        self.init["payload"]["cancel_latency_ms"] = 0
        out = self.paper(mark(0), book(0), clock(700), commands=[self.order, cancel(500, review=False)])
        self.assertEqual(out["wakeups"], [])
        self.assertEqual(out["next_check_ms"], T + 300510)

    def test_no_fabricated_timer_beyond_window(self):
        out = self.paper(clock(0), clock(300019), commands=[wait()])
        self.assertEqual(out["wakeups"], [])
        self.assertEqual(out["next_check_ms"], T + 300020)
        self.assertEqual(out["end_ms"], T + 300019)

    def test_replace_reservation_ignore_expired_response(self):
        expired = dict(wait(3000, "late", next_min=3), ttl_ms=10)
        out = self.paper(
            clock(0), clock(1000000), commands=[wait(next_min=3), wait(1000, "later"), expired]
        )
        self.assertEqual(out["decisions"][-1]["reason"], "EXPIRED")
        self.assertEqual([w["at_ms"] for w in out["wakeups"]], [T + 301010])

    def test_thirteenth_three_minute_reservation_in_hour(self):
        commands = [wait(10 + i * 181000, f"w{i}", next_min=3) for i in range(13)]
        out = self.paper(clock(0), clock(3600000), commands=commands)
        self.assertEqual(
            [w["at_ms"] - T for w in out["wakeups"]], [180020 + i * 181000 for i in range(13)]
        )
        self.assertIsNone(out["next_check_ms"])

    def test_transient_condition_remembered_until_minimum_not_repeated(self):
        command = wait(
            next_min=15, watch=[dict(id="pullback", metric="mid", operator="<=", value="47995")]
        )
        out = self.paper(
            book(0), book(40, "47990", "47992"), book(50), clock(950000), commands=[command]
        )
        (request,) = out["wakeups"]
        self.assertFalse(request["urgent"])
        self.assertEqual(request["at_ms"], T + 180020)
        self.assertEqual(request["observations"][0]["recv_ms"], T + 40)
        self.assertEqual(request["through_cursor"], 3)

    def test_response_replaces_old_condition_even_on_crossing_tick(self):
        condition = dict(id="dip", metric="mid", operator="<=", value="47995")
        out = self.paper(
            book(0),
            book(40, "47990", "47992"),
            book(41),
            clock(950000),
            commands=[wait(watch=[condition]), wait(30, "new", next_min=15)],
        )
        (request,) = out["wakeups"]
        self.assertEqual((request["at_ms"], request["reasons"]), (T + 900040, ["SCHEDULED"]))

    def test_new_condition_can_match_at_response_but_not_on_a_stale_book(self):
        condition = dict(id="dip", metric="mid", operator="<=", value="47995")
        for at, expected in ((10, 180020), (6000, 906010)):
            self.db = self.root / f"response-{at}.sqlite"
            out = self.paper(
                book(0),
                book(20, "47990", "47992"),
                book(at + 11),
                clock(950000),
                commands=[wait(at, watch=[condition], next_min=15)],
            )
            self.assertEqual([w["at_ms"] for w in out["wakeups"]], [T + expected])

    def test_unvalidated_raw_ledger_cannot_enable_market_watches(self):
        self.market = None
        with self.assertRaisesRegex(ValueError, "WATCH_REQUIRES_MARKET_POLICY"):
            self.paper(
                book(0),
                book(400, "48500", "48502"),
                clock(1000),
                commands=[
                    wait(5000, watch=[dict(id="dip", metric="mid", operator="<=", value="47995")])
                ],
            )
        self.assertFalse(self.db.exists())

    def test_simultaneous_market_jump_watch_and_alo_fill_bypass_minimum_once(self):
        self.order.update(
            next_min=15, watch=[dict(id="move", metric="mid", operator=">=", value="48200")]
        )
        out = self.paper(
            mark(0),
            book(0, buy_qty="0.002"),
            line(*book(50), venue="binance"),
            trade(400, "a", "0.012"),
            book(400, "48500", "48502"),
            line(*book(410, "48500", "48502"), venue="binance"),
            clock(950000),
            commands=[self.order],
        )
        (request,) = out["wakeups"]
        self.assertEqual(request["at_ms"], T + 400)
        self.assertTrue(request["urgent"])
        self.assertEqual(set(request["reasons"]), {"ALO_FILLED", "watch", "mid_10s_bps", "mid_1m_bps"})
        self.assertIsNone(out["next_check_ms"])

    def test_bad_timing_or_watch_fails_before_creating_ledger(self):
        for value in (None, True, 0, 2, "3", 5.0, 16):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.paper(clock(0), commands=[wait(next_min=value)])
        for options in (dict(watch="text"), dict(review_after_cancel=True), dict(watch=[{}])):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.paper(clock(0), commands=[wait(**options)])
        self.assertFalse(self.db.exists())

    def test_policy_is_strict_and_separate_from_trade_authority(self):
        for cfg in (
            {"default_minutes": 20},
            {"away_bps": "3"},
            {"min_minutes": True},
            {"stall_ms": 0},
            {"auto_chase": True},
            {"near_bps": 1},
        ):
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                WakePolicy.parse(cfg)
        scheduler = WakeScheduler(WakePolicy.parse({"default_minutes": 7}))
        scheduler.arm(T)
        with self.assertRaises(ValueError):
            scheduler.arm(T + 1000, next_min=None)
        self.assertEqual(scheduler.next_due_ms, T + 420000)
