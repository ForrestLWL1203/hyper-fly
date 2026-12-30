"""A single approved MANAGE can own orders on both sides of a position."""

from unittest import TestCase

from fly.runtime.audit import audit
from fly.runtime.worker import Completion
from fly.strategies import payload
from tests import test_runtime_session as fixture
from tests.test_decision_protocol import raw
from tests.test_execution_plan import PLAN, manage, price


class AuditManageTests(TestCase):
    def test_manage_links_both_add_and_reduce_to_one_dispatch(self):
        case = fixture.RuntimeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.payload = payload("aggressive")
        case.start()
        case.warm()
        case.worker.answer("OPEN", plan=PLAN, style_use="APPLIED")
        case.pulse(10)
        case.pulse(111)

        frame = case.worker.requests[-1]
        cid = "d-" + frame["snapshot_hash"]
        reply = manage(add=[price(47900)], reduce=[price(49000)], style_use="APPLIED")["reply"]
        reply["id"] = frame["id"]
        case.worker.ready = Completion(cid, "CANDIDATE", raw(reply))
        case.pulse(120)
        case.pulse(230)
        orders = case.db.state.live()
        self.assertCountEqual([o.action for o in orders], ["ADD", "REDUCE"])

        timeline = audit(case.root)["timeline"]
        (decision,) = [row for row in timeline if row.get("command_id") == cid]
        self.assertEqual((decision["action"], decision["outcome"]), ("MANAGE", "APPROVED"))
        self.assertCountEqual([o["order_id"] for o in decision["orders"]], [o.order_id for o in orders])
