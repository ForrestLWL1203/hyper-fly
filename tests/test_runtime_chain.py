"""Run the complete paper path for each adapter. Only the HTTPS POST is replaced."""

from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.runtime.session import LiveSession
from fly.runtime.worker import Worker
from fly.store import Store
from tests.market.test_core import gap
from tests.market.test_paper import T, SCRIPT, book, mark, stream
from tests.test_decision_protocol import reply
from tests.test_model_adapters import reply as envelope


def respond(provider, endpoint, key, timeout, **options):
    body = endpoint[2]
    context = (
        body["contents"][0]["parts"][-1]["text"]
        if provider == "gemini"
        else body["messages"][-1]["content"]
    )
    snapshot = context.split()[0].removeprefix("id=")
    return "OK", envelope(provider, reply(0, "OPEN", id=snapshot)["reply"])


class RuntimeChainTests(unittest.TestCase):
    def test_all_profiles_reach_paper_execution_without_binance(self):
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        self.enterContext(patch("fly.models.gateway.utc_ms", return_value=T))
        self.enterContext(patch.dict(os.environ, {key: "runtime-test-token" for key in KEYS.values()}))
        for name, profile in load()[1].items():
            with self.subTest(provider=name), TemporaryDirectory() as folder:
                out = Path(folder)
                billing = out / "costs.sqlite"
                with (
                    Store(out / "paper.sqlite", compact=True) as store,
                    patch("fly.models.transport.post", side_effect=respond) as post,
                ):
                    worker = Worker(profile, billing, daily_limit="1")
                    session = LiveSession(store, worker, start_ms=T, payload=payload, model=name)
                    try:
                        for row in stream(gap(0, "all", venue="binance"), book(0), mark(0)):
                            session.add(row)
                        session.pulse(T + 1)
                    finally:
                        # Synchronize the test with the single response without sleeping.
                        worker.close()
                    session.pulse(T + 20)
                    session.pulse(T + 121)
                    session.close(T + 130)
                    post.assert_called_once()
                    self.assertTrue(store.verify())
                    with Budget(billing) as costs:
                        export(store, out, trader="proactive", costs=costs)
                    report = json.loads((out / "decisions.json").read_text())
                    (decision,) = report["decisions"]
                    self.assertEqual(decision["outcome"], "APPROVED", decision)
                    self.assertEqual(decision["provider"], name)
                    self.assertEqual(decision["action"], "OPEN")
                    self.assertEqual(decision["billing_status"], "CANDIDATE")
                    self.assertEqual(report["budget"]["billed"], 1)
                    self.assertEqual(store.state.account.qty, Decimal("0.01"))
                    self.assertEqual(store.state.fills[0]["px"], Decimal("48001"))
                    self.assertEqual(store.state.plan.stop, Decimal("47501"))
                    self.assertFalse(store.state.account.expenses)
                    for path in out.glob("*.json"):
                        text = path.read_text()
                        self.assertNotIn("runtime-test-token", text)
                        self.assertNotIn("never-return-this", text)
