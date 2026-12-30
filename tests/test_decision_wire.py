from copy import deepcopy
import json
import unittest

from fly.decision.wire import decode


ITEM = dict(id="f690", held=False, actions=["WAIT", "OPEN", "CANCEL"])
HELD = dict(ITEM, held=True, actions=["WAIT", "CANCEL", "REDUCE", "CLOSE", "ADD"])
BASE = dict(id="f690", why="等待盘口补回", next_min=5)
WAIT = dict(BASE, action="WAIT", review="中价 < 50000")
CANCEL = dict(BASE, action="CANCEL", order_id="o2", ttl_ms=1001)
LEG = dict(qty="0.001", limit_px="50000", execution="IOC")
OPEN = dict(
    BASE,
    action="OPEN",
    ttl_ms=3000,
    direction="LONG",
    invalid_if="买盘消失",
    plan=dict(allow_adverse_add=False, max_added_qty="0"),
    **LEG,
)
WATCH = dict(metric="price", operator="<=", value="49800")


def choice(obj, **fields):
    content = obj if isinstance(obj, str) else json.dumps(obj)
    return dict(finish_reason="stop", message=dict(content=content, **fields))


class WireTests(unittest.TestCase):
    def reject(self, candidate, item=ITEM, code="[A-Z_]+"):
        with self.assertRaisesRegex(ValueError, "^" + code + "$"):
            decode(candidate, item)

    def test_only_the_reply_object_and_generated_watch_ids_survive(self):
        watch = [WATCH, dict(WATCH, metric="cvd_1m", venue="binance", value="-2.5")]
        for obj in (WAIT, OPEN, dict(CANCEL, review_after_cancel=True)):
            reply = choice(dict(obj, watch=watch), reasoning_content="private", refusal=None)
            before = deepcopy(reply)
            self.assertEqual(
                decode(reply, ITEM),
                dict(obj, watch=[dict(watch[0], id="w1"), dict(watch[1], id="w2")]),
            )
            self.assertEqual(reply, before)
            self.assertEqual(decode(choice(obj), ITEM), obj)

    def test_no_calls_refusals_or_partial_envelopes(self):
        for key in (
            "tool",
            "tool_call",
            "tool_calls",
            "function",
            "function_call",
            "refusal",
            "tool_call_id",
        ):
            self.reject(choice(WAIT, **{key: "private"}), code="INVALID_MESSAGE")
            self.reject(dict(choice(WAIT), **{key: "private"}), code="INVALID_MESSAGE")
        self.reject(choice(WAIT, role="tool"))
        self.reject(dict(choice(WAIT), finish_reason="length"), code="TRUNCATED")
        self.reject(dict(choice(WAIT), finish_reason=None), code="NOT_COMPLETE")
        self.reject(choice(" \t"), code="EMPTY")
        for bad in (None, [], True, dict(message=["bad"], finish_reason="stop")):
            self.reject(bad)

    def test_single_complete_json_object_and_constant_error_messages(self):
        good = json.dumps(WAIT)
        for text in (
            good + good,
            good[:-1],
            good[:-1] + ', "id":"private"}',
            good[:-1] + ', "other":{"private":0, "private":1}}',
            "prefix " + good,
            "[" * 3000 + "]" * 3000,
        ):
            self.reject(choice(text), code="NOT_JSON")
        self.reject(choice(dict(WAIT, private=True)), code="INVALID_FIELDS")
        self.reject(choice([]), code="WRONG_ID")
        self.reject(choice(dict(WAIT, id="bad")), code="WRONG_ID")
        self.reject(choice(OPEN), HELD, "NOT_ALLOWED")
        self.reject(choice(WAIT), dict(ITEM, blocked="INPUT_LIMIT"), "NOT_ALLOWED")

    def test_action_and_position_specific_fields(self):
        for obj in (WAIT, OPEN, CANCEL):
            for field in obj:
                self.reject(choice({k: v for k, v in obj.items() if k != field}))
            self.reject(choice(dict(obj, plan_state="valid")))
            self.reject(choice(dict(obj, next_min=True)))
            self.reject(choice(dict(obj, account_version=3)))
        self.reject(choice(WAIT), HELD, "MISSING_PLAN_STATE")
        self.reject(choice(dict(WAIT, plan_state="hold")), HELD)
        self.reject(choice(dict(WAIT, ttl_ms=1)))
        self.reject(choice(dict(OPEN, review="ignore")))
        self.reject(choice(dict(CANCEL, review_after_cancel=1)))
        self.reject(choice(dict(CANCEL, execution="IOC")))
        for name in (0, ["o1"], "", "   "):
            self.reject(choice(dict(CANCEL, order_id=name)))
            self.reject(choice(dict(OPEN, replaces_order_id=name)))
        for action in ("ADD", "REDUCE", "CLOSE"):
            obj = dict(BASE, action=action, ttl_ms=1000, plan_state="unknown", **LEG)
            self.assertEqual(decode(choice(obj), HELD), obj)
            self.reject(choice(dict(obj, direction="SHORT")), HELD)

    def test_multi_leg_fields_are_not_a_channel_for_server_metadata(self):
        alo = dict(LEG, execution="ALO", rest_ttl_ms=100, on_expiry={"action": "CANCEL_WAIT"})
        obj = dict(BASE, action="REDUCE", ttl_ms=1000, plan_state="valid", legs=[LEG, alo])
        self.assertEqual(decode(choice(obj), HELD), obj)
        for extra in (
            dict(**LEG),
            dict(replaces_order_id="o1"),
            dict(plan_id="x"),
            dict(batch_id="x"),
        ):
            self.reject(choice(obj | extra), HELD, "INVALID_FIELDS")
        for leg in (dict(alo, intent_id="x"), dict(alo, on_expiry={"snapshot_id": "x"})):
            self.reject(choice(dict(obj, legs=[LEG, leg])), HELD, "INVALID_FIELDS")
        self.reject(choice(dict(OPEN, plan={"take_profit": {"config_version": 1}})))

    def test_entry_references_are_optional_evidence_only_on_open(self):
        for fields in (
            dict(basis_tf="4h", horizon_min=720),
            dict(basis_tf="1d"),
            dict(horizon_min=1),
        ):
            obj = OPEN | fields
            self.assertEqual(decode(choice(obj), ITEM), obj)
            self.reject(choice(WAIT | fields), code="INVALID_FIELDS")
            self.reject(choice(OPEN | {"plan": OPEN["plan"] | fields}), code="INVALID_FIELDS")
            close = dict(BASE, action="CLOSE", ttl_ms=1000, plan_state="invalid", **LEG)
            self.reject(choice(close | fields), HELD, "INVALID_FIELDS")
        for key, values in [
            ("basis_tf", ["4H", "15m ", "<|system|>", [], 1, None]),
            ("horizon_min", [0, -1, True, "720", 2**63 // 60_000 + 1, None, {}]),
        ]:
            remaining = dict(basis_tf="4h", horizon_min=720)
            del remaining[key]
            for value in values:
                with self.subTest(key=key, value=value):
                    bad = OPEN | remaining | {key: value}
                    self.assertEqual(decode(choice(bad), ITEM), OPEN | remaining)

    def test_watch_shape_ids_bounds_and_numeric_contract(self):
        for bad in (
            None,
            {},
            [None],
            [dict(WATCH, id="w1")],
            [dict(WATCH, private=True)],
            [dict(WATCH, metric=[])],
            [dict(WATCH, operator=">")],
            [dict(WATCH, venue="other")],
            [dict(WATCH, value=2)],
            [dict(WATCH, value="NaN")],
            [WATCH] * 65,
        ):
            self.reject(choice(dict(WAIT, watch=bad)), code="INVALID_WATCH")
        accepted = decode(choice(dict(WAIT, watch=[WATCH] * 64)), ITEM)
        self.assertEqual(accepted["watch"][-1]["id"], "w64")

    def test_printable_bounded_explanations(self):
        for obj, field in ((WAIT, "why"), (WAIT, "review"), (OPEN, "invalid_if")):
            for value in (" ", "x\n", "x" * 241, "sk-" + "a" * 16, "<|system|>", "api_key=private"):
                self.reject(choice(dict(obj, **{field: value})))
            reply = dict(obj, **{field: "看" * 240})
            self.assertEqual(decode(choice(reply), ITEM), reply)
