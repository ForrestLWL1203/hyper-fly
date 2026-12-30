import contextlib
import io
import json
import unittest
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

from fly.__main__ import main
from tests.support import ROOT, rows


class CLI(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / "ledger.sqlite")

    def cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*args, "--db", self.db])
        if ok:
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())
        self.assertNotEqual(code, 0)
        return err.getvalue()

    def test_roundtrip_and_do_not_overwrite(self):
        path = str(ROOT / "alo_cancel_stop.jsonl")
        self.cli("replay", path)
        self.assertIn("EXISTS", self.cli("replay", path, ok=False))
        self.assertEqual(D(self.cli("status")["account"]["equity"]), D("4992.19484"))
        self.assertEqual(self.cli("order", "open")["status"], "CANCELED")
        self.assertTrue(self.cli("verify")["verified"])

    def test_resume_uses_frozen_virtual_clock(self):
        first = Path(self.db + ".1")
        second = Path(self.db + ".2")
        lines = rows()
        first.write_text("\n".join(map(json.dumps, lines[:5])))
        second.write_text("\n".join(map(json.dumps, lines[5:])))
        self.cli("replay", str(first))
        self.cli("append", str(second))
        self.assertEqual(D(self.cli("status")["account"]["cash"]), D("4992.882"))
        self.assertTrue(self.cli("verify")["verified"])

    def test_control_config(self):
        self.cli("replay", str(ROOT / "risk_rejected.jsonl"))
        self.assertEqual(self.cli("control", "pause")["mode"], "PAUSED")
        error = self.cli("configure", '{"allow_multiple_resting_orders":false}', ok=False)
        self.assertIn("UNKNOWN_FIELD", error)
        status = self.cli("configure", '{"stale_ms":2500}')
        self.assertNotIn("allow_multiple_resting_orders", status["controls"])
        self.assertEqual(self.cli("control", "resume")["mode"], "RUNNING")
        self.assertEqual(self.cli("control", "flatten-stop")["mode"], "STOPPED")
        self.assertTrue(self.cli("verify")["verified"])

    def test_bad_input(self):
        path = Path(self.db + ".1")
        path.write_text('{"qty":1,"qty":2}')
        self.assertIn("DUPLICATE_FIELD", self.cli("replay", str(path), ok=False))
        self.assertFalse(Path(self.db).exists())

    def test_read_changes_since_last_observed_batch(self):
        result = self.cli("replay", str(ROOT / "ioc_partial_stop.jsonl"))
        activity = self.cli("events", "--after-batch", "11")
        self.assertEqual(activity["through_batch"], result["through_batch"])
        kinds = [item["kind"] for item in activity["events"]]
        self.assertIn("STOP_TRIGGERED", kinds)
        self.assertEqual(kinds.count("FILL"), 1)
        self.assertEqual(kinds[-1], "ROUND_CLOSED")
        self.assertEqual(self.cli("events", "--after-batch", "11"), activity)
