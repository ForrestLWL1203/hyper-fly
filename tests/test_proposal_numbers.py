"""Only explicit decimal amounts from proposal.1 can lose their JSON quotes."""

from decimal import Decimal
from unittest import TestCase

from fly.decision.response import proposal_json, reply_json
from fly.market.model import canonical
from fly.models import gateway
from fly.replay import load_json
from fly.runtime.worker import Completion
from tests.market.test_paper import T, book, stream, trade
from tests.test_plan_schedule import _PlanSession
from tests.test_planning import pullback


class ProposalNumbersTests(TestCase):
    def test_read_only_known_price_and_size_slots_without_float_rounding(self):
        raw = ('{"action":"OPEN","qty":0.2124,"limit_px":46850,"stop_mark_px":47080,'
               '"targets":[{"limit_px":46384,"share_bps":10000}],'
               '"trigger":{"zone":[46850,46870.00],"min_flow_pct":55},'
               '"adds":[{"qty":0.00001000000000000001,"limit_px":46900,'
               '"at_px":46910.3,"stop_mark_px":47000,"targets":[{"limit_px":46380}]}]}')
        obj = reply_json({"proposal_id": "proposal-example"}, raw)
        self.assertEqual(obj, dict(
            action="OPEN", qty="0.2124", limit_px="46850", stop_mark_px="47080",
            targets=[dict(limit_px="46384", share_bps=10000)],
            trigger=dict(zone=["46850", "46870.00"], min_flow_pct=55),
            adds=[dict(qty="0.00001000000000000001", limit_px="46900", at_px="46910.3",
                       stop_mark_px="47000", targets=[dict(limit_px="46380")])]))
        self.assertEqual(proposal_json('{"action":"PREVIEW","trigger":{"value":10.0,"then":[12,11.2]}}'),
                         dict(action="PREVIEW", trigger=dict(value="10.0", then=["12", "11.2"])))
        # No change to either the ledger or older trade protocols.
        for read in (load_json, lambda text: reply_json({"execution_plan": 1}, text)):
            with self.assertRaises(ValueError):
                read(raw)

    def test_malformed_or_unrelated_numbers_never_gain_string_semantics(self):
        for fragment in ('"qty":1e-4', '"limit_px":1E4', '"qty":NaN', '"qty":Infinity',
                         '"qty":0.1,"qty":0.2', '"ttl_ms":30000.0', '"leverage":5.0',
                         '"trigger":{"min_flow_pct":55.0}', '"trigger":{"then":{"0":1.0}}',
                         '"targets":[{"share_bps":1.0}]', '"extra":{"qty":0.1}', '"why":1.2'):
            with self.subTest(fragment=fragment), self.assertRaises(ValueError):
                proposal_json('{"action":"OPEN",' + fragment + '}')
        for action in ("WAIT", "ADD", "MANAGE"):
            with self.subTest(action=action), self.assertRaises(ValueError):
                proposal_json('{"action":"' + action + '","qty":0.1}')
        self.assertIs(proposal_json('{"action":"OPEN","limit_px":true}')["limit_px"], True)


class ProposalNumberExecutionTests(_PlanSession):
    def test_raw_decimal_short_waits_for_fresh_depth_and_seals_exact_prices(self):
        item = self.calls[0]
        plan = pullback(id=item["proposal_id"], direction="SHORT", anchor="1h.high",
                        invalidation=dict(ref="1h.high", confirm="MARK"),
                        qty="0.04000", limit_px=49498, stop_mark_px=50300,
                        adds=[], no_add_reason="单档",
                        targets=[dict(execution="GTC", limit_px=48300, share_bps=10000)])
        text = canonical(plan).replace('"0.04000"', '0.04000')
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=text))
        self.assertEqual(gateway._interpret(item, choice, {}, 20, ()), ("CANDIDATE", "OPEN"))
        self.worker.ready = Completion(gateway._validate(item), "CANDIDATE", choice)
        for row in stream(trade(10, "consumed", "0.1", "49498")):
            self.actor.add(row)
        self.actor.pulse(T + 20)
        self.actor.pulse(T + 21)
        self.assertFalse(self.actor.state.orders)
        for row in stream(book(100, "49499", "49501")):
            self.actor.add(row)
        self.actor.pulse(T + 101)
        self.actor.pulse(T + 205)
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.04"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(choice["message"]["content"], text)
        p = self.actor.state.plan.mandate["proposal"]
        self.assertEqual((p["qty"], p["limit_px"], p["stop_mark_px"]), ("0.04000", "49498", "50300"))
        self.assertEqual(p["targets"][0]["limit_px"], "48300")
        self.actor.close(T + 210)
        self.assertTrue(self.db.verify())

    def test_too_many_decimals_stay_invalid(self):
        self.answer(10, **pullback(qty=0.040001))
        self.assertEqual(self.actor.log["result"]["reason"], "SIZE_PRECISION")
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 11)
