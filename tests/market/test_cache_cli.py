"""Offline collection through the CLI, with real cache and archive writers."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fly.market.__main__ import main
from fly.market.collector import collect
from .test_core import T, book


def candle(at):
    return [at, "50000", "50000", "50000", "50000", "0.01"]


class CacheCLITests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "market.sqlite"
        self.now = T

        async def live(emit):
            emit("hl", "context", self.now, {"mark": "50000"})
            emit("hl", "book", self.now, book()["payload"])

        async def history(emit):
            rows = [candle(T - 120000), candle(T - 60000)]
            emit("hl", "seed", None, dict(interval="1m", rows=rows))
            emit("binance", "seed", None, dict(interval="1h", rows=[candle(T - 3600000)]))

        async def brief(target, *, duration, **kwargs):
            self.assertEqual(duration, 1)
            return await collect(target, duration=0.005, **kwargs)

        self.enterContext(patch.dict("sys.modules", websockets=SimpleNamespace(__version__="16.0")))
        self.enterContext(patch("fly.market.collector.collect", brief))
        self.enterContext(patch("fly.market.collector.wall_ms", lambda: self.now))
        self.enterContext(patch("fly.market.collector.live.run", live))
        self.enterContext(patch("fly.market.collector.history.maintain", history))
        self.enterContext(patch("fly.market.sources.funding.Funding.run"))

    def cli(self, cmd, *args, error=None):
        argv = [cmd, "--db", str(self.db), *map(str, args)]
        if cmd == "collect":
            argv.extend(["--duration", "1"])
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(argv)
        if error:
            self.assertEqual(code, 1)
            self.assertIn(error, err.getvalue())
            self.assertEqual(out.getvalue(), "")
        else:
            self.assertEqual(code, 0, err.getvalue())
            return json.loads(out.getvalue())

    def test_default_cache_reuses_cursor_retention_and_bars_on_restart(self):
        settings = self.root / "retention.json"
        settings.write_text('{"snapshot_seconds":3601}', encoding="utf-8")
        self.cli("collect", "--retention", settings, error="INVALID_SNAPSHOT_INTERVAL")
        self.assertFalse(self.db.exists())
        settings.write_text('{"minute_days":2,"snapshot_seconds":5}', encoding="utf-8")
        first = self.cli("collect", "--retention", settings)
        self.assertEqual(first["storage"], "cache")
        self.assertEqual(first["retention"]["minute_days"], 2)
        self.assertEqual(first["retention"]["snapshot_seconds"], 5)
        self.now += 60000
        second = self.cli("collect", "--no-history")
        self.assertEqual(second["session_start_cursor"], first["through_cursor"])
        self.assertGreater(second["through_cursor"], first["through_cursor"])
        self.assertEqual(second["retention"], first["retention"])
        self.assertEqual(self.cli("bars", "--limit", 1), [candle(T - 60000)])
        hourly = self.cli("bars", "--venue", "binance", "--interval", "1h")
        self.assertEqual(hourly, [candle(T - 3600000)])
        self.cli("bars", "--limit", 0, error="INVALID_BAR_LIMIT")
        self.assertFalse(self.cli("verify")["full_replay"])

    def test_cache_forbids_execution_and_historical_snapshots(self):
        self.cli("collect")
        snapshot = self.cli("snapshot", "--compact")
        self.assertEqual(snapshot["source"], "cached_observation")
        self.assertFalse(snapshot["execution"]["executable"])
        paper = self.root / "ledger.sqlite"
        script = Path(__file__).with_name("scenarios") / "paper.jsonl"
        self.cli("paper", script, "--paper-db", paper, error="FULL_ARCHIVE_REQUIRED")
        self.assertFalse(paper.exists())
        self.cli("quote", "BUY", "0.01", error="FULL_ARCHIVE_REQUIRED")
        for option, value in (("--through", 1), ("--as-of", T)):
            self.cli("snapshot", option, value, error="HISTORICAL_SNAPSHOT_REQUIRES_ARCHIVE")

    def test_explicit_archive_allows_full_replay_and_quote(self):
        self.cli("collect", "--max-mb", 1, error="SIZE_LIMIT_REQUIRES_EXPLICIT_ARCHIVE")
        self.assertFalse(self.db.exists())
        result = self.cli("collect", "--archive", "--max-mb", 1)
        self.assertEqual(self.cli("verify")["archive_hash"], result["archive_hash"])
        self.assertEqual(self.cli("snapshot", "--through", 1)["through_cursor"], 1)
        self.assertEqual(self.cli("quote", "BUY", "0.01")["average_px"], "50001.000000")
        self.cli("bars", error="BARS_REQUIRE_MARKET_CACHE")
        self.cli("collect", error="NOT_A_MARKET_CACHE")
        self.assertEqual(self.cli("verify")["archive_hash"], result["archive_hash"])
