"""Use synthetic terminal input and intercept every public HTTP subprocess."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import warnings

from fly.market.sources import wire
from fly.news.sources import http
from fly.runtime import __main__ as cli


class HiddenKeyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.out = self.root / "run"
        self.env = {"OPENAI_API_KEY": "other-placeholder"}
        self.enterContext(patch("os.environ", self.env))
        self.tty = self.enterContext(patch("sys.stdin", new_callable=StringIO))
        self.isatty = self.enterContext(patch.object(self.tty, "isatty", return_value=True))
        self.prompt = self.enterContext(patch("getpass.getpass", return_value="hidden-placeholder"))
        self.collect = self.enterContext(patch.object(cli, "collect", return_value={"rows": 0}))
        self.worker = self.enterContext(patch.object(cli, "Worker", return_value=cli.IdleWorker()))
        self.args = [
            "--ask-key",
            "--send",
            "--provider",
            "deepseek",
            "--init",
            str(cli.EXAMPLE),
            "--db",
            str(self.root / "costs.sqlite"),
            "--duration",
            "1",
            "--out",
            str(self.out),
        ]

    def invoke(self):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(self.args)
        for value in ("hidden-placeholder", "other-placeholder", "prior-placeholder"):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
            for file in self.root.rglob("*"):
                if file.is_file():
                    self.assertNotIn(value.encode(), file.read_bytes())
        return code, out.getvalue(), err.getvalue()

    def test_prompt_is_scoped_to_the_selected_provider(self):
        original = self.env.copy()
        seen = []

        async def feed(*args, **kwargs):
            seen.append(self.env.copy())
            return {"rows": 0}

        self.collect.side_effect = feed
        code, out, err = self.invoke()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["model"], "deepseek")
        self.prompt.assert_called_once()
        self.assertEqual(seen, [original | {"DEEPSEEK_API_KEY": "hidden-placeholder"}])
        self.assertEqual(self.env, original)

    def test_runtime_exception_restores_prior_key_without_logging_either_value(self):
        self.env["DEEPSEEK_API_KEY"] = "prior-placeholder"
        original = self.env.copy()
        self.collect.side_effect = OSError("hidden-placeholder")
        self.assertEqual(self.invoke(), (1, "", "runtime: IO_ERROR\n"))
        self.collect.assert_awaited_once()
        self.prompt.assert_called_once()
        self.assertEqual(self.env, original)

    def test_failed_preflight_removes_prompted_key(self):
        original = self.env.copy()
        self.prompt.return_value = "hidden-placeholder invalid"
        self.assertEqual(self.invoke(), (1, "", "runtime: MISSING_OR_INVALID_KEY\n"))
        self.assertEqual(self.env, original)
        self.worker.assert_not_called()

    def test_non_terminal_never_reads_piped_input_or_falls_back_to_existing_key(self):
        self.isatty.return_value = False
        self.env["DEEPSEEK_API_KEY"] = "prior-placeholder"
        self.tty.write("hidden-placeholder\n")
        self.tty.seek(0)
        self.assertEqual(self.invoke(), (1, "", "runtime: HIDDEN_TERMINAL_REQUIRED\n"))
        self.assertEqual(self.tty.tell(), 0)
        self.prompt.assert_not_called()
        self.worker.assert_not_called()
        self.assertFalse(self.out.exists())

    def test_getpass_warning_prevents_echo_fallback(self):
        def unsafe(prompt):
            warnings.warn("echo would be enabled", cli.getpass.GetPassWarning)
            self.fail("fallback to echoed input reached")

        self.prompt.side_effect = unsafe
        self.assertEqual(self.invoke(), (1, "", "runtime: HIDDEN_TERMINAL_REQUIRED\n"))
        self.prompt.assert_called_once()
        self.assertNotIn("DEEPSEEK_API_KEY", self.env)
        self.worker.assert_not_called()

    def test_local_run_cannot_request_a_key(self):
        self.args.remove("--send")
        self.assertEqual(self.invoke(), (1, "", "runtime: SEND_REQUIRES_INIT_AND_PROVIDER\n"))
        self.prompt.assert_not_called()
        self.worker.assert_not_called()


class PublicDataTests(unittest.TestCase):
    def test_market_and_news_curl_never_inherit_model_keys(self):
        fake_keys = {
            "DEEPSEEK_API_KEY": "offline-ds",
            "DASHSCOPE_API_KEY": "offline-qwen",
            "OPENAI_API_KEY": "offline-gpt",
            "GEMINI_API_KEY": "offline-gemini",
        }
        public = {"PATH": "/offline", "LANG": "en_US.UTF-8"}
        parent = public | fake_keys

        def curl(args, **kwargs):
            self.assertEqual(args[0], "curl")
            self.assertEqual(kwargs["env"], public)
            for value in fake_keys.values():
                self.assertNotIn(value, str(args))
            if "--dump-header" in args:
                headers = Path(args[args.index("--dump-header") + 1])
                headers.write_bytes(b"HTTP/1.1 200 OK\r\n\r\n")
                return CompletedProcess(args, 0, stdout=b"200")
            return CompletedProcess(args, 0, stdout=b"[]200")

        with patch("os.environ", parent), patch("subprocess.run", side_effect=curl) as run:
            self.assertEqual(
                wire.fetch("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"), []
            )
            self.assertEqual(
                wire.fetch(
                    "https://api.hyperliquid.xyz/info",
                    dict(type="fundingHistory", coin="BTC", startTime=1),
                ),
                [],
            )
            self.assertEqual(http.get("https://www.bls.gov/").status, 200)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(parent, public | fake_keys)
