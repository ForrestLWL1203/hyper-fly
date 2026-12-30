from copy import deepcopy
from decimal import Decimal, localcontext
import unittest

from fly.decision.legs import validate_trade
from fly.model import validate_command


def trade(action="ADD", **fields):
    cmd = dict(
        action=action,
        command_id="c",
        decision_id="d",
        snapshot_id="s",
        account_version=1,
        config_version=1,
        valid_until_ms=1101,
    )
    if action == "OPEN":
        cmd.update(direction="LONG", plan=dict(allow_adverse_add=False, max_added_qty="0"))
    if "legs" in fields:
        cmd.update(plan_id="p", batch_id="b")
    else:
        cmd.update(execution="IOC", qty="0.01", limit_px="50000")
    return cmd | fields


def verify(cmd, **overrides):
    options = dict(
        sz_decimals=5,
        position="0" if cmd["action"] == "OPEN" else "0.03",
        reducible="0" if cmd["action"] == "OPEN" else "0.03",
        allow_alo=True,
        now=1000,
        order_latency_ms=100,
        cancel_latency_ms=50,
    )
    validate_command(cmd)
    return validate_trade(cmd, **(options | overrides))


def legs(*sizes):
    return [
        dict(intent_id=str(i), qty=q, limit_px="50000", execution="IOC") for i, q in enumerate(sizes)
    ]


class TradeLegTests(unittest.TestCase):
    def test_precise_decimal_strings_only_and_no_silent_rounding(self):
        verify(trade(qty="0.000010", limit_px="123456"))
        verify(trade(limit_px="123.45"), sz_decimals=3)
        for field, value in (
            ("qty", "0.019999999999999999"),
            ("qty", "0.000001"),
            ("qty", Decimal("0.01")),
            ("limit_px", "64321.65"),
            ("limit_px", "123.456"),
            ("limit_px", Decimal("123")),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                verify(trade(**{field: value}), sz_decimals=3)
        with self.assertRaisesRegex(ValueError, "PRICE_PRECISION"):
            verify(trade("REDUCE", limit_px="64321.5"))

    def test_open_and_add_position_and_plan_size(self):
        verify(trade("OPEN"))
        verify(trade(), position="-0.03")
        with self.assertRaisesRegex(ValueError, "ROUND_ACTIVE"):
            verify(trade("OPEN"), position="-0.01")
        with self.assertRaisesRegex(ValueError, "FLAT"):
            verify(trade(), position="0")
        for value in ("0.000011", "-0", Decimal("0")):
            cmd = trade("OPEN")
            cmd["plan"]["max_added_qty"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                verify(cmd)

    def test_batch_is_checked_as_one_quantity_in_private_decimal_context(self):
        cmd = trade("REDUCE", legs=legs("0.01", "0.01999"))
        before = deepcopy(cmd)
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertIsNone(verify(cmd, position="-0.03", reducible="0.02999"))
        with self.assertRaisesRegex(ValueError, "REDUCE_LIMIT"):
            verify(cmd, reducible="0.02998")
        self.assertEqual(before, cmd)
        for size in ("0.02", "0.02001"):
            with self.assertRaisesRegex(ValueError, "REDUCE_LIMIT"):
                verify(trade("REDUCE", legs=legs("0.01", size)))

    def test_reserved_quantity_exception_only_for_single_exact_ioc_close(self):
        for pos in ("0.03", "-0.03"):
            verify(trade("CLOSE", qty="0.03"), position=pos, reducible="0")
            for size in ("0.02999", "0.03001"):
                with self.assertRaisesRegex(ValueError, "CLOSE_SIZE"):
                    verify(trade("CLOSE", qty=size), position=pos, reducible="0")
            for cmd in (
                trade("CLOSE", qty="0.03", execution="ALO", rest_ttl_ms=1),
                trade("CLOSE", legs=legs("0.03")),
                trade("CLOSE", legs=legs("0.01", "0.02")),
            ):
                verify(cmd, position=pos)
                with self.assertRaisesRegex(ValueError, "REDUCE_LIMIT"):
                    verify(cmd, position=pos, reducible="0.02999")

    def test_exclusive_deadlines_include_both_order_latencies_and_cancel(self):
        with self.assertRaisesRegex(ValueError, "EXPIRED"):
            verify(trade(valid_until_ms=1100))
        fallback = dict(action="IOC_REMAINDER", limit_px="50001", until_ms=1451)
        cmd = trade(execution="ALO", rest_ttl_ms=200, on_expiry=fallback)
        verify(cmd)
        with self.assertRaisesRegex(ValueError, "TRADE_GAP"):
            verify(cmd, allow_alo=False)
        with self.assertRaisesRegex(ValueError, "INVALID_AUTH_WINDOW"):
            verify(dict(cmd, on_expiry=dict(fallback, until_ms=1450)))
        with self.assertRaisesRegex(ValueError, "PRICE_PRECISION"):
            verify(dict(cmd, on_expiry=dict(fallback, limit_px="50001.1")))

    def test_take_profit_is_alo_and_checks_every_entry_route(self):
        fallback = dict(action="IOC_REMAINDER", limit_px="49900", until_ms=1451)
        cmd = trade("OPEN", direction="SHORT", execution="ALO", rest_ttl_ms=200, on_expiry=fallback)
        tp = cmd["plan"]["take_profit"] = dict(limit_px="49899", rest_ttl_ms=101)
        verify(cmd)
        tp["limit_px"] = "49900"
        with self.assertRaisesRegex(ValueError, "INVALID_TAKE_PROFIT"):
            verify(cmd)
        cmd = trade("OPEN")
        tp = cmd["plan"]["take_profit"] = dict(limit_px="50002", rest_ttl_ms=101)
        with self.assertRaisesRegex(ValueError, "TRADE_GAP"):
            verify(cmd, allow_alo=False)
        tp["rest_ttl_ms"] = 100
        with self.assertRaisesRegex(ValueError, "INVALID_TP_WINDOW"):
            verify(cmd)
        tp.update(limit_px="50002.5", rest_ttl_ms=101)
        with self.assertRaisesRegex(ValueError, "PRICE_PRECISION"):
            verify(cmd)

    def test_no_timer_can_overflow_int64(self):
        limit = 2**63
        with self.assertRaisesRegex(ValueError, "INVALID_INTEGER"):
            verify(trade(), now=limit - 100)
        verify(trade(execution="ALO", rest_ttl_ms=limit - 1151))
        with self.assertRaisesRegex(ValueError, "INVALID_INTEGER"):
            verify(trade(execution="ALO", rest_ttl_ms=limit - 1150))
        cmd = trade("OPEN", execution="ALO", rest_ttl_ms=200)
        cmd["plan"]["take_profit"] = dict(limit_px="50001", rest_ttl_ms=limit - 1400)
        with self.assertRaisesRegex(ValueError, "INVALID_INTEGER"):
            verify(cmd)
