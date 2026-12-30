"""Style usage is optional review evidence, never a trading instruction."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.decision.context import Texts
from fly.decision.recorder import Recorder
from fly.decision.wire import decode
from fly.replay import load_json
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream
from tests.test_decision_wire import BASE, CANCEL, HELD, ITEM, LEG, OPEN, WAIT, choice
from tests.test_runtime_session import Controlled


class StyleUseTests(unittest.TestCase):
    def test_all_actions_allow_omission_and_exact_reports(self):
        for trader in ("baseline", "proactive"):
            prompt = Texts.read(trader=trader).system
            for token in ("可选style_use", "APPLIED", "SKIPPED", "NA", "why"):
                self.assertIn(token, prompt)
        trades = [
            dict(BASE, action=action, ttl_ms=2000, plan_state="valid", **LEG)
            for action in ("REDUCE", "CLOSE", "ADD")
        ]
        for row in [WAIT, CANCEL, OPEN, *trades]:
            item = HELD if "plan_state" in row else ITEM
            self.assertEqual(decode(choice(row), item), row)
            for value in ("APPLIED", "SKIPPED", "NA"):
                reply = dict(row, style_use=value)
                self.assertEqual(decode(choice(reply), item), reply)

    def test_invalid_report_is_discarded_without_relaxing_action_validation(self):
        for value in ("applied", "APPLIED ", "<|system|>", 1, True, None, ["NA"], {"action": "ADD"}):
            with self.subTest(value=value):
                self.assertEqual(decode(choice(dict(OPEN, style_use=value)), ITEM), OPEN)
        for bad in (
            dict(OPEN, style_hash="fake"),
            dict(OPEN, plan=dict(OPEN["plan"], style_use="NA")),
            dict(OPEN, legs=[dict(LEG, style_use="NA")]),
        ):
            with self.assertRaisesRegex(ValueError, "^INVALID_FIELDS$"):
                decode(choice(dict(bad, style_use="APPLIED")), ITEM)
        with self.assertRaisesRegex(ValueError, "^MISSING_TEXT$"):
            decode(choice(dict(WAIT, why="", style_use="APPLIED")), ITEM)

    def test_ledger_retains_reports_without_repeating_or_executing_them(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        worker = Controlled(db)
        payload = load_json(SCRIPT.read_text().splitlines()[0])["payload"] | dict(execution_version=2)
        actor = LiveSession(db, worker, start_ms=T, payload=payload)
        for at, action, value in (
            (0, "OPEN", "APPLIED"),
            (300, "WAIT", "SKIPPED"),
            (600, "CLOSE", {"action": "ADD"}),
        ):
            if at:
                actor.alarm = (T + at, "RECOVERY")
            for row in stream(mark(at), book(at)):
                actor.add(row)
            actor.pulse(T + at + 1)
            self.assertTrue(worker.busy)
            self.assertNotIn("style_use", worker.requests[-1]["messages"][-1]["content"])
            worker.answer(action, style_use=value, held=at > 0)
            actor.pulse(T + at + 10)
            actor.pulse(T + at + 111)
            saved = db.decision_checkpoint()["recorder"]
            restored = Recorder(None, session=saved["session"])
            restored.restore(saved)
            self.assertEqual(restored.to_dict(), saved)
            self.assertNotIn("style_use", str(saved))
        actor.close(T + 850)
        self.assertTrue(db.verify())
        rows = [log["result"] for _, log in db.decision_log() if "result" in log]
        self.assertEqual([r["outcome"] for r in rows], ["APPROVED", "ACCEPTED", "APPROVED"])
        self.assertEqual([r["notes"].get("style_use") for r in rows], ["APPLIED", "SKIPPED", None])
        commands = [
            event.payload for group in db.history() for event in group if event.kind == "Command"
        ]
        self.assertEqual([c["action"] for c in commands], ["OPEN", "WAIT", "CLOSE"])
        self.assertTrue(all("style_use" not in c for c in commands))
        self.assertEqual(len(db.state.fills), 2)
        self.assertEqual(db.state.account.qty, 0)
