"""End-to-end paper scenarios. Expected amounts are hand calculated."""

import unittest
from decimal import Decimal as D

from fly.engine import step
from fly.model import Event
from fly.risk import assess
from tests.support import rows as scenario


def payload(rows, name):
    return next(row["payload"] for row in rows if row["event_id"] == name)


def append_command(rows, name, version, action, **fields):
    last = rows[-1]
    at = last["recv_ms"] + 1
    rows.append(
        dict(
            event_id=name,
            recv_ms=at,
            seq=last["seq"] + 1,
            kind="Command",
            payload=dict(
                command_id=name,
                decision_id="decision-" + name,
                snapshot_id="snap-" + name,
                account_version=version,
                config_version=1,
                valid_until_ms=at + 5000,
                action=action,
                **fields,
            ),
        )
    )


def replay(rows):
    """Index intermediate states by input ID so a bad checkpoint is easy to locate."""
    state = None
    states, log = {}, {}
    for row in rows:
        event = Event.parse(row)
        state, records = step(state, event)
        states[event.event_id] = state
        log[event.event_id] = records
    return states, log


class AcceptanceTests(unittest.TestCase):
    def assert_account(self, state, *, qty, entry, cash, fills):
        a = state.account
        self.assertEqual((a.qty, a.entry_px, a.cash), (D(qty), D(entry), D(cash)))
        self.assertEqual(len(state.fills), fills)
        self.assertEqual(len({f["fill_id"] for f in state.fills}), fills)

    def assert_flat(self, state, *, cash, fills, realized, fees, funding="0"):
        self.assert_account(state, qty="0", entry="0", cash=cash, fills=fills)
        a = state.account
        self.assertEqual((a.realized, a.fees, a.funding), (D(realized), D(fees), D(funding)))
        self.assertEqual(a.cost, 0)
        self.assertIsNone(state.plan)
        self.assertEqual(len(state.rounds), 1)
        for key, order in state.orders.items():
            self.assertIn(order.status, ("FILLED", "CANCELED"), key)
            self.assertEqual(order.remaining, 0, key)

    def assert_review(self, records, reason, used=None):
        reviews = [r for r in records if r["kind"] in ("APPROVED", "REJECTED")]
        self.assertEqual(len(reviews), 1, records)
        self.assertEqual(reviews[0]["reason"], reason)
        if used is not None:
            self.assertEqual(reviews[0]["risk"]["used"], D(used))

    def test_a_reject_entire_request_even_with_shallow_book(self):
        for depth in ("1", "0.005"):
            with self.subTest(depth=depth):
                rows = scenario("risk_rejected")
                payload(rows, "add-book")["asks"][0][1] = depth
                states, log = replay(rows)
                self.assert_review(log["open"], "OK", "21.521")
                self.assert_review(log["add"], "RISK_BUDGET", "33.0375")
                self.assert_account(states["add"], qty=".02", entry="85000", cash="4999.235", fills=1)
                self.assertEqual(states["add"].account, states["open"].account)
                self.assertNotIn("add", states["add"].orders)

    def test_b_ioc_partial_funding_redelivery_and_gap_exit(self):
        s, _ = replay(scenario("ioc_partial_stop"))
        self.assert_account(s["open"], qty=".02", entry="85000", cash="4999.235", fills=1)
        self.assert_account(s["add"], qty=".025", entry="84900", cash="4999.044875", fills=2)
        self.assertEqual(s["add"].account.equity(D("84500")), D("4989.044875"))
        self.assertEqual(s["add"].orders["add"].status, "CANCELED")
        self.assertEqual(s["add"].orders["add"].canceled, D(".015"))
        self.assert_account(s["funding"], qty=".025", entry="84900", cash="4998.834875", fills=2)
        self.assertEqual(s["funding"].account.funding, D("-.21"))
        self.assert_account(s["reduce"], qty=".015", entry="84900", cash="5008.448325", fills=3)
        self.assertEqual(s["reduce"].account.equity(D("85900")), D("5023.448325"))
        reduced = s["reduce"]
        self.assertEqual(
            assess(reduced.account, reduced.config, reduced.plan, reduced.mark, reduced.live()).used,
            D("15.618675"),
        )
        for key in ("duplicate-funding", "duplicate-reduce", "mark-84000"):
            self.assertEqual(s[key].account, s["reduce"].account, key)
            self.assertEqual(s[key].fills, s["reduce"].fills, key)
        self.assert_flat(
            s["stop-book"], cash="4992.882", fills=4, realized="-5", fees="1.908", funding="-.21"
        )

    def test_c_queue_cancel_latency_and_stop_without_book(self):
        s, log = replay(scenario("alo_cancel_stop"))
        self.assert_review(log["open"], "OK", "11.0095")
        self.assert_account(s["smaller-book"], qty="0", entry="0", cash="5000", fills=0)
        for key in ("T1", "duplicate-trade", "cancel"):
            self.assert_account(s[key], qty=".006", entry="84500", cash="4999.92395", fills=1)
        for key in ("T2", "mark-84000"):
            self.assert_account(s[key], qty=".010", entry="84500", cash="4999.87325", fills=2)
            self.assertEqual(s[key].orders["open"].status, "CANCEL_PENDING")
        self.assertEqual(s["mark-84000"].plan.exit_reason, "STOP")
        for key in ("T3", "cancel-due", "T4"):
            self.assert_account(s[key], qty=".012", entry="84500", cash="4999.8479", fills=3)
        self.assertEqual(s["cancel-due"].orders["open"].status, "CANCELED")
        self.assertEqual(s["cancel-due"].orders["open"].canceled, D(".008"))
        self.assertEqual([f["role"] for f in s["stop-book"].fills], ["maker"] * 3 + ["taker"])
        self.assert_flat(s["stop-book"], cash="4992.19484", fills=4, realized="-7.2", fees=".60516")

    def test_c_early_stop_does_not_ignore_late_buy(self):
        rows = scenario("alo_cancel_stop")
        # First exit is possible at +375ms, before T3. A new book permits the top-up exit.
        stop = rows[-1]
        early = dict(
            stop,
            event_id="early",
            recv_ms=stop["recv_ms"] - 225,
            payload=dict(stop["payload"], book_id="early"),
        )
        rows.insert(next(i for i, r in enumerate(rows) if r["event_id"] == "T3"), early)
        for i, row in enumerate(rows, 1):
            row["seq"] = i
        s, _ = replay(rows)
        self.assertEqual(s["early"].account.qty, 0)
        self.assertEqual(len(s["early"].fills), 3)
        self.assert_flat(s["stop-book"], cash="4992.19484", fills=5, realized="-7.2", fees=".60516")

    def test_c_same_size_late_buy_requires_another_exit_on_same_book(self):
        rows = scenario("alo_cancel_stop")
        stop = rows.pop()
        early = dict(
            stop,
            event_id="early",
            recv_ms=stop["recv_ms"] - 225,
            payload=dict(stop["payload"], book_id="early"),
        )
        payload(rows, "T3")["qty"] = "0.010"
        rows.insert(next(i for i, r in enumerate(rows) if r["event_id"] == "T3"), early)
        for i, row in enumerate(rows, 1):
            row["seq"] = i
        s, _ = replay(rows)
        self.assertEqual(s["early"].account.qty, 0)
        self.assertEqual(s["T3"].account.qty, 0)
        self.assertEqual(s["T3"].book.bids[0][1], D(".980"))
        self.assertEqual([f["qty"] for f in s["T3"].fills if f["role"] == "taker"], [D(".010")] * 2)
        self.assertIsNone(s["T3"].plan)
        self.assertEqual(s["T3"].rounds[-1]["reason"], "STOP")

    def test_d_authorization_applies_to_confirmed_remainder_only(self):
        s, log = replay(scenario("alo_expiry_ioc"))
        self.assert_review(log["open"], "OK", "11.716590")
        self.assert_account(s["expiry"], qty=".006", entry="84500", cash="4999.92395", fills=1)
        self.assertEqual(s["expiry"].orders["open"].status, "CANCEL_PENDING")
        self.assert_account(s["T2"], qty=".010", entry="84500", cash="4999.87325", fills=2)
        final = s["settled"]
        self.assert_account(final, qty=".020", entry="84505", cash="4999.492955", fills=3)
        self.assertEqual(final.account.equity(D("84510")), D("4999.592955"))
        self.assertEqual(final.account.fees, D(".507045"))
        self.assertEqual(
            assess(final.account, final.config, final.plan, final.mark, final.live()).used,
            D("11.363045"),
        )
        self.assertEqual(final.fills, s["cancel-due"].fills)
        self.assertEqual(len(final.orders), 2)
        self.assertEqual([f["role"] for f in final.fills], ["maker", "maker", "taker"])
        self.assertEqual([D(f["fee"]) for f in final.fills], [D(".07605"), D(".0507"), D(".380295")])

    def test_d_no_fallback_without_price_or_authority(self):
        for variant in ("price", "expired", "disabled"):
            with self.subTest(variant=variant):
                rows = scenario("alo_expiry_ioc")
                order = payload(rows, "open")
                if variant == "price":
                    payload(rows, "replacement-book")["asks"][0][0] = "84511"
                elif variant == "expired":
                    order["on_expiry"]["until_ms"] = rows[-2]["recv_ms"]
                else:
                    order["on_expiry"] = {"action": "CANCEL_WAIT"}
                s, _ = replay(rows)
                self.assert_account(s["settled"], qty=".010", entry="84500", cash="4999.87325", fills=2)

    def test_e_three_profit_targets_share_position_with_stop(self):
        s, _ = replay(scenario("ladder_stop"))
        for event, qty in [("first", ".015"), ("second", ".012"), ("late", ".010")]:
            self.assertEqual(s[event].account.qty, D(qty), event)
        self.assertEqual(s["cancel-due"].orders["ladder/tp2"].status, "CANCELED")
        self.assertEqual(s["cancel-due"].orders["ladder/tp2"].canceled, D(".002"))
        self.assertEqual(s["mark-84000"].account.qty, 0)
        self.assertEqual(s["mark-84000"].orders["ladder/tp3"].status, "CANCEL_PENDING")
        self.assert_flat(
            s["protective-cancel-due"], cash="4995.228825", fills=5, realized="-3.5", fees="1.271175"
        )

    def test_e_all_targets_fill_before_stop(self):
        rows = scenario("ladder_stop")
        rows = [r for r in rows if r["event_id"] != "cancel"]
        payload(rows, "second")["qty"] = "0.007"
        payload(rows, "late").update(px="87000", qty="0.008")
        s, _ = replay(rows)
        self.assertEqual(s["late"].account.qty, 0)
        self.assert_flat(
            s["protective-cancel-due"], cash="5024.476175", fills=4, realized="25.5", fees="1.023825"
        )

    def test_e_reserved_quantity_is_not_available_before_cancel_confirmation(self):
        rows = scenario("ladder_stop")
        for checkpoint, version in [("ladder", 2), ("second", 4), ("late", 6)]:
            with self.subTest(at=checkpoint):
                end = next(i for i, row in enumerate(rows) if row["event_id"] == checkpoint)
                prefix = rows[: end + 1]
                # A recent snapshot is available, so a stale book cannot mask an oversell.
                last = prefix[-1]
                prefix.append(
                    dict(
                        event_id="refresh",
                        recv_ms=last["recv_ms"] + 1,
                        seq=last["seq"] + 1,
                        kind="Book",
                        payload=dict(payload(rows, "ladder-book"), book_id="refresh"),
                    )
                )
                append_command(
                    prefix, "extra", version, "REDUCE", execution="IOC", qty="0.001", limit_px="84999"
                )
                s, log = replay(prefix)
                self.assertEqual(s["extra"].account, s[checkpoint].account)
                self.assertEqual(s["extra"].fills, s[checkpoint].fills)
                self.assertNotIn("extra", s["extra"].orders)
                self.assert_review(log["extra"], "REDUCE_LIMIT")

    def test_f_budget_buffer_is_shared_across_both_legs(self):
        for fraction, reason, active in [("0", "RISK_BUDGET", 0), ("0.10", "APPROVED_IN_BUFFER", 2)]:
            with self.subTest(fraction=fraction):
                rows = scenario("ladder_budget")
                payload(rows, "init")["risk_buffer"] = dict(mode="target_fraction", value=fraction)
                s, log = replay(rows)
                self.assert_review(log["ladder"], reason, "41.5397")
                self.assertEqual(sum(o.remaining > 0 for o in s["ladder"].orders.values()), active)
                self.assertEqual(s["ladder"].account, s["open"].account)

    def test_f_one_at_a_time_pending_cancel_still_counts_against_budget(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                rows = scenario("ladder_budget")
                legs = rows.pop()["payload"]["legs"]
                if reverse:
                    legs.reverse()
                append_command(rows, "first", 1, "ADD", **legs[0])
                append_command(rows, "cancel", 2, "CANCEL", order_id="first")
                append_command(rows, "second", 3, "ADD", **legs[1])
                s, log = replay(rows)
                self.assert_review(log["first"], "OK", "30.5302" if reverse else "32.5305")
                self.assert_review(log["second"], "RISK_BUDGET", "41.5397")
                self.assertEqual(s["second"].orders["first"].status, "CANCEL_PENDING")
                self.assertNotIn("second", s["second"].orders)

    def test_f_multiple_orders_cannot_spend_passive_buffer(self):
        rows = scenario("ladder_budget")
        init = payload(rows, "init")
        init["initial_cash"] = "5000.765"  # Exactly $5000 after the 0.765 entry fee.
        init["risk_target"]["value"] = "1000"
        payload(rows, "open")["plan"]["max_added_qty"] = "0.280"
        for leg in payload(rows, "ladder")["legs"]:
            leg["qty"] = "0.140"
        s, log = replay(rows)
        self.assertEqual(s["open"].account.cash, D("5000"))
        self.assert_review(log["ladder"], "EXPOSURE_LIMIT")
        self.assertEqual(set(s["ladder"].orders), {"open"})

    def test_g_only_sell_minimum_lots_above_hard_ceiling(self):
        s, _ = replay(scenario("exposure_buffer"))
        for mark, equity in [(100000, 5000), (99000, 4750), (98000, 4500)]:
            state = s[f"mark-{mark}"]
            self.assertEqual(state.account.equity(D(mark)), equity)
            self.assertEqual(state.account.qty, D(".25"))
            self.assertFalse(state.fills)
            self.assertEqual(state.band, "NORMAL" if mark == 100000 else "BUFFER")
        final = s["settled"]
        self.assert_account(final, qty=".24095", entry="100000", cash="4972.4549675", fills=1)
        self.assertEqual(final.account.fees, D(".3950325"))
        self.assertEqual(final.account.equity(D(97000)), D("4249.6049675"))
        self.assertEqual(final.account.qty * 97000, D("23372.15"))
        self.assertEqual(final.band, "BUFFER")
        self.assertEqual(final.plan.stop, D("95000"))
        self.assertEqual(final.fills, s["mark-97000"].fills)
        self.assertGreater(D("23373.12"), D("5.5") * D("4249.605404"))  # One lot less.
        self.assertLessEqual(final.account.qty * 97000, D("5.5") * final.account.equity(D(97000)))
