"""Market-ledger integration, using synthetic BTC prices and script offsets."""

import json
import tempfile
import unittest
from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from fly.market.paper import simulate
from fly.model import Event
from fly.store import Store


SCRIPT = Path(__file__).with_name("scenarios") / "paper.jsonl"
T = 1800000000000


def mark(at, px="48000", **extra):
    return at, "context", dict(mark=px, **extra)


def book(at, bid="47999", ask="48001", *, buy_qty="1", sell_qty="1"):
    return at, "book", dict(book_id=f"b-{at}", bids=[[bid, buy_qty]], asks=[[ask, sell_qty]])


def trade(at, tid, qty, px="47999"):
    return at, "trade", dict(tid=tid, px=px, side="SELL", qty=qty)


def gap(at, stream, active=True):
    return at, "gap", dict(stream=stream, active=active, reason="test")


def settlement(at, when):
    return at, "settlement", dict(settlement_ms=T + when, rate="0.0001", oracle_px="48000")


def clock(at):
    return at, "clock", {}


def line(at, kind, p, venue="hl", **extra):
    return dict(venue=venue, recv_ms=T + at, exchange_ms=T + at, kind=kind, payload=p) | extra


def stream(*items):
    for seq, item in enumerate(items, 1):
        row = item if isinstance(item, dict) else line(*item)
        yield dict(row, seq=seq)


def close(at, qty, *, action="REDUCE", cid="exit", delay=10, limit="44000"):
    return dict(
        kind="Command",
        offset_ms=at,
        delay_ms=delay,
        ttl_ms=3000,
        payload=dict(command_id=cid, action=action, execution="IOC", qty=qty, limit_px=limit),
    )


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "paper.sqlite"
        self.init, self.open = [json.loads(row) for row in SCRIPT.read_text().splitlines()]

    def script(self, *commands, **changes):
        init = deepcopy(self.init)
        init["payload"].update(changes)
        p = self.root / "script.jsonl"
        p.write_text("".join(json.dumps(row) + "\n" for row in (init, *commands)))
        return p

    def run_paper(self, *items, script=SCRIPT):
        out = simulate(stream(*items), script, self.db)
        json.dumps(out, allow_nan=False)
        with Store(self.db, readonly=True) as db:
            self.assertTrue(db.verify())
        return out

    def test_delay_and_visible_depth(self):
        out = self.run_paper(
            mark(0),
            book(0),
            book(150, "48010", "48011"),
            line(*book(275, "47100", "47101"), venue="binance"),
            book(300, "48019", "48020", sell_qty="0.004"),
            clock(1000),
        )
        order = out["status"]["order_details"]["open"]
        self.assertEqual(order["accepted_ms"], T + 300)
        self.assertEqual(Decimal(order["avg_px"]), 48020)
        self.assertEqual(Decimal(order["filled"]), Decimal("0.004"))
        self.assertEqual(Decimal(order["canceled"]), Decimal("0.006"))
        self.assertEqual(out["decisions"][0]["snapshot_id"], f"market:2:{T + 100}")
        self.assertEqual(out["decisions"][0]["response_ms"], T + 200)
        self.assertEqual(out["through_cursor"], 6)

    def test_stop_on_last_gap_against_fresh_book_only(self):
        out = self.run_paper(
            mark(0),
            book(0),
            gap(350, "book"),
            mark(400, "47300"),
            line(*book(510, "48000", "48001"), venue="binance"),
            book(700, "47200", "47201"),
            clock(1200),
        )
        self.assertEqual(out["status"]["exit_reasons"], {"STOP": 1})
        item = out["excursions"][0]
        self.assertEqual(item["closed_ms"], T + 800)
        self.assertEqual(item["mark_low"], "47300")
        self.assertEqual(Decimal(item["realized"]), Decimal("-8.01"))
        self.assertEqual(Decimal(item["net_usd"]), Decimal(out["status"]["account"]["net_after_costs"]))
        self.assertTrue(item["uncertain"])

    def test_no_ledger_changes_on_binance_or_seed(self):
        out = self.run_paper(
            mark(0),
            book(0),
            line(*gap(260, "all"), venue="binance"),
            line(*mark(400, "10000"), venue="binance"),
            line(*trade(410, "t", "2"), venue="binance"),
            (415, "seed", {"rows": []}),
            clock(500),
        )
        self.assertEqual(out["status"]["fills"]["count"], 1)
        self.assertFalse(out["status"]["gaps"]["active"])
        self.assertEqual(out["status"]["account"]["mark"], "48000")

    def test_reject_old_response_at_same_time_as_inflight_fill(self):
        # The second decision observes an order still awaiting arrival.
        second = close(250, "0.005", delay=50)
        out = self.run_paper(mark(0), book(0), clock(1000), script=self.script(self.open, second))
        self.assertEqual(out["decisions"][1]["reason"], "STALE_DECISION")
        self.assertEqual(out["status"]["fills"]["count"], 1)

    def test_stale_decision_cannot_trade_a_new_version(self):
        second = close(250, "0.005", delay=100)
        out = self.run_paper(mark(0), book(0), clock(1000), script=self.script(self.open, second))
        self.assertEqual(out["status"]["reviews"]["exit"]["reason"], "STALE_DECISION")

    def test_expiry_from_decision_snapshot_not_from_response(self):
        self.open["ttl_ms"] = 80
        out = self.run_paper(mark(0), book(0), clock(800), script=self.script(self.open))
        self.assertEqual(out["decisions"][0]["reason"], "EXPIRED")
        self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_missing_snapshot_cannot_be_repaired_after_decision(self):
        out = self.run_paper(mark(0), book(150), clock(800))
        self.assertEqual(out["decisions"][0]["reason"], "STALE_SNAPSHOT_BOOK")
        self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_same_ms_settlement_invalidates_answer(self):
        out = self.run_paper(mark(0), book(0), settlement(200, 200), clock(800))
        self.assertEqual(out["decisions"][0]["reason"], "STALE_DECISION")
        self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_window_cutoff_never_borrows_future_data(self):
        out = self.run_paper(mark(0), book(0), clock(150))
        self.assertEqual(out["end_ms"], T + 150)
        self.assertEqual(out["status"]["fills"]["count"], 0)
        self.assertEqual(out["decisions"][0]["outcome"], "IN_FLIGHT")

    def test_predicted_funding_not_charged_and_old_settlement_excluded(self):
        out = self.run_paper(
            mark(0, funding="0.009"),
            book(0),
            settlement(400, -1),
            settlement(600, 250),
            settlement(800, 400),
            settlement(900, 400),
        )
        self.assertEqual(out["diagnostics"]["pre_window_settlement"], 1)
        self.assertEqual(out["funding_settlements"], 2)
        self.assertEqual(Decimal(out["status"]["account"]["funding"]), Decimal("-0.048"))

    def test_late_settlement_stays_with_closed_round(self):
        command = close(500, "0.01", action="CLOSE")
        out = self.run_paper(
            mark(0),
            book(0),
            mark(450, "49000"),
            book(460, "48999", "49001"),
            settlement(800, 400),
            script=self.script(self.open, command),
        )
        closed = out["excursions"][0]
        self.assertEqual(closed["closed_ms"], T + 610)
        self.assertEqual(Decimal(closed["funding"]), Decimal("-0.048"))
        self.assertEqual(
            Decimal(closed["net_usd"]), Decimal(out["status"]["account"]["net_after_costs"])
        )

    def test_old_funding_arriving_in_next_round_is_counted_exactly_once(self):
        second = deepcopy(self.open)
        second["offset_ms"] = 800
        second["payload"]["command_id"] = "second"
        script = self.script(
            self.open,
            close(500, "0.01", action="CLOSE"),
            second,
            close(1350, "0.01", action="CLOSE", cid="exit2"),
        )
        out = self.run_paper(
            mark(0),
            book(0),
            mark(420, "49000"),
            book(470, "48999", "49001"),
            mark(720),
            book(755),
            settlement(1090, 400),  # First round closed at 610, second filled at 1000.
            mark(1220, "49000"),
            book(1280, "48999", "49001"),
            clock(1600),
            script=script,
        )
        with Store(self.db, readonly=True) as db:
            nets = [row["net"] for row in db.state.rounds]
            self.assertEqual(nets, [Decimal("9.4955"), Decimal("9.5435")])
            self.assertEqual(nets, [Decimal(x["net_usd"]) for x in out["excursions"]])
            self.assertEqual(sum(nets), db.state.account.cash - db.state.account.initial_cash)
            closed = [r for r in db.records() if r["kind"] == "ROUND_CLOSED"]
            self.assertEqual(closed[-1]["net"], nets[-1])

    def test_seed_credit_before_new_fill_keeps_risk_basis_and_expenses_separate(self):
        self.open["offset_ms"] = 600
        script = self.script(
            close(190, "0.01", action="CLOSE"),
            self.open,
            position=dict(qty="0.01", entry_px="47000"),
        )
        credit = line(*settlement(750, 100))  # After OPEN approval, before the first fill.
        credit["payload"]["rate"] = "-0.0001"
        self.run_paper(
            mark(0), book(0), book(500), credit, settlement(900, 850), book(950), script=script
        )
        with Store(self.db) as db:
            self.assertEqual(db.state.plan.start_equity, Decimal("5009.7740045"))
            self.assertEqual(db.state.plan.funding_paid, Decimal("0.048"))
            for kind, payload in (
                ("Expense", dict(source="ai", item_id="call", amount="0.8")),
                ("Control", dict(action="FLATTEN_STOP")),
                ("Clock", {}),
            ):
                state = db.state
                db.apply_once(Event(kind, state.seq + 1, state.now + 110, kind, payload))
            self.assertTrue(db.verify())
            nets = {r["plan_id"]: r["net"] for r in db.state.rounds}
            self.assertEqual(nets, {"seed": Decimal("9.8220045"), "open": Decimal("-0.5")})
            self.assertEqual(db.state.account.expenses, Decimal("0.8"))
            self.assertEqual(sum(nets.values()), db.state.account.cash - db.state.account.initial_cash)

    def test_proxy_index_counted_once_without_mutating_evidence(self):
        proxy = line(*settlement(800, 400))
        proxy["payload"]["index_observed_ms"] = T + 365
        out = self.run_paper(
            mark(0),
            book(0),
            gap(500, "settlement"),
            gap(700, "settlement", False),
            proxy,
            dict(proxy, recv_ms=T + 900),
            settlement(1100, 1000),
        )
        self.assertEqual(proxy["payload"]["index_observed_ms"], T + 365)
        self.assertEqual(out["diagnostics"]["proxy_settlement_count"], 1)
        self.assertEqual(out["diagnostics"]["settlement_gap_count"], 1)
        self.assertEqual(out["funding_settlements"], 2)
        self.assertEqual(Decimal(out["status"]["account"]["funding"]), Decimal("-0.096"))
        with Store(self.db, readonly=True) as db:
            self.assertNotIn("index_observed_ms", db.state.funding[0])

    def test_index_observed_after_settlement_is_not_an_estimate_for_that_hour(self):
        proxy = line(*settlement(800, 400))
        proxy["payload"]["index_observed_ms"] = T + 401
        with self.assertRaisesRegex(ValueError, "FUTURE_SETTLEMENT_INDEX"):
            simulate(stream(mark(0), book(0), proxy), SCRIPT, self.db)

    def test_marked_profit_includes_realized_partial_reductions_without_double_count(self):
        script = self.script(close(200, "0.02"), position={"qty": "0.05", "entry_px": "44000"})
        out = self.run_paper(
            mark(0, "44000"),
            book(0, "43999", "44001"),
            mark(100, "48000"),
            book(110, "48000", "48001"),
            mark(500, "45000"),
            script=script,
        )
        row = out["excursions"][0]
        self.assertEqual(Decimal(row["mfe_usd"]), 200)
        self.assertEqual(Decimal(row["peak_net_usd"]), 200)
        self.assertEqual(row["peak_net_ms"], T + 100)
        self.assertEqual(Decimal(row["floating_usd"]), 30)
        self.assertEqual(Decimal(row["realized"]), 80)
        self.assertEqual(Decimal(row["fees"]), Decimal("0.432"))
        self.assertEqual(Decimal(row["net_usd"]), Decimal("109.568"))
        self.assertEqual(Decimal(row["giveback_usd"]), Decimal("90.432"))
        self.assertEqual(Decimal(row["giveback_pct"]), Decimal("45.216"))
        self.assertEqual(Decimal(row["stop_estimate"]["loss_at_trigger_usd"]), 0)

    def test_short_excursion_flat_gap_and_stop_estimate(self):
        script = self.script(position={"qty": "-0.05", "entry_px": "48000"})
        out = self.run_paper(mark(0), book(0), mark(100, "47000"), mark(200, "48200"), script=script)
        r = out["excursions"][0]
        self.assertEqual(Decimal(r["mae_usd"]), -10)
        self.assertEqual(Decimal(r["mfe_usd"]), 50)
        self.assertEqual(Decimal(r["giveback_pct"]), 120)
        self.assertEqual(Decimal(r["stop_estimate"]["distance_px"]), 300)
        self.assertEqual(Decimal(r["stop_estimate"]["loss_at_trigger_usd"]), Decimal("26.09125"))

    def test_missing_mark_time_labeled_and_stale_mark_no_longer_sampled(self):
        out = self.run_paper(line(*mark(0), exchange_ms=None), book(0), clock(3600))
        self.assertEqual(out["diagnostics"]["mark_receive_time_only"], 1)
        self.assertFalse(out["status"]["controls"]["mark_fresh"])
        self.assertIsNone(out["excursions"][0]["net_usd"])
        self.assertIsNone(out["excursions"][0]["stop_estimate"]["distance_px"])

    def test_stale_venue_or_future_packet_blocks_open(self):
        for i, (item, reason) in enumerate(
            [
                (line(*book(150), exchange_ms=T - 4000), "book_stale"),
                (line(*book(150), exchange_ms=None), "book_missing_time"),
                (line(*mark(150), exchange_ms=T + 151), "context_future_time"),
            ]
        ):
            with self.subTest(reason):
                self.db = self.root / f"case-{i}.db"
                out = self.run_paper(mark(0), book(0), item, clock(500))
                self.assertEqual(out["diagnostics"][reason], 1)
                self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_alo_requires_live_aggressor_after_queue(self):
        self.open["payload"].update(execution="ALO", limit_px="47999", rest_ttl_ms=10000)
        out = self.run_paper(
            mark(0),
            book(0, buy_qty="0.002"),
            book(350, buy_qty="0.001"),
            line(*trade(380, "fake", "1"), venue="binance"),
            trade(400, "real", "0.005"),
            trade(410, "last", "0.002"),
            script=self.script(self.open),
        )
        self.assertEqual(out["status"]["fills"]["by_role"], {"maker": 2})
        self.assertEqual(Decimal(out["status"]["account"]["qty"]), Decimal("0.005"))

    def test_alo_never_matches_backfilled_trades(self):
        self.open["payload"].update(execution="ALO", limit_px="47999", rest_ttl_ms=10000)
        out = self.run_paper(
            mark(0),
            book(0),
            line(*trade(350, "back", "2"), backfill=True),
            gap(375, "trade", False),
            trade(400, "real", "2"),
            script=self.script(self.open),
        )
        self.assertEqual(out["status"]["fills"]["count"], 0)
        self.assertEqual(out["diagnostics"]["trade_backfill"], 1)
        self.assertEqual(out["status"]["order_details"]["open"]["reason"], "QUEUE_UNCERTAIN")

    def test_new_print_recovers_synthetic_trade_gap(self):
        out = self.run_paper(
            mark(0),
            book(0),
            line(*trade(20, "bad", "1"), exchange_ms=T + 50),
            trade(30, "new", "0.002"),
            book(40),
            clock(500),
        )
        self.assertEqual(out["diagnostics"]["trade_future_time"], 1)
        self.assertNotIn("Trade", out["status"]["gaps"]["active"])
        self.assertEqual(out["status"]["fills"]["count"], 1)

    def test_bad_print_size_cannot_clear_explicit_disconnect(self):
        out = self.run_paper(
            mark(0),
            book(0),
            trade(10, "too-small", "0.000001"),
            gap(20, "trade"),
            trade(30, "offline", "1"),
            gap(40, "trade", False),
            clock(50),
        )
        self.assertEqual(out["diagnostics"]["trade_invalid_size"], 1)
        self.assertIn("Trade", out["status"]["gaps"]["active"])
        self.assertTrue(out["status"]["controls"]["book_fresh"])

    def test_final_clock_observes_stale_deadline(self):
        out = self.run_paper(mark(0), book(0), clock(3501))
        self.assertFalse(out["status"]["controls"]["book_fresh"])
        self.assertFalse(out["status"]["controls"]["mark_fresh"])
        self.assertIsNone(out["excursions"][0]["net_usd"])

    def test_late_order_respects_renegotiated_current_book(self):
        out = self.run_paper(mark(0), book(0), book(300, "48200", "48201"), clock(500))
        self.assertEqual(out["status"]["fills"]["count"], 0)

    def test_do_not_overwrite_and_validate_script(self):
        with self.assertRaisesRegex(ValueError, "EMPTY_MARKET_WINDOW"):
            simulate([], SCRIPT, self.db)
        self.open["payload"]["account_version"] = 123
        with self.assertRaisesRegex(ValueError, "RESERVED_METADATA"):
            simulate(stream(mark(0)), self.script(self.open), self.db)
        self.db.write_bytes(b"untouched")
        with self.assertRaises(FileExistsError):
            simulate(stream(mark(0)), SCRIPT, self.db)
        self.assertEqual(self.db.read_bytes(), b"untouched")
