"""Model-shaped HTTP responses through real v2 snapshots, the gate, and paper execution."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime
from decimal import Decimal as D
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fly.decision.context import Texts
from fly.decision.limits import Limits
from fly.decision.recorder import Recorder
from fly.market.model import Policy, digest
from fly.market.paper import simulate
from fly.models.__main__ import main
from fly.models.adapters import parse
from fly.models.budget import Budget
from fly.models.catalog import DEFAULT, KEYS, load
from fly.models.gateway import call, preview
from fly.store import Store
from fly.wake import WakePolicy
from tests.market.test_paper import SCRIPT, book, mark, stream
from tests.market.test_wake import clock
from tests.test_model_adapters import OPEN, WAIT, reply


def utc(text):
    return int(datetime.fromisoformat(text + "+00:00").timestamp() * 1000)


def scenario(root, label, choice=None):
    command = dict(kind="Reply", offset_ms=10, delay_ms=20)
    if choice is not None:
        command["choice"] = choice
    else:
        command["reply"] = dict(WAIT, id="$snapshot")
    path = root / (label + ".jsonl")
    path.write_text(SCRIPT.read_text().splitlines()[0] + "\n" + json.dumps(command) + "\n")
    db = root / (label + ".sqlite")
    frames = []
    out = simulate(
        stream(mark(0), book(0), clock(500)),
        path,
        db,
        policy=Policy(),
        recorder=Recorder(lambda f, r: frames.append(r), texts=Texts.read(trader="proactive")),
        wake_policy=WakePolicy(default_minutes=7),
    )
    with Store(db, readonly=True) as ledger:
        assert ledger.verify()
        return frames[0], out["decisions"][0], ledger.state


class CatalogTests(unittest.TestCase):
    def test_deepseek_metering_includes_failed_attempts(self):
        profile = load()[1]["deepseek"]
        with tempfile.TemporaryDirectory() as folder, Budget(Path(folder) / "history.sqlite") as ledger:
            for hour, status in (("00:30", "CANDIDATE"), ("02:30", "INVALID_REPLY")):
                now = utc("2026-12-28T" + hour)
                prices = profile.prices(now)
                # A malformed decision is still billable when the provider reports usage.
                usage = reply("deepseek")["usage"]
                _, parsed = parse("deepseek", {"usage": usage})
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed["input_tokens"] + parsed["output_tokens"], usage["total_tokens"])
                rid = "sample." + str(now)
                ledger.reserve(
                    rid,
                    now,
                    provider="deepseek",
                    model=profile.model,
                    thinking=profile.thinking,
                    currency=profile.currency,
                    daily_limit="1",
                    input_tokens=parsed["input_tokens"],
                    context_tokens=profile.context_tokens,
                    output_tokens=profile.output_tokens,
                    min_output_tokens=profile.min_output_tokens,
                    input_price=prices.input,
                    output_price=prices.output,
                    cached_price=prices.cached,
                )
                ledger.settle(rid, usage=parsed, status=status, latency_ms=100)
            total = ledger.summary()["days"]["2026-12-28"]["CNY"]
            self.assertEqual(total["requests"], 2)
            self.assertEqual((total["input_tokens"], total["output_tokens"]), (1960, 1100))
            self.assertEqual((total["cache_hit_tokens"], total["reasoning_tokens"]), (300, 840))
            # One off-peak and one peak call, each with 830 uncached, 150 cached, 550 output.
            self.assertEqual(total["usage_cost"], "0.009099")
            self.assertEqual(total["unknown_cost"], "0")

    def test_prices_and_cutovers(self):
        selected, profiles = load()
        self.assertEqual(selected, "deepseek")
        p = profiles[selected]
        # Tuesday UTC, the Beijing morning peak runs from 01:00 to 04:00.
        for hour, price in (
            ("00:50", "1"),
            ("00:59:59", "2"),
            ("01:00", "2"),
            ("04:00", "1"),
            ("06:00", "2"),
            ("10:00", "1"),
        ):
            self.assertEqual(p.prices(utc("2026-12-29T" + hour)).input, price)
        self.assertEqual(p.prices(utc("2026-12-26T01:00")).input, "1")
        self.assertEqual(profiles["gemini"].prices(utc("2026-12-28T02:00")).output, "3.75")
        self.assertEqual(profiles["gemini"].prices(utc("2027-01-01T02:00")).output, "7.50")

    def test_profile_rejects_untrusted_fields_and_inconsistent_prices(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "costs.toml"
            template = DEFAULT.read_text()
            for before, after in (
                ("[deepseek]", '[deepseek]\napi_key = "secret"'),
                ("[gpt]", '[gpt]\nendpoint = "http://example.org"'),
                ('"deepseek-flash"', '"../other"'),
                ('"low"', '"invalid"'),
                ('cached = "0.04"', 'cached = "4"'),
                ('output = "8"', "output = 8"),
                ("new_rates =", "extra ="),
                ("min_output_tokens = 2048", "min_output_tokens = true"),
            ):
                cfg.write_text(template.replace(before, after))
                with self.subTest(field=before), self.assertRaises(ValueError):
                    load(cfg)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.frame, _, _ = scenario(self.root, "initial")
        self.slot = self.root / "frame.json"
        self.slot.write_text(json.dumps(self.frame))
        self.keys = {k: "private-only-" + k for k in KEYS.values()}
        self.enterContext(patch.dict(os.environ, self.keys))
        self.post = self.enterContext(patch("fly.models.transport.post"))
        self.enterContext(patch("fly.models.gateway.utc_ms", return_value=utc("2026-12-29T02:00")))
        self.profiles = load()[1]
        self.db = self.root / "fees.sqlite"

    def decide(self, provider="deepseek", *, frame=None, cap="0.20", db=None):
        with Budget(db or self.db) as ledger:
            return call(self.profiles[provider], frame or self.frame, ledger, daily_limit=cap)

    def fixture(self, decision=WAIT, provider="deepseek"):
        return reply(provider, dict(decision, id=self.frame["id"]))

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = main(list(map(str, args)))
        return rc, json.loads(stdout.getvalue()) if stdout.getvalue() else {}, stderr.getvalue()

    def test_four_shapes_reach_identical_paper_fill_and_real_default_timer(self):
        self.assertEqual(self.frame["default_minutes"], 7)
        self.assertEqual(self.frame["timeout_ms"], 30000)
        for provider, profile in self.profiles.items():
            for decision in (WAIT, dict(OPEN, limit_px="47999", qty="0.01")):
                with self.subTest(provider=provider, action=decision["action"]):
                    label = provider + decision["action"]
                    self.post.return_value = "OK", self.fixture(decision, provider)
                    result = self.decide(provider, db=self.root / (label + "-bill.sqlite"))
                    chosen, (_, _, body), key, timeout = self.post.call_args.args
                    self.assertEqual((chosen, key), (provider, self.keys[KEYS[provider]]))
                    self.assertGreater(timeout, 0)
                    self.assertNotIn(key, json.dumps(body))
                    if provider == "qwen":
                        self.assertEqual(body["max_completion_tokens"] + 10, result.receipt["limit"])
                    self.assertEqual(result.action, decision["action"])
                    self.assertNotIn("never-return-this", str(result.choice))
                    self.assertNotIn(decision["why"], repr(result))
                    frame, row, state = scenario(self.root, label, result.choice)
                    self.assertEqual(self.frame["id"], frame["id"])
                    self.assertEqual(
                        row["outcome"], "ACCEPTED" if decision["action"] == "WAIT" else "APPROVED"
                    )
                    self.assertEqual(row["command_id"], result.receipt["request_id"])
                    if decision["action"] == "OPEN":
                        self.assertEqual(state.account.qty, D("-0.01"))
                        self.assertEqual(state.plan.stop, D("48499"))
                    else:
                        self.assertEqual(row["next_min"], 7)
                        self.assertFalse(state.fills)
        self.assertEqual(self.post.call_count, 8)

    def test_gate_has_final_veto_even_after_well_formed_candidate(self):
        self.post.return_value = "OK", self.fixture(dict(OPEN, qty="0.00000001"))
        result = self.decide()
        self.assertEqual(result.action, "OPEN")
        _, decision, state = scenario(self.root, "veto", result.choice)
        self.assertEqual(decision["outcome"], "REJECTED")
        self.assertFalse(state.fills)

    def test_each_snapshot_charged_once_even_on_provider_change_or_restart(self):
        self.post.return_value = "OK", self.fixture()
        receipt = self.decide().receipt
        self.assertEqual(receipt["cost"], "0.006066")
        self.assertEqual(receipt["status"], "CANDIDATE")
        with self.assertRaisesRegex(ValueError, "DUPLICATE_REQUEST"):
            self.decide("qwen")
        self.post.assert_called_once()
        with Budget(self.db) as db:
            self.assertEqual(receipt, db.receipt(receipt["request_id"]))

    def test_malformed_or_stale_response_is_never_an_authorized_wait(self):
        good = self.fixture()
        for i, (status, data) in enumerate(
            (
                ("EMPTY", dict(good, choices=[dict(message=dict(content=""), finish_reason="stop")])),
                ("TRUNCATED", dict(good, choices=[dict(good["choices"][0], finish_reason="length")])),
                ("INVALID_USAGE", dict(good, usage={})),
                ("INVALID_RESPONSE", dict(good, choices=[])),
                ("REPLY_ID_MISMATCH", reply("deepseek")),
                ("NOT_ALLOWED", self.fixture(dict(WAIT, action="CLOSE"))),
                ("INVALID_REPLY", self.fixture(dict(WAIT, extra="must-never-log"))),
            )
        ):
            self.post.return_value = "OK", data
            result = self.decide(db=self.root / f"error{i}.sqlite")
            self.assertEqual(result.receipt["status"], status)
            self.assertIsNone(result.action)
            self.assertIsNone(result.choice)
            self.assertEqual(result.receipt["unknown"], status == "INVALID_USAGE")
            self.assertEqual(
                result.receipt["cost"],
                result.receipt["maximum"] if status == "INVALID_USAGE" else "0.006066",
            )

    def test_empty_diagnostics_only_record_the_content_shape(self):
        for message, code in (
            ({}, "EMPTY_MISSING_CONTENT"),
            (dict(content=None), "EMPTY_NULL"),
            (dict(content=""), "EMPTY_STRING"),
            (dict(content="   "), "EMPTY_SPACES"),
            (dict(content=" \n\t"), "EMPTY_WHITESPACE"),
        ):
            with self.subTest(code=code), patch("fly.models.gateway.diagnostics.emit") as emit:
                data = self.fixture()
                data["choices"][0]["message"] = dict(message, reasoning_content="never-return-this")
                data["usage"]["completion_tokens_details"]["reasoning_tokens"] = 550
                self.post.return_value = "OK", data
                result = self.decide(db=self.root / f"{code}.sqlite")
                self.assertEqual(result.receipt["status"], "EMPTY")
                self.assertEqual(result.receipt["usage"]["reasoning_tokens"], 550)
                self.assertIsNone(result.choice)
                self.assertIsNone(result.action)
                self.assertEqual(emit.call_args.kwargs["code"], code)
                self.assertNotIn("never-return-this", str(emit.call_args_list))

    def test_provider_id_errors_carry_no_choice_and_allow_one_new_cut(self):
        for i, (status, obj) in enumerate((
            ("REPLY_NOT_OBJECT", [WAIT]),
            ("REPLY_ID_MISSING", {"action": "WAIT"}),
            ("REPLY_ID_INVALID", dict(OPEN, id=123)),
            ("REPLY_ID_INVALID", dict(OPEN, id=" " + self.frame["id"])),
            ("REPLY_ID_MISMATCH", OPEN),
            ("INVALID_REPLY", dict(OPEN, id=self.keys["GEMINI_API_KEY"])),
        )):
            with self.subTest(status=status):
                self.post.return_value = "OK", reply("deepseek", obj)
                result = self.decide(db=self.root / f"bad-id-{i}.sqlite")
                self.assertEqual(result.receipt["status"], status)
                self.assertFalse(result.receipt["unknown"])
                self.assertIsNone(result.choice)
                self.assertIsNone(result.action)
                self.assertEqual(Limits().retry_at(status, now=10, attempt=0),
                                 None if status == "INVALID_REPLY" else 1010)
                self.assertIsNone(Limits().retry_at(status, now=20, attempt=1))
                self.assertIsNone(Limits(max_retries=0).retry_at(status, now=10, attempt=0))

    def test_safe_format_failures_keep_usage_and_only_schedule_two_fast_retries(self):
        syntax = self.fixture()
        syntax["choices"][0]["message"]["content"] = "{"
        no_review = dict(WAIT)
        del no_review["review"]
        for status, data in (
            ("NOT_JSON", syntax),
            ("MISSING_TEXT", self.fixture(no_review)),
            ("INVALID_NEXT_MIN", self.fixture(dict(WAIT, next_min=1))),
            ("MISSING_PLAN_STATE", self.fixture()),
        ):
            with self.subTest(status=status):
                self.post.return_value = "OK", data
                frame = dict(self.frame, held=status == "MISSING_PLAN_STATE")
                result = self.decide(frame=frame, db=self.root / f"{status}.sqlite")
                self.assertIsNone(result.action)
                self.assertIsNone(result.choice)
                self.assertEqual(result.receipt["cost"], "0.006066")
                reason = result.receipt["status"]
                self.assertEqual(reason, status)
                self.assertEqual(
                    [Limits().retry_at(reason, now=100, attempt=i) for i in range(3)],
                    [1100, 2100, None],
                )
        self.assertEqual(self.post.call_count, 4)

    def test_optional_review_metadata_retains_safe_retry_and_secret_checks(self):
        bad = dict(WAIT, style_use="APPLIED")
        del bad["review"]
        for i, (fields, status) in enumerate(
            (
                (bad, "MISSING_TEXT"),
                (dict(bad, style_use="not-an-enum"), "INVALID_REPLY"),
                (dict(WAIT, style_use=self.keys["GEMINI_API_KEY"]), "INVALID_REPLY"),
                (dict(WAIT, style_use="APPLIED"), "CANDIDATE"),
            )
        ):
            self.post.return_value = "OK", self.fixture(fields)
            result = self.decide(db=self.root / f"style{i}.sqlite")
            self.assertEqual(result.receipt["status"], status)
            self.assertEqual(result.choice is None, status != "CANDIDATE")

    def test_early_format_errors_cannot_mask_unsafe_or_unverified_replies(self):
        key = self.keys["GEMINI_API_KEY"]
        bad = dict(WAIT, next_min=1)
        escaped = self.fixture(dict(bad, why=key))
        message = escaped["choices"][0]["message"]
        message["content"] = message["content"].replace(key, r"\u0070" + key[1:])
        malformed = self.fixture()
        malformed["choices"][0]["message"]["content"] = '{"action":"CLOSE",'
        for i, data in enumerate(
            (
                escaped,
                malformed,
                self.fixture(dict(bad, why="password=private")),
                self.fixture(dict(bad, why={"hidden": 1})),
                self.fixture(dict(bad, action="CLOSE")),
                self.fixture(dict(bad, extra=True)),
                self.fixture(dict(bad, watch=[{}])),
                self.fixture(dict(OPEN, why="")),
                dict(self.fixture(bad), usage={}),
            )
        ):
            with self.subTest(case=i):
                self.post.return_value = "OK", data
                result = self.decide(db=self.root / f"unsafe{i}.sqlite")
                self.assertIsNone(result.choice)
                self.assertIsNone(result.action)
                self.assertNotIn(key, repr(result))
                self.assertIsNone(Limits().retry_at(result.receipt["status"], now=100, attempt=0))

    def test_echoed_secret_is_not_delivered_to_paper_gate_even_if_escaped(self):
        key = self.keys["GEMINI_API_KEY"]
        data = self.fixture(dict(WAIT, review=key))
        message = data["choices"][0]["message"]
        message["content"] = message["content"].replace(key, r"\u0070" + key[1:])
        self.assertNotIn(key, message["content"])
        self.post.return_value = "OK", data
        result = self.decide()
        self.assertIsNone(result.choice)
        self.assertEqual(result.receipt["status"], "INVALID_REPLY")
        self.assertEqual(result.receipt["cost"], "0.006066")
        self.assertNotIn(key.encode(), self.db.read_bytes())

    def test_insufficient_balance_receipt_survives_gateway_without_action_or_quick_retry(self):
        self.post.return_value = "INSUFFICIENT_BALANCE", None
        result = self.decide()
        self.assertEqual(result.receipt["status"], "INSUFFICIENT_BALANCE")
        self.assertTrue(result.receipt["unknown"])
        self.assertIsNone(result.choice)
        self.assertIsNone(result.action)
        self.assertIsNone(Limits().retry_at(result.receipt["status"], now=100, attempt=0))
        with Budget(self.db) as ledger:
            self.assertEqual(ledger.receipt(result.receipt["request_id"]), result.receipt)

    def test_no_usage_timeout_interrupt_and_real_overrun(self):
        self.post.return_value = "REPLY_TIMEOUT", None
        r = self.decide()
        self.assertTrue(r.receipt["unknown"])
        self.assertEqual(r.receipt["cost"], r.receipt["maximum"])
        self.assertIsNone(r.choice)
        self.post.side_effect = KeyboardInterrupt
        path = self.root / "abort.sqlite"
        with self.assertRaises(KeyboardInterrupt):
            self.decide(db=path)
        with Budget(path) as ledger:
            self.assertEqual(ledger.receipt(r.receipt["request_id"])["status"], "INTERRUPTED")
        self.post.side_effect = None
        data = self.fixture()
        data["usage"].update(completion_tokens=100000, total_tokens=100980)
        self.post.return_value = "OK", data
        r = self.decide(db=self.root / "over.sqlite")
        self.assertTrue(r.receipt["overrun"])
        self.assertIsNone(r.choice)
        self.assertIsNone(r.action)

    def test_delay_checks_even_if_transport_succeeds_and_returns_a_bill(self):
        self.post.return_value = "OK", self.fixture(OPEN)
        for elapsed, status in ((5000, "EXPIRED"), (30000, "REPLY_TIMEOUT")):
            with patch("fly.models.gateway.monotonic_ns", side_effect=[0, 0, elapsed * 1000000]):
                r = self.decide(db=self.root / f"delay{elapsed}.sqlite")
            self.assertEqual(r.receipt["status"], status)
            self.assertEqual(r.receipt["cost"], "0.006066")
            self.assertIsNone(r.choice)

    def test_local_expiry_and_confirmed_pre_dispatch_cancellation_release_the_claim(self):
        with patch("fly.models.gateway.monotonic_ns", side_effect=[0, 30_000_000_000, 31_000_000_000]):
            expired = self.decide()
        self.post.assert_not_called()

        def cancelled():
            return False

        self.post.return_value = "NOT_SENT", None
        with Budget(self.root / "unsent.sqlite") as db:
            aborted = call(
                self.profiles["deepseek"], self.frame, db, daily_limit="0.20", cancelled=cancelled
            )
        self.assertIs(self.post.call_args.kwargs["cancelled"], cancelled)
        for result in (expired, aborted):
            self.assertEqual(result.receipt["status"], "NOT_SENT")
            self.assertEqual(result.receipt["cost"], "0")
            self.assertFalse(result.receipt["unknown"])
            self.assertIsNone(result.choice)

    def test_dry_run_and_blocked_calls_never_use_network(self):
        profile = self.profiles["deepseek"]
        large = preview(profile, self.frame, "0.4")
        small = preview(profile, self.frame, "0.2")
        self.assertGreater(large["output_limit"], small["output_limit"])
        self.assertFalse(self.db.exists())
        r = self.decide(cap="0.0001")
        self.assertEqual(r.receipt["reason"], "BUDGET_EXHAUSTED")
        self.assertIsNone(r.choice)
        for field, value in (
            ("schema", "decision.1"),
            ("blocked", "INPUT_LIMIT"),
            ("message_hash", "changed"),
            ("held", 1),
        ):
            with self.assertRaises(ValueError):
                self.decide(frame=dict(self.frame, **{field: value}))
        frame = deepcopy(self.frame)
        frame["messages"][2]["content"] += self.keys["OPENAI_API_KEY"]
        frame["message_hash"] = digest(frame["messages"])
        with self.assertRaisesRegex(ValueError, "SENSITIVE_MESSAGE"):
            self.decide(frame=frame)
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "INVALID_KEY"):
                self.decide()
        self.post.assert_not_called()

    def test_cli_does_not_log_messages_or_expose_keys(self):
        rc, info, _ = self.cli("list")
        self.assertEqual(rc, 0)
        self.assertEqual(len(info["profiles"]), 4)
        args = ["probe", self.slot, "--db", self.db, "--daily-limit", "0.20", "--call-limit", "0.05"]
        rc, preview_info, _ = self.cli(*args)
        self.assertEqual((rc, preview_info["mode"]), (0, "PREVIEW_FRESH_DAY"))
        self.assertFalse(self.db.exists())
        self.post.assert_not_called()
        self.post.return_value = "OK", self.fixture()
        rc, result, err = self.cli(*args, "--send")
        self.assertEqual((rc, result["action"]), (0, "WAIT"))
        self.assertIn("--daily-limit is deprecated and ignored", err)
        self.assertIsNone(result["daily_limit"])
        self.assertEqual(result["limit"], preview_info["output_limit"])
        self.assertEqual(self.cli(*args, "--send")[0], 1)
        self.post.assert_called_once()
        _, receipt, _ = self.cli("receipt", result["request_id"], "--db", self.db)
        _, totals, _ = self.cli("summary", "--db", self.db)
        self.assertEqual(receipt["cost"], result["cost"])
        self.assertEqual(totals["days"]["2026-12-29"]["CNY"]["requests"], 1)
        trace = Path(str(self.db) + ".log.jsonl").read_text()
        self.assertIn("MODEL_RESULT", trace)
        lines = [json.loads(line) for line in trace.splitlines()]
        for name in ("DAILY_LIMIT_IGNORED", "MODEL_RESERVED", "MODEL_RESULT"):
            self.assertEqual(next(row["currency"] for row in lines if row["event"] == name), "CNY")
        evidence = (
            str((info, preview_info, result, receipt, totals, trace)).encode() + self.db.read_bytes()
        )
        for value in (*self.keys.values(), "never-return-this", "只回最短单行JSON", WAIT["why"]):
            self.assertNotIn(value.encode(), evidence)

    def test_probe_does_not_require_a_daily_limit(self):
        args = ["probe", self.slot, "--db", self.db, "--call-limit", "0.05"]
        rc, preview_info, err = self.cli(*args)
        self.assertEqual((rc, err, preview_info["daily_limit"]), (0, "", None))
        self.assertTrue(preview_info["allowed"])
        self.post.assert_not_called()
        self.post.return_value = "OK", self.fixture()
        rc, result, err = self.cli(*args, "--send")
        self.assertEqual((rc, err, result["action"]), (0, "", "WAIT"))
        self.assertIsNone(result["daily_limit"])
        self.assertEqual(result["limit"], preview_info["output_limit"])

    def test_send_cannot_be_abbreviated(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["probe", str(self.slot), "--se", "--daily-limit", "1"])
        self.post.assert_not_called()
