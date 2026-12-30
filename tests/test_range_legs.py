from decimal import Decimal as D, localcontext
import unittest

from fly.decision.range_legs import expand, validate_spec
from fly.market.model import canonical
from fly.model import validate_management
from tests.test_decision_legs import trade, verify


SPEC = dict(lo="49000", hi="49101", qty="0.01000", count=3, execution="GTC", rest_ttl_ms=60_000)


def bound(legs):
    return [dict(leg, intent_id=str(i)) for i, leg in enumerate(legs)]


class RangeReductionTests(unittest.TestCase):
    def test_wire_validation_is_read_only_and_independent_of_price_and_size_ticks(self):
        spec = dict(SPEC, lo="49000.5", qty="0.010001")
        before = spec.copy()
        self.assertIsNone(validate_spec(spec))
        self.assertEqual(spec, before)
        with self.assertRaisesRegex(ValueError, "PRICE_PRECISION"):
            expand(spec, is_buy=False, sz_decimals=5)
        for invalid in (dict(lo="0"), dict(hi="-1"), dict(qty=D("0.01")), dict(count=True),
                        dict(hi=SPEC["lo"]), dict(execution="IOC"), dict(rest_ttl_ms=0)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_spec(SPEC | invalid)

    def test_long_and_short_reductions_match_exact_legs(self):
        for buy, prices in [(False, ["49000", "49051", "49101"]), (True, ["49101", "49050", "49000"])]:
            for execution in ("GTC", "ALO"):
                with self.subTest(buy=buy, execution=execution):
                    spec = dict(SPEC, execution=execution)
                    legs = expand(spec, is_buy=buy, sz_decimals=5)
                    self.assertEqual(legs, [
                        dict(limit_px=px, qty=qty, execution=execution, rest_ttl_ms=60_000)
                        for px, qty in zip(prices, ["0.00334", "0.00333", "0.00333"])
                    ])
                    self.assertEqual(spec, dict(SPEC, execution=execution))
                    validate_management(dict(reduce=legs))
                    cmd = trade("REDUCE", legs=bound(legs))
                    verify(cmd, position="-0.03" if buy else "0.03", reducible="0.01")
                    with self.assertRaisesRegex(ValueError, "REDUCE_LIMIT"):
                        verify(cmd, reducible="0.00999")

    def test_two_endpoints_and_smallest_possible_qty(self):
        for digits in range(7):
            unit = D(1).scaleb(-digits)
            spec = dict(SPEC, lo="123455.000", hi="123456.0", count=2, qty=format(2 * unit, "f"))
            legs = expand(spec, is_buy=True, sz_decimals=digits)
            self.assertEqual([x["limit_px"] for x in legs], ["123456", "123455"])
            self.assertEqual([x["qty"] for x in legs], [format(unit, "f")] * 2)

    def test_interpolation_does_not_accumulate_rounding_error(self):
        for count in (4, 7, 10, 17, 101):
            for buy in (False, True):
                with self.subTest(count=count, buy=buy):
                    spec = dict(SPEC, count=count)
                    legs = expand(spec, is_buy=buy, sz_decimals=5)
                    base, extra = divmod(1000, count)
                    self.assertEqual(len(legs), count)
                    self.assertEqual(sum(D(x["qty"]) for x in legs), D(spec["qty"]))
                    for rank, leg in enumerate(legs):
                        i = count - rank - 1 if buy else rank
                        offset, remainder = divmod(101 * i, count - 1)
                        rounded = offset + (not buy and remainder > 0)
                        self.assertEqual(leg["limit_px"], str(49000 + rounded))
                        self.assertEqual(D(leg["qty"]) * 100000, base + (rank < extra))

    def test_prices_cross_a_tick_boundary(self):
        spec = dict(SPEC, lo="9999.7", hi="10003", count=4)
        for buy, expected in [
            (False, ["9999.7", "10001", "10002", "10003"]),
            (True, ["10003", "10001", "10000", "9999.7"]),
        ]:
            legs = expand(spec, is_buy=buy, sz_decimals=5)
            self.assertEqual([x["limit_px"] for x in legs], expected)
        # Three distinct bids fit. Rounding up the middle ask instead yields
        # the upper endpoint, so the entire sell group must be rejected.
        spec.update(hi="10001", count=3)
        self.assertEqual([x["limit_px"] for x in expand(spec, is_buy=True, sz_decimals=5)],
                         ["10001", "10000", "9999.7"])
        with self.assertRaisesRegex(ValueError, "RANGE_PRICE_COLLISION"):
            expand(spec, is_buy=False, sz_decimals=5)

    def test_large_fixed_point_values_ignore_caller_precision(self):
        spec = dict(SPEC, lo="9999999999999999800", hi="9999999999999999999",
                    qty="9999999999999999999.99999", count=7)
        with localcontext() as ctx:
            ctx.prec = 3
            got = expand(spec, is_buy=True, sz_decimals=5)
        self.assertEqual(got, expand(spec, is_buy=True, sz_decimals=5))
        self.assertEqual(sum(D(x["qty"]) for x in got), D(spec["qty"]))
        self.assertEqual(got[0]["limit_px"], spec["hi"])
        self.assertEqual(got[-1]["limit_px"], spec["lo"])
        for leg in got:
            for field in ("limit_px", "qty"):
                self.assertRegex(leg[field], r"^[0-9]+(?:\.[0-9]*[1-9])?$")

    def test_no_repair_of_inexact_totals_endpoints_or_impossible_ranges(self):
        for override, error in [
            (dict(lo="49102"), "INVALID_RANGE"), (dict(lo="49101"), "INVALID_RANGE"),
            (dict(lo="49000.5"), "PRICE_PRECISION"), (dict(hi="49101.5"), "PRICE_PRECISION"),
            (dict(hi="49001"), "RANGE_PRICE_COLLISION"), (dict(qty="0.00002"), "RANGE_SIZE"),
            (dict(qty="0.010001"), "SIZE_PRECISION"), (dict(qty="0.000001"), "SIZE_ROUNDS_TO_ZERO"),
            (dict(qty="0"), "INVALID_SIZE"), (dict(lo="-1"), "INVALID_PRICE"),
            (dict(hi="10000000000000000000"), "INVALID_PRICE"),
            (dict(qty=0.01), "INVALID_SIZE"), (dict(hi=D("49010")), "INVALID_PRICE"),
            (dict(qty="1e-2"), "INVALID_SIZE"), (dict(lo="NaN"), "INVALID_PRICE"),
        ]:
            for buy in (False, True):
                with self.subTest(override=override, buy=buy), self.assertRaisesRegex(ValueError, error):
                    expand(SPEC | override, is_buy=buy, sz_decimals=5)

    def test_strict_wire_fields_and_unsigned_integers(self):
        for key in SPEC:
            other = SPEC.copy()
            other.pop(key)
            with self.subTest(missing=key), self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                expand(other, is_buy=False, sz_decimals=5)
        for invalid in (None, [], dict(SPEC, mode="APPEND"), dict(SPEC, intent_id="x")):
            with self.assertRaisesRegex(ValueError, "^INVALID_FIELDS$"):
                expand(invalid, is_buy=False, sz_decimals=5)
        for key in ("count", "rest_ttl_ms"):
            for bad in (False, True, -1, 0, "3", 3.0, 2**63):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, "INVALID_INTEGER"):
                    expand(SPEC | {key: bad}, is_buy=False, sz_decimals=5)
        with self.assertRaisesRegex(ValueError, "INVALID_INTEGER"):
            expand(dict(SPEC, count=1), is_buy=False, sz_decimals=5)
        for bad in ("IOC", "gtc", [], None):
            with self.assertRaisesRegex(ValueError, "INVALID_EXECUTION"):
                expand(dict(SPEC, execution=bad), is_buy=False, sz_decimals=5)
        for options in (dict(is_buy=1), dict(attached=0), dict(sz_decimals=True), dict(sz_decimals=7)):
            with self.assertRaises(ValueError):
                expand(SPEC, **(dict(is_buy=False, sz_decimals=5) | options))

    def test_resource_guard_uses_encoded_bytes_not_a_trading_limit(self):
        spec = dict(SPEC, lo="10000", hi="90000", qty="100000")
        with self.assertRaisesRegex(ValueError, "RANGE_TOO_LARGE"):
            expand(dict(spec, count=2**63 - 1), is_buy=False, sz_decimals=5)
        # Constant-width levels, each with one whole BTC. The next level is
        # valid on the price grid but no longer fits in the expansion budget.
        sample = dict(limit_px="10000", qty="1", execution="GTC", rest_ttl_ms=60_000)
        count = (256 * 1024 - 1) // (len(canonical(sample)) + 1)
        legs = expand(dict(spec, count=count, qty=str(count)), is_buy=False, sz_decimals=5)
        self.assertLessEqual(len(canonical(legs)), 256 * 1024)
        with self.assertRaisesRegex(ValueError, "RANGE_TOO_LARGE"):
            expand(dict(spec, count=count + 1, qty=str(count + 1)), is_buy=False, sz_decimals=5)


class RangeEntryTests(unittest.TestCase):
    def test_attached_target_execution_is_always_implicit(self):
        target = SPEC.copy()
        target.pop("execution")
        with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
            expand(target, is_buy=False, sz_decimals=5)
        for execution in ("ALO", "GTC", "IOC", None):
            with self.assertRaisesRegex(ValueError, "INVALID_FIELDS"):
                expand(dict(target, execution=execution), is_buy=False, sz_decimals=5, attached=True)

    def test_long_and_short_open_add_and_opposite_side_targets(self):
        for buy, side, stop, lo, hi, expected in [
            (True, "LONG", "48000", "49200", "49301", ["49200", "49251", "49301"]),
            (False, "SHORT", "50000", "48800", "48901", ["48901", "48850", "48800"]),
        ]:
            with self.subTest(side=side):
                entry = expand(SPEC, is_buy=buy, sz_decimals=5)
                target = dict(lo=lo, hi=hi, qty=SPEC["qty"], count=3, rest_ttl_ms=45_000)
                tps = expand(target, is_buy=not buy, sz_decimals=5, attached=True)
                self.assertEqual(tps, [
                    dict(limit_px=px, qty=qty, rest_ttl_ms=45_000)
                    for px, qty in zip(expected, ["0.00334", "0.00333", "0.00333"])
                ])
                plan = dict(allow_adverse_add=True, max_added_qty="0.01", stop_mark_px=stop,
                            risk_usd="20", take_profits=tps)
                cmd = trade("OPEN", direction=side, limit_px="49101" if buy else "49000",
                            plan=plan, position_policy=3, complete_entry=True)
                verify(cmd)
                with self.assertRaisesRegex(ValueError, "SINGLE_ENTRY_REQUIRED"):
                    verify(trade("OPEN", direction=side, legs=bound(entry), plan=plan,
                                 position_policy=3, complete_entry=True))
                validate_management(dict(add=entry))
                verify(trade("ADD", legs=bound(entry)), position="0.03" if buy else "-0.03")
                for override, code in [
                    (dict(qty="0.01001"), "REDUCE_LIMIT"),
                    (dict(lo="49101") if buy else dict(hi="49000"), "INVALID_TAKE_PROFIT"),
                    (dict(rest_ttl_ms=100), "INVALID_TP_WINDOW"),
                    (dict(rest_ttl_ms=2**63 - 1), "INVALID_INTEGER"),
                ]:
                    bad = expand(target | override, is_buy=not buy, sz_decimals=5, attached=True)
                    with self.assertRaisesRegex(ValueError, code):
                        verify(dict(cmd, plan=dict(plan, take_profits=bad)))
