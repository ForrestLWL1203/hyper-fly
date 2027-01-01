"""Exercise projection against real paper sessions, with offline market and model fixtures."""

import asyncio
from base64 import b64encode
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import zlib

from fly.dashboard import mapper
from fly.dashboard.board import Board
from fly.dashboard.decision_index import DecisionIndex, _Row
from fly.dashboard.decisions import _display_result, _record, _usage_totals, collect
from fly.decision.recorder import Recorder
from fly.models.budget import Budget
from fly.models.catalog import KEYS, load
from fly.review import history
from fly.runtime import paired
from fly.runtime.log_archive import _envelope, expand_record
from fly.store import Store, _digest, _json, _pack, _unpack
from tests.market.test_paper import gap, stream
from tests.test_model_adapters import reply
from tests.test_model_budget import bill, claim
from tests.test_review_prompt import PRIOR
from tests.test_review_window import NOON
from tests.test_runtime_paired import T, FAST, SLOW, feed, local, recover, wait


class DecisionFeedTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "pair"
        self.index = DecisionIndex()

    def refresh(self, strategy=FAST):
        out = self.root / strategy
        uri = (out / "paper.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            cp = _unpack(db.execute("SELECT payload FROM decision_state").fetchone()[0])
            self.index.refresh(db, cp, out)
            self.assertFalse(db.total_changes)
        return self.index.page()

    def read(self, strategy):
        out = self.root / strategy
        with Store(out / "paper.sqlite", readonly=True) as store:
            data = collect(store, store.decision_checkpoint(), out)
            self.assertFalse(store.db.total_changes)
            return json.loads(json.dumps(data, allow_nan=False))

    def test_rejected_field_is_persistent_and_visible_without_guessing_historical_actions(self):
        issue = "OPEN:extra:plan.take_profit.qty"
        message = "多余字段 OPEN.plan.take_profit.qty"
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            for actor in (left, right):
                actor.worker.answer(error="REPLY_FIELDS")
            right.worker.ready = replace(right.worker.ready, field_issue=issue)
            pair.pulse(T + 10)
            pair.pulse(T + 11)
            self.assertEqual(right.log["result"]["notes"], {"field_issue": issue})
            self.assertFalse(right.state.orders)
            memory = right.recorder.to_dict()
            restored = Recorder(None, session=right.recorder.session)
            restored.restore(memory)
            self.assertEqual(restored.to_dict(), memory)
            recover(pair, T + 200)
            self.assertIn(message, right.worker.requests[-1]["messages"][-1]["content"])
            self.assertNotIn(message, left.worker.requests[-1]["messages"][-1]["content"])
            wait(pair, T + 200)
            self.assertFalse(right.recorder.to_dict()["intercepted"])
            pair.close(T + 250)
        row, = self.refresh()["rows"][1:]
        self.assertFalse(row["success"])
        self.assertEqual(row["action"], "ERROR")
        detail = self.index.detail(row["id"])
        self.assertEqual(detail["reason"], message)
        self.assertIn("未提交交易指令", detail["result"])
        self.assertNotIn("field_issue", detail)
        legacy = self.read(FAST)["decisions"]
        failed, = [d for d in legacy if d["reason"] == message]
        self.assertEqual(failed["detail"], detail["result"])
        self.assertIn("指令字段多余或与动作不符", str(self.read(SLOW)["decisions"]))

    def test_empty_call_is_billed_but_only_its_retry_enters_history(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            self.refresh()
            version = self.index.version
            for actor in pair.sessions.values():
                actor.worker.answer(error="EMPTY")
            pair.pulse(T + 10)
            pair.pulse(T + 11)
            result = pair.sessions[FAST].log["result"]
            self.assertEqual(result["reason"], "EMPTY")
            cid = result["command_id"]
            self.assertEqual(self.refresh()["total"], 0)
            self.assertEqual(self.index.version, version)
            self.assertEqual(self.index.usage(T)["count"], 1)
            self.assertIsNone(self.index.link(cid))
            self.assertIsNone(self.index.detail(cid))
            self.assertIsNone(self.index.detail(cid[-12:]))
            # Let the engine retry on a fresh cut, without forcing a wake.
            retry, cause = actor.alarm
            self.assertEqual(cause, "RETRY")
            feed(pair, retry)
            wait(pair, retry)
            pair.close(retry + 50)
        for index in (self.index, DecisionIndex()):
            self.index = index
            page = self.refresh()
            self.assertEqual(page["counts"], dict(all=1, WAIT=1, REVIEW=0, trades=0, issues=0))
            self.assertTrue(page["rows"][0]["success"])
            self.assertNotEqual(page["rows"][0]["id"], cid)
            self.assertEqual(index.usage(T)["count"], 2)
        snapshot = self.read(FAST)
        self.assertEqual([r["action"] for r in snapshot["decisions"]], ["WAIT"])
        self.assertEqual(snapshot["usage"]["count"], 2)

    def test_incremental_seek_paging_and_rebuild(self):
        self.assertEqual(self.index.page()["total"], 0)
        self.assertEqual(self.index.usage(T)["count"], 0)
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            wait(pair, T)
            with patch("fly.dashboard.decision_index.expand_record", wraps=expand_record) as decode:
                self.assertEqual(self.refresh()["total"], 1)
                self.assertTrue(decode.called)
                version = self.index.version
                decode.reset_mock()
                self.refresh()
                self.assertEqual(self.index.version, version)
                self.assertFalse(decode.called)
                for i in range(1, 22):
                    now = T + i * 200
                    recover(pair, now)
                    wait(pair, now)
                self.assertEqual(self.refresh()["total"], 22)
                self.assertEqual(decode.call_count, 42)
            pair.close(T + 4500)
        first = self.refresh()
        self.assertEqual(len(first["rows"]), 20)
        self.assertEqual(first["counts"], dict(all=22, WAIT=22, REVIEW=0, trades=0, issues=0))
        self.assertEqual([r["at"] for r in self.index.page("WAIT", 2)["rows"]], [T + 200, T])
        self.assertEqual(self.index.page(since=T + 200, until=T + 400)["total"], 1)
        self.assertEqual(self.index.page(page=1000)["page"], 2)
        self.assertIsNone(self.index.detail("invalid"))
        self.index = DecisionIndex()
        self.assertEqual(self.refresh(), first)

    def test_plan_refresh_seeks_past_history_and_pages_need_no_sql(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.execute("CREATE TABLE batches (id INTEGER PRIMARY KEY, recv_ms INTEGER)")
        db.execute("INSERT INTO batches VALUES(1,?)", (T,))
        db.execute("CREATE TABLE decision_log (batch INTEGER PRIMARY KEY, payload TEXT, chain TEXT)")
        cp = dict(recorder=dict(session="s"), runtime=dict(binding={}, plan_clock={}))
        head = ""

        def append(i):
            nonlocal head
            key = f"{i:064x}"
            req = dict(request_id="d-" + key, model="mock",
                       frame=dict(session="s", snapshot_hash=key, held=False, config_version=1),
                       wake=dict(at_ms=T + i, purpose="PLAN", reasons=["SCHEDULED"]))
            reply = dict(result=dict(command_id=req["request_id"], snapshot_id=key,
                                     snapshot_ms=T + i, model="mock", action="WAIT", outcome="ACCEPTED"))
            for batch, item in ((2 * i - 1, req), (2 * i, reply)):
                raw = _json(item)
                head = _digest(_json([head, batch, raw]))
                body = raw
                if batch == 1:
                    body = _envelope(item, raw, b64encode(zlib.compress(raw.encode())).decode())
                db.execute("INSERT INTO decision_log VALUES(?,?,?)", (batch, body, head))
            return _json(req)

        first = append(1)
        with patch("json.loads", wraps=json.loads) as decode:
            self.index.refresh(db, cp, self.root)
            self.assertEqual(sum(call.args[0] == first for call in decode.call_args_list), 1)
        old = self.index.page()["rows"][0]["id"]
        for i in range(2, 1001):
            append(i)
        self.index.refresh(db, cp, self.root)
        append(1001)
        db.execute("PRAGMA query_only=ON")
        statements = []
        db.set_trace_callback(statements.append)
        db.set_progress_handler(lambda: 1, 1000)
        try:
            with patch("fly.dashboard.decision_index.expand_record", wraps=expand_record) as decode:
                self.index.refresh(db, cp, self.root)
                self.index.refresh(db, cp, self.root)
                self.assertEqual(decode.call_count, 2)
            selects = [s for s in statements if "FROM decision_log" in s]
            self.assertTrue(selects)
            for sql in selects:
                plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql))
                self.assertIn("SEARCH decision_log USING INTEGER PRIMARY KEY", plan)
                self.assertNotIn("TEMP B-TREE", plan)
            statements.clear()
            self.assertEqual(self.index.page("PLAN", 5)["rows"][-1]["at"], T + 902)
            self.assertEqual(self.index.usage(T)["count"], 1001)
            self.assertEqual(self.index.detail(self.index.link(old))["id"], old)
            self.assertFalse(statements)
        finally:
            db.set_progress_handler(None, 0)
            db.set_trace_callback(None)

    def test_hold_is_bound_to_the_short_plan_and_flat_wait_has_no_side(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            left.worker.answer()
            right.worker.answer(
                "OPEN",
                direction="SHORT",
                leverage=3,
                qty="0.03",
                style_use="APPLIED",
                limit_px="47990",
                plan=dict(stop_mark_px="48500"),
            )
            pair.pulse(T + 10)
            pair.pulse(T + 111)
            # Only the filled side is immediately asked to manage its new position.
            right.worker.answer(held=True, style_use="APPLIED")
            pair.pulse(T + 120)
            pair.pulse(T + 121)
            recover(pair, T + 400)
            left.worker.answer()
            right.worker.answer("CLOSE", qty="0.03", held=True, limit_px="48005", style_use="APPLIED")
            pair.pulse(T + 410)
            pair.pulse(T + 511)
            recover(pair, T + 600)
            wait(pair, T + 600)
            pair.close(T + 630)
        flat, closed, held, opened = self.refresh()["rows"]
        self.assertTrue(all(r["success"] for r in (flat, closed, held, opened)))
        self.assertEqual(held["action"], "HOLD")
        self.assertEqual(held["trigger"], "首仓执行结束")
        self.assertEqual([flat, held], self.index.page("WAIT")["rows"])
        for key in ("side", "symbol", "leverage"):
            self.assertIsNone(flat[key])
            self.assertIsNotNone(held[key])
            self.assertEqual(held[key], opened[key])
        self.assertEqual(held["side"], "SHORT")
        self.assertEqual([r["leverage"] for r in (closed, held, opened)], ["3", "3", "3"])
        self.assertEqual(self.index.detail(held["id"])["positionId"], opened["id"])

    def _unbilled_rejection(self, reason, **fields):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.execute("CREATE TABLE batches (id INTEGER PRIMARY KEY, recv_ms INTEGER)")
        db.execute("INSERT INTO batches VALUES(1,?)", (T,))
        db.execute("CREATE TABLE decision_log (batch INTEGER PRIMARY KEY, payload TEXT, chain TEXT)")
        db.execute("CREATE TABLE events (batch INTEGER, kind TEXT, payload BLOB)")
        key, cid = "a" * 64, "d-" + "a" * 64
        frame = dict(held=False, config_version=1, session="s", snapshot_hash=key)
        request = dict(
            request_id=cid, frame=frame, model="deepseek", wake=dict(at_ms=T, reasons=["STARTUP"])
        )
        result = dict(
            command_id=cid,
            snapshot_id=key,
            snapshot_ms=T,
            model="deepseek",
            outcome="REJECTED",
            reason=reason,
            billing_status="NO_RECEIPT",
            **fields,
        )
        chain = ""
        for n, raw in enumerate((_json(request), _json(dict(result=result))), 1):
            chain = _digest(_json([chain, n, raw]))
            db.execute("INSERT INTO decision_log VALUES(?,?,?)", (n, raw, chain))
        db.execute("PRAGMA query_only=ON")
        return db, cid

    def test_late_billing_and_review_failures_without_a_new_paper_commit(self):
        db, cid = self._unbilled_rejection("REPLY_TIMEOUT")
        rid = "review-" + "b" * 64
        with Budget(self.root / "costs.sqlite") as costs:
            cp = dict(recorder=dict(session="s"), runtime=dict(binding=dict(budget_id=costs.identity)))
            self.index.refresh(db, cp, self.root)
            self.assertEqual(self.index.usage(T)["monthTokens"], 0)
            claim(costs, cid, now=T, daily_limit="1")
            self.index.refresh(db, cp, self.root)
            self.assertEqual(self.index.usage(T)["monthTokens"], 0)
            with history._write(self.root) as aux:
                aux.execute("INSERT INTO attempts_v1 VALUES(?,?,?,?)", ("s", T + 1, rid, T + 1))
            claim(costs, rid, now=T + 1, daily_limit="1")
            self.index.refresh(db, cp, self.root)
            self.assertEqual(self.index.page("REVIEW")["total"], 0)
            bill(costs, rid, status="TRUNCATED")
            self.index.refresh(db, cp, self.root)
            self.assertEqual(self.index.page("issues")["total"], 2)
            self.assertEqual(self.index.detail(rid)["result"], "模型回复不完整")
            partial = dict(count=1, reviews=1, monthTokens=1500, projected=None)
            self.assertEqual(self.index.usage(T + 2), partial)
            self.index = DecisionIndex()
            self.index.refresh(db, cp, self.root)
            self.assertEqual(self.index.usage(T + 2), partial)
            bill(costs, cid)
            self.index.refresh(db, cp, self.root)
            self.assertFalse(self.index.detail(cid)["success"])
            self.assertEqual(self.index.usage(T + 2), dict(count=1, reviews=1, monthTokens=3000, projected=None))
            with patch("fly.dashboard.decision_index._costs", side_effect=AssertionError):
                self.index.refresh(db, cp, self.root)

    def test_decisions_distinguish_requested_order_from_execution(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            pending = self.read(FAST)
            self.assertEqual(self.refresh()["total"], 0)
            self.assertEqual(pending["usage"]["count"], 0)
            self.assertEqual(pending["decisions"][0]["outcome"], "思考中")
            self.assertEqual(pending["decisions"][0]["action"], "PENDING")
            for actor in (left, right):
                actor.worker.answer(
                    "OPEN",
                    qty="0.03",
                    leverage=4,
                    basis_tf="4h",
                    horizon_min=720,
                    style_use="APPLIED",
                    plan=dict(stop_mark_px="47500"),
                )
            pair.pulse(T + 10)
            pair.pulse(T + 111)
            # The rejected open has no fill to review. The filled one can exit immediately.
            self.assertIsNone(left.pending)
            self.assertTrue(right.worker.requests[-1]["held"])
            right.worker.answer("CLOSE", qty="0.03", held=True, limit_px="47990", style_use="APPLIED")
            pair.pulse(T + 120)
            pair.pulse(T + 221)
            pair.close(T + 230)
        (rejected,) = self.read(SLOW)["decisions"]
        self.refresh(SLOW)
        [failed] = self.index.page("issues")["rows"]
        self.assertFalse(failed["success"])
        self.assertEqual(failed["side"], "LONG")
        self.assertEqual(failed["leverage"], "4")
        self.assertEqual(rejected["leverage"], "4")
        self.assertEqual(self.index.detail(failed["id"])["result"], "首仓超限")
        self.assertIsNone(self.index.detail(failed["id"])["positionId"])
        actions = self.refresh()["rows"]
        self.assertEqual([r["action"] for r in actions], ["CLOSE", "OPEN"])
        self.assertEqual(self.index.page("issues")["total"], 0)
        self.assertTrue(all(r["symbol"] == "BTC" and r["side"] == "LONG" for r in actions))
        self.assertEqual(self.index.detail(actions[0]["id"])["positionId"], actions[1]["id"])
        self.assertEqual(rejected["outcome"], "已拒绝")
        self.assertIsNone(rejected["planId"])
        data = self.read(FAST)
        closed, opened = data["decisions"]
        self.assertEqual(opened["id"], pending["decisions"][0]["id"])
        self.assertEqual((opened["action"], closed["action"]), ("OPEN", "CLOSE"))
        self.assertEqual(closed["trigger"], "首仓执行结束")
        self.assertEqual(closed["price"], "47990")
        self.assertIn("48,001.00", opened["detail"])
        self.assertIn("4h", opened["detail"])
        self.assertIn("720 分钟", opened["detail"])
        self.assertTrue(opened["planId"])
        for row in (opened, closed):
            self.assertEqual(row["outcome"], "已成交")
            self.assertEqual(row["planId"], opened["planId"])
            self.assertEqual(row["side"], "LONG")
            self.assertEqual(row["execution"], "IOC")
            self.assertEqual(row["qty"], "0.03")
            self.assertEqual(row["stop"], "47500")
            self.assertEqual(row["leverage"], "4")
        self.assertEqual(data["usage"]["count"], 2)
        self.assertEqual(data["usage"]["tokens"], 0)

    def test_resting_and_canceled_orders_retain_original_decision(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            left.worker.answer()
            right.worker.answer(
                "OPEN",
                qty="0.03",
                leverage=2,
                execution="ALO",
                limit_px="47995",
                rest_ttl_ms=50000,
                style_use="APPLIED",
                plan=dict(stop_mark_px="47500"),
            )
            pair.pulse(T + 10)
            pair.pulse(T + 111)
            order = self.read(FAST)["decisions"][0]
            [placed] = self.refresh()["rows"]
            self.assertTrue(placed["success"])
            self.assertEqual(order["outcome"], "已挂单")
            recover(pair, T + 200)
            left.worker.answer()
            right.worker.answer("CANCEL", order_id="o1")
            pair.pulse(T + 210)
            pair.pulse(T + 311)
            pair.close(T + 320)
        cancel, original = self.read(FAST)["decisions"][:2]
        canceled, opened = self.refresh()["rows"][:2]
        self.assertEqual(placed, opened)
        self.assertEqual(canceled["action"], "CANCEL")
        self.assertEqual(canceled["side"], "LONG")
        self.assertTrue(canceled["success"])
        self.assertEqual([r["leverage"] for r in (original, cancel, opened, canceled)], ["2"] * 4)
        self.assertEqual(original["id"], order["id"])
        self.assertEqual(cancel["action"], "CANCEL")
        for row in (original, cancel):
            self.assertEqual(row["planId"], order["planId"])
            self.assertEqual(row["outcome"], "已撤销")
            self.assertEqual(row["execution"], "ALO")
            self.assertEqual(row["price"], "47995")
            self.assertEqual(row["qty"], "0.03")

    def test_timeout_and_untrusted_notes_never_return_raw_payloads(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            left.worker.answer(error="REPLY_TIMEOUT")
            right.worker.answer(why="https://private.invalid", review="<img src=x>")
            pair.pulse(T + 10)
            pair.pulse(T + 11)
            pair.close(T + 20)
        [timeout] = self.read(SLOW)["decisions"]
        self.assertEqual((timeout["action"], timeout["outcome"]), ("ERROR", "超时"))
        safe = self.read(FAST)
        for strategy in (SLOW, FAST):
            [record] = self.refresh(strategy)["rows"]
            rendered = json.dumps(self.index.detail(record["id"]))
            self.assertNotIn("private.invalid", rendered)
            self.assertNotIn("<img", rendered)
            if strategy == SLOW:
                self.assertEqual(record["action"], "ERROR")
                self.assertFalse(record["success"])
                self.assertIsNone(record["symbol"])
        self.assertNotIn("private.invalid", json.dumps(safe))
        self.assertNotIn("<img", json.dumps(safe))

    def test_stale_quote_is_a_neutral_wait_with_only_verified_intent_and_no_ledger_changes(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            # Older pre-bind rejections can have no admitted action or notes.
            left.worker.answer(error="STALE_EXECUTION")
            right.worker.answer(
                "OPEN", why="回踩后企稳", qty="0.01", leverage=3,
                plan=dict(stop_mark_px="47500"),
            )
            pair.pulse(T + 10)
            # Accepted wire response, but the current quotes aged out before admission.
            right._clock = lambda: T + right.feed.stale_ms + 1
            pair.pulse(T + 11)
            right._clock = None
            for actor in (left, right):
                self.assertEqual(actor.log["result"]["reason"], "STALE_EXECUTION")
                self.assertEqual(actor.log["result"]["outcome"], "REJECTED")
                self.assertFalse(actor.state.orders)
            self.assertEqual(right.log["result"]["action"], "OPEN")
            pair.close(T + 12)
        for strategy in (SLOW, FAST):
            page = self.refresh(strategy)
            self.assertEqual(page["counts"], dict(all=1, WAIT=1, REVIEW=0, trades=0, issues=0))
            self.assertEqual(self.index.page("WAIT")["rows"], page["rows"])
            [row] = mapper.decisions(page, self.index)["rows"]
            detail = mapper.decision(self.index.detail(row["id"]), {})
            for item in (row, detail):
                self.assertEqual(item["action"], "WAIT")
                self.assertIsNone(item["success"])
                self.assertNotIn("positionId", item)
                self.assertNotIn("symbol", item)
                self.assertEqual(item["tokens"], 0)
            self.assertIn("行情未对齐或已过期，未执行", detail["result"])
            self.assertEqual("原计划开仓" in detail["result"], strategy == FAST)
            self.assertEqual(detail["reason"], "回踩后企稳" if strategy == FAST else "行情未对齐或已过期")
            [legacy] = self.read(strategy)["decisions"]
            self.assertEqual((legacy["action"], legacy["outcome"]), ("WAIT", "未执行"))
            self.assertEqual(legacy["detail"], detail["result"])
            self.assertEqual(self.index.usage(T)["count"], 1)
            self.assertEqual(self.refresh(strategy), page)
            # A fresh dashboard process reprojects even an unchanged old ledger
            # and changes the SSE epoch so clients refetch the page.
            before = Board(self.root, strategy=strategy)
            version = before.get("status", {"view": "decisions"})["versions"]["decisions"]
            after = Board(self.root, strategy=strategy)
            self.assertNotEqual(after.get("status", {"view": "decisions"})["versions"]["decisions"], version)
            self.assertEqual(after.get("decisions", {"kind": "WAIT"})["rows"], [row])
            self.assertEqual(after.get("decision", {"id": row["id"]}), detail)

    def test_gap_only_rejection_projects_both_old_and_explicit_reasons_as_wait(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            left, right = pair.sessions.values()
            left.worker.answer(error="STALE_REQUEST")
            right.worker.answer(error="MARKET_GAP")
            pair.pulse(T + 10)
            for row in stream(gap(10, "context")):
                pair.add(row)
            pair.pulse(T + 11)
            self.assertEqual(left.log["result"]["reason"], "STALE_REQUEST")
            self.assertEqual(right.log["result"]["reason"], "MARKET_GAP")
            pair.close(T + 12)
        for strategy in (SLOW, FAST):
            page = self.refresh(strategy)
            self.assertEqual(page["counts"], dict(all=1, WAIT=1, REVIEW=0, trades=0, issues=0))
            [row] = self.index.page("WAIT")["rows"]
            self.assertIsNone(row["success"])
            self.assertIn("等待行情补齐", row["summary"])
            detail = self.index.detail(row["id"])
            self.assertNotIn("原计划", detail["result"])
            [legacy] = self.read(strategy)["decisions"]
            self.assertEqual((legacy["action"], legacy["outcome"]), ("WAIT", "未执行"))
            self.assertEqual(legacy["detail"], detail["result"])

    def test_delayed_adjustment_seeks_only_receipts_even_on_an_upgraded_ledger(self):
        path = self.root.parent / "receipts.sqlite"
        with Store(path, compact=True) as store:
            store.db.execute("DROP INDEX plan_receipts")
        with Store(path, readonly=True) as reader:
            self.assertNotIn("plan_receipts", [r[1] for r in reader.db.execute("PRAGMA index_list(events)")])
        with Store(path, compact=True) as store:
            db = store.db
            db.execute("BEGIN")
            db.executemany("INSERT INTO batches VALUES(?,1,'','','')", ((i,) for i in range(1, 10002)))
            db.execute("INSERT INTO events SELECT id,0,'FILL','irrelevant' FROM batches")
            for ordinal, kind in enumerate(("PLAN_APPLIED", "PLAN_ABORTED"), 1):
                cid = f"d-{ordinal:064x}"
                self.index._put(_Row(cid, T, "持仓管理", "MANAGE", True, "调仓", "已受理", stage="HOLD"))
                self.index._adjustments[cid] = 1
                event = _pack(dict(kind=kind, command_id=cid, reason="CANCEL_UNCONFIRMED"))
                db.execute("INSERT INTO events VALUES(10000,?,?,?)", (ordinal, kind, event))
            self.assertEqual(self.index.page("issues")["total"], 0)
            statements = []
            db.set_trace_callback(statements.append)
            # Abort regressions that walk even a fraction of the unrelated events.
            db.set_progress_handler(lambda: 1, 1000)
            try:
                self.index._settle_adjustments(db)
            finally:
                db.set_progress_handler(None, 0)
                db.set_trace_callback(None)
            query, = (s for s in statements if "FROM events" in s)
            plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + query))
            self.assertIn("SEARCH events USING INDEX plan_receipts", plan)
            self.assertNotIn("TEMP B-TREE", plan)
            self.assertFalse(self.index._adjustments)
            failed, = self.index.page("issues")["rows"]
            self.assertEqual(failed["id"], f"d-{2:064x}")
            db.rollback()

    def test_old_gap_requires_positive_unmixed_evidence_in_the_result_batch(self):
        previous = dict(outcome="REJECTED", reason="STALE_REQUEST", action=None)
        with Store(self.root.parent / "events.sqlite") as store:
            db = store.db
            db.execute("INSERT INTO batches VALUES(1,1,'','','')")
            statements = []
            db.set_trace_callback(statements.append)
            self.assertIs(_display_result(db, 1, previous), previous)
            db.set_trace_callback(None)
            self.assertEqual(len(statements), 1)
            plan = db.execute("EXPLAIN QUERY PLAN " + statements[0]).fetchall()
            self.assertTrue(any("SEARCH events" in row[3] and "batch=?" in row[3] for row in plan))
            for i, stream_name in enumerate(("Book", "Trade", "Mark")):
                packed = _pack(dict(kind="GAP", stream=stream_name))
                db.execute("INSERT INTO events VALUES(1,?,'GAP',?)", (i, packed))
                self.assertEqual(_display_result(db, 1, previous)["reason"], "MARKET_GAP")
            self.assertEqual(previous["reason"], "STALE_REQUEST")
            self.assertIs(_display_result(db, 2, previous), previous)
            for other in (dict(previous, outcome="APPROVED"), dict(previous, reason="REPLY_TIMEOUT")):
                self.assertIs(_display_result(db, 1, other), other)
            for other in (dict(kind="GAP", stream="unknown"), dict(kind="FILL"), dict(kind="CONTROL")):
                db.execute("INSERT OR REPLACE INTO events VALUES(1,3,?,?)", (other["kind"], _pack(other)))
                self.assertIs(_display_result(db, 1, previous), previous)
            db.rollback()

    def test_superseded_decision_is_skipped_without_assuming_which_event_replaced_it(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            for actor in pair.sessions.values():
                actor.worker.answer(error="STALE_REQUEST")
            pair.pulse(T + 10)
            pair.pulse(T + 11)
            result = pair.sessions[FAST].log["result"]
            self.assertEqual((result["outcome"], result["reason"]), ("REJECTED", "STALE_REQUEST"))
            self.assertFalse(pair.sessions[FAST].state.orders)
            pair.close(T + 12)
        page = self.refresh()
        self.assertEqual(page["counts"], dict(all=1, WAIT=1, REVIEW=0, trades=0, issues=0))
        self.assertEqual(self.index.page("WAIT")["rows"], page["rows"])
        self.assertFalse(self.index.page("issues")["rows"])
        [row] = mapper.decisions(page, self.index)["rows"]
        detail = mapper.decision(self.index.detail(row["id"]), {})
        for item in (row, detail):
            self.assertEqual(item["action"], "SKIP")
            self.assertIsNone(item["success"])
            self.assertTrue(item.keys().isdisjoint({"positionId", "symbol", "side", "leverage"}))
        self.assertEqual(row["summary"], "决策已被新状态或事件取代")
        self.assertEqual(detail["reason"], row["summary"])
        self.assertNotIn("原计划", detail["result"])
        self.assertIn("未提交交易指令", detail["result"])
        [legacy] = self.read(FAST)["decisions"]
        self.assertEqual((legacy["action"], legacy["outcome"]), ("SKIP", "未执行"))
        self.assertEqual((legacy["reason"], legacy["detail"]), (detail["reason"], detail["result"]))
        self.assertEqual(self.index.usage(T)["count"], 1)
        rebuilt = Board(self.root, strategy=FAST)
        self.assertEqual(rebuilt.get("decisions", {"kind": "WAIT"})["rows"], [row])
        self.assertEqual(rebuilt.get("decision", {"id": row["id"]}), detail)

    def test_late_bill_preserves_skipped_intent_without_creating_a_position(self):
        db, cid = self._unbilled_rejection("STALE_REQUEST", action="OPEN", notes={"why": "回踩后企稳"})
        with Budget(self.root / "costs.sqlite") as costs:
            cp = dict(recorder=dict(session="s"), runtime=dict(binding=dict(budget_id=costs.identity)))
            self.index.refresh(db, cp, self.root)
            self.assertIsNone(self.index.detail(cid)["tokens"])
            claim(costs, cid, now=T, daily_limit="1")
            bill(costs, cid)
            self.index.refresh(db, cp, self.root)
            detail = self.index.detail(cid)
            self.assertEqual(detail["action"], "SKIP")
            self.assertIsNone(detail["success"])
            self.assertIsNone(detail["positionId"])
            self.assertIn("原计划开仓", detail["result"])
            self.assertIn("回踩后企稳", detail["result"])
            self.assertEqual(detail["tokens"], 1500)
            self.assertEqual(self.index.usage(T)["monthTokens"], 1500)
            self.assertEqual(self.index.page()["counts"], dict(all=1, WAIT=1, REVIEW=0, trades=0, issues=0))

    def test_invalid_wait_interval_remains_a_failure_and_requires_field_evidence(self):
        with paired.open_pair(self.root, worker_factory=local, start_ms=T) as pair:
            feed(pair, T)
            for actor in pair.sessions.values():
                actor.worker.answer(error="REPLY_SCHEDULE")
            worker = pair.sessions[FAST].worker
            worker.ready = replace(worker.ready, field_issue="WAIT:invalid:next_min")
            pair.pulse(T + 10)
            pair.pulse(T + 11)
            pair.close(T + 12)
        for strategy in (FAST, SLOW):
            page = self.refresh(strategy)
            self.assertEqual(page["counts"], dict(all=1, WAIT=0, REVIEW=0, trades=0, issues=1))
            [row] = self.index.page("issues")["rows"]
            self.assertIs(row["success"], False)
            self.assertEqual(row["action"], "ERROR")
            detail = self.index.detail(row["id"])
            self.assertEqual("WAIT.next_min" in detail["reason"], strategy == FAST)
            if strategy == FAST:
                self.assertIn("复核间隔无效", detail["reason"])
                self.assertIn("等待安排未生效", detail["result"])
            [legacy] = self.read(strategy)["decisions"]
            self.assertEqual(legacy["outcome"], "已拒绝")
            self.assertEqual((legacy["reason"], legacy["detail"]), (detail["reason"], detail["result"]))

    def test_reviews_join_activated_style_and_exact_cost_without_provider_payload(self):
        def settle(pair, now):
            for actor in pair.sessions.values():
                if actor.worker.busy:
                    actor.worker._pending[1].result(timeout=5)
            pair.pulse(now + 10)
            pair.pulse(now + 11)

        def transport(provider, endpoint, *args, **kwargs):
            messages = endpoint[2]["messages"]
            if len(messages) == 3:
                rid = messages[2]["content"].split(" ", 1)[0].split("=")[-1]
                return "OK", reply(
                    provider, dict(id=rid, action="WAIT", next_min=5, why="等待", review="复核")
                )
            body = json.loads(messages[1]["content"])
            return "OK", reply(provider, dict(PRIOR, id=body["id"], evidence="原候选尚未触价，继续观察。"))

        with (
            patch.dict(os.environ, {KEYS["deepseek"]: "offline-paired-placeholder"}, clear=True),
            patch("fly.models.transport.post", side_effect=transport),
            patch("fly.models.gateway.utc_ms", return_value=NOON - 1000),
            paired.open_pair(self.root, start_ms=NOON - 1000, profile=load()[1]["deepseek"]) as pair,
        ):
            initial = pair.sessions[FAST].recorder.texts
            for actor in pair.sessions.values():
                asyncio.run(
                    actor.settings.update(
                        {"review": {"enabled": True, "mode": "fixed"}}, expected_revision=0
                    )
                )
            feed(pair, NOON - 1000)
            settle(pair, NOON - 1000)
            recover(pair, NOON)
            for actor in pair.sessions.values():
                asyncio.run(actor.settings.reviewer.poll(actor, lambda: NOON + 4))
            self.refresh()
            [proposal] = self.index.page("REVIEW")["rows"]
            self.assertIn("尚未变更", self.index.detail(proposal["id"])["result"])
            settle(pair, NOON)
            recover(pair, NOON + 500)
            settle(pair, NOON + 500)
            pair.close(NOON + 530)
        data = self.read(FAST)
        self.refresh()
        [item] = self.index.page("REVIEW")["rows"]
        self.assertEqual(item["id"], proposal["id"])
        detail = self.index.detail(item["id"])
        self.assertTrue(item["success"])
        self.assertIn("已更新", detail["result"])
        self.assertIn(PRIOR["check"], detail["result"])
        self.assertIn("新开0回合，实际成交0笔", detail["reason"])
        self.assertIn("可开仓时等待1次", detail["reason"])
        self.assertTrue(detail["reason"].endswith("原候选尚未触价，继续观察。"))
        self.assertNotIn(PRIOR["guidance"], str(detail))
        self.assertEqual(
            (item["tokens"], detail["inputTokens"], detail["outputTokens"]), (1530, 980, 550)
        )
        self.assertEqual(self.index.usage(NOON + 530)["monthTokens"], 4 * 1530)
        [review] = [row for row in data["decisions"] if row["action"] == "REVIEW"]
        self.assertEqual(review["outcome"], "已更新")
        self.assertEqual(review["before"], initial.style)
        self.assertEqual(review["after"], PRIOR["guidance"])
        self.assertEqual(review["reason"], detail["reason"])
        self.assertEqual(review["detail"], PRIOR["check"])
        for row in data["decisions"]:
            self.assertEqual(row["tokens"], 1530)
            self.assertEqual(row["currency"], "CNY")
            self.assertIsNotNone(row["fee"])
        usage = data["usage"]
        self.assertEqual((usage["count"], usage["reviews"]), (3, 1))
        self.assertEqual(usage["tokens"], 4 * 1530)
        self.assertEqual(usage["inputTokens"], 4 * 980)
        self.assertEqual(usage["outputTokens"], 4 * 550)
        text = json.dumps(data, ensure_ascii=False)
        for key in ("never-return-this", "offline-paired-placeholder", initial.system.splitlines()[-1]):
            self.assertNotIn(key, text)

    def test_shanghai_month_and_unknown_bill(self):
        day = 86_400_000
        first = int(datetime(2026, 12, 1, tzinfo=timezone(timedelta(hours=8))).timestamp()) * 1000
        rows = [
            _record("a", first - 1, "启动检查", "WAIT", "已执行", "等待"),
            _record(
                "b",
                first,
                "定时唤醒",
                "WAIT",
                "已执行",
                "等待",
                latency=550,
                tokens=20,
                inputTokens=11,
                outputTokens=9,
            ),
        ]
        data = _usage_totals(rows, first - 1, first + day)
        self.assertEqual(data["tokens"], 20)
        self.assertEqual(data["monthTokens"], 20)
        self.assertEqual(data["projected"], 620)
        self.assertEqual(data["avgLatency"], 550)
        self.assertIsNone(_usage_totals(rows, first, first + day - 1)["projected"])
        rows[0]["time"] = first + 10
        partial = _usage_totals(rows, first, first + day)
        self.assertEqual(partial["monthTokens"], 20)
        self.assertEqual(partial["projected"], 620)
        january = _usage_totals(rows, first, first + 31 * day)
        self.assertEqual(january["monthTokens"], 0)
        self.assertNotIn("missingUsage", january)
