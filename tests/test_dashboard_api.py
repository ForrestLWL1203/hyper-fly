"""The dashboard only observes an existing, paired paper run."""

from decimal import Decimal as D
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from fly.dashboard.__main__ import _Handler
from fly.dashboard.board import Board, _Read
from fly.dashboard.positions import project
from fly.dashboard.reader import _status, snapshot
from fly.runtime import paired
from fly.runtime.worker import Completion
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_controls import send
from tests.test_decision_protocol import raw
from tests.test_managed_protection import flat, enter
from tests.test_runtime_paired import FAST, SLOW, local


class PaperDashboard(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "pair"
        self.pair = self.enterContext(paired.open_pair(self.root, worker_factory=local, start_ms=T))
        self.left, self.right = self.pair.sessions.values()
        for row in stream(mark(0), book(0, buy_qty="0.002")):
            self.pair.add(row)
        self.pair.pulse(T + 1)

    def view(self, ms=111):
        return snapshot(self.root, FAST, now_ms=T + ms)

    def open(self, *, plan=None, leverage=3, **params):
        self.left.worker.answer()
        self.right.worker.answer(
            "OPEN",
            qty="0.03",
            leverage=leverage,
            style_use="APPLIED",
            plan=dict(stop_mark_px="47500")
            | (plan or {}),
            **params,
        )
        self.pair.pulse(T + 10)
        self.pair.pulse(T + 111)

    def test_running_then_closed_uses_committed_fills_and_net_pnl(self):
        self.assertEqual(self.view(1)["health"]["ai"], "决策中")
        self.open()
        batch = self.right.store.last_batch
        view = self.view()
        self.assertEqual(self.right.store.last_batch, batch)
        self.assertTrue(view["running"])
        self.assertFalse(snapshot(self.root, SLOW)["positions"])
        self.assertNotIn('"messages"', json.dumps(view))
        summary, (p,) = view["summary"], view["positions"]
        self.assertEqual((summary["opens"], summary["longs"], summary["holding"]), (1, 1, 1))
        self.assertEqual((p["status"], D(p["qty"]), D(p["entry"])), ("held", D(".03"), 48001))
        self.assertEqual(p["leverage"], "3")
        self.assertEqual(D(p["pnl"]), D("-.03"))
        self.assertEqual(D(p["fees"]), D(".6480135"))
        self.assertEqual(D(summary["equity"]), D("4999.3219865"))
        followup, opened = view["decisions"]
        self.assertEqual((followup["action"], followup["trigger"]), ("PENDING", "首仓执行结束"))
        self.assertEqual(opened["action"], "OPEN")
        self.assertEqual(p["events"][0]["decisionId"], opened["id"])
        self.assertEqual(p["events"][0]["role"], "Taker")
        self.assertEqual(p["events"][0]["orderId"], p["orders"][0]["id"])

        # Finish the immediate fill review before asking about a new quote.
        self.right.worker.answer(held=True, style_use="APPLIED")
        self.pair.pulse(T + 120)
        self.pair.pulse(T + 121)
        for actor in (self.left, self.right):
            actor.alarm = (T + 500, "RECOVERY")
        for row in stream(mark(500, "48200"), book(500, "48199", "48201")):
            self.pair.add(row)
        self.pair.pulse(T + 501)
        self.left.worker.answer()
        self.right.worker.answer("CLOSE", qty="0.03", held=True, limit_px="48190", style_use="APPLIED")
        self.pair.pulse(T + 510)
        self.pair.pulse(T + 611)
        self.pair.close(T + 620)
        view = self.view(620)
        self.assertFalse(view["running"])
        self.assertEqual(view["health"]["book"], "已停止")
        self.assertEqual(view["health"]["calendar"], "已停止")
        summary, (p,) = view["summary"], view["positions"]
        self.assertEqual((summary["closed"], summary["wins"], summary["holding"]), (1, 1, 0))
        self.assertEqual((p["status"], D(p["price"]), D(p["fees"])), ("closed", 48199, D("1.2987")))
        self.assertEqual(D(p["pnl"]), D("4.6413"))
        self.assertEqual(D(summary["realized"]), D(p["pnl"]))
        closed, held, entry = view["decisions"]
        self.assertEqual((closed["action"], held["action"], entry["action"]), ("CLOSE", "WAIT", "OPEN"))
        self.assertEqual((held["id"], entry["id"]), (followup["id"], opened["id"]))
        self.assertEqual(p["events"][0]["decisionId"], closed["id"])

    def test_zero_fill_expiry_is_retained_without_counting_an_open(self):
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500)
        view = self.view()
        self.assertEqual(view["positions"][0]["status"], "pending")
        self.assertEqual(view["summary"]["pending"], 1)
        self.assertLess(D(view["summary"]["available"]), 5000)
        self.pair.pulse(T + 711)
        view = self.view(711)
        self.assertEqual((view["summary"]["pending"], view["summary"]["opens"]), (0, 0))
        (p,) = view["positions"]
        self.assertEqual((p["status"], p["events"][0]["action"]), ("cancelled", "CANCEL"))
        self.assertEqual(p["closed"], p["events"][0]["at"])
        self.assertIsNone(p["pnl"])
        self.assertFalse(p["orders"][0]["active"])

    def test_partial_fills_stay_one_order_and_one_round_when_the_remainder_expires(self):
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500)
        for row in stream(trade(200, "a", "0.004"), book(210), trade(250, "b", "0.003")):
            self.pair.add(row)
        self.pair.pulse(T + 260)
        (p,) = self.view(260)["positions"]
        self.assertEqual(p["orders"][0]["status"], "部分成交")
        self.assertEqual([e["role"] for e in p["events"] if e["action"] == "OPEN"], ["Maker", "Maker"])
        self.pair.pulse(T + 711)
        view = self.view(711)
        self.assertEqual((view["summary"]["opens"], view["summary"]["pending"]), (1, 0))
        (p,) = view["positions"]
        (o,) = p["orders"]
        self.assertEqual((p["status"], D(p["qty"]), o["status"]), ("held", D(".005"), "部分撤单"))
        self.assertEqual(D(o["filled"]), D(p["qty"]))

    def test_take_profit_is_an_attached_order_and_does_not_inflate_round_count(self):
        self.open(plan=dict(take_profit=dict(limit_px="49000")))
        self.pair.pulse(T + 212)
        view = self.view(212)
        (p,) = view["positions"]
        tp, entry = p["orders"]
        self.assertEqual((tp["action"], tp["status"], D(p["tp"])), ("TP", "挂单中", 49000))
        self.assertEqual(tp["decisionId"], entry["decisionId"])
        self.assertEqual((view["summary"]["opens"], view["summary"]["pending"]), (1, 1))

    def test_protection_adjustment_links_to_the_new_decision(self):
        self.open()
        # Use the post-fill request itself to tighten protection.
        item = self.right.worker.requests[-1]
        self.assertTrue(item["held"])
        self.assertIn("PROTECT", item["actions"])
        data = dict(
            id=item["id"],
            action="PROTECT",
            stop_mark_px="47700",
            why="保护已有仓位",
            next_min=5,
            ttl_ms=5000,
            plan_state="valid",
            style_use="APPLIED",
        )
        self.right.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", raw(data))
        self.pair.pulse(T + 120)
        self.pair.pulse(T + 221)
        view = self.view(221)
        (p,) = view["positions"]
        event = p["events"][0]
        self.assertEqual((event["action"], event["source"], D(p["stop"])), ("PROTECT", "AI", 47700))
        self.assertEqual(event["decisionId"], "d-" + item["snapshot_hash"])
        self.assertEqual(event["decisionId"], view["decisions"][0]["id"])

    def test_health_expires_and_bad_sidecar_does_not_break_account(self):
        path = self.root / FAST / "status.json"
        path.write_text('{"session":', encoding="utf-8")
        self.assertEqual(self.view(1)["health"]["binance"], "未知")
        info = dict(
            session=self.right.recorder.session,
            updated_ms=T + 1,
            running=True,
            binance_book="ok",
            calendar=dict(coverage_missing=False),
            settings="PRIVATE-SETTING",
        )
        path.write_text(json.dumps(info), encoding="utf-8")
        current = self.view(1)
        self.assertEqual(current["health"]["binance"], "正常")
        self.assertEqual(current["health"]["calendar"], "正常")
        self.assertNotIn("PRIVATE-SETTING", json.dumps(current))
        info["calendar"]["cached"] = True
        path.write_text(json.dumps(info), encoding="utf-8")
        self.assertEqual(self.view(1)["health"]["calendar"], "缓存")
        info["calendar"]["coverage_missing"] = True
        path.write_text(json.dumps(info), encoding="utf-8")
        self.assertEqual(self.view(1)["health"]["calendar"], "缺失")
        self.open()
        delayed = self.view(5000)
        self.assertEqual(delayed["health"]["mark"], "未知")
        self.assertIsNone(delayed["summary"]["equity"])
        self.assertIsNone(delayed["positions"][0]["pnl"])
        stale = self.view(16000)
        self.assertFalse(stale["running"])
        self.assertEqual(stale["health"]["book"], "失联")
        self.assertEqual(stale["health"]["calendar"], "已停止")

    def test_consumed_book_cannot_trigger_wss_expiry_or_be_reused(self):
        board = Board(self.root, strategy=FAST)
        path = self.root / FAST / "status.json"
        path.write_text(json.dumps(dict(
            session=self.right.recorder.session, running=True, updated_ms=T + 2,
            hl_book="ok", hl_mark="ok", binance_book="ok",
        )), encoding="utf-8")
        for actor in (self.left, self.right):
            actor.worker.answer()
            actor.alarm = (T + 30, "RECOVERY")
        for row in stream(book(10), mark(11), trade(20, "cross", "0.001", "47999")):
            self.pair.add(row)
        self.pair.pulse(T + 31)
        self.assertIsNone(self.right.state.book)
        self.assertNotIn("Book", self.right.state.gaps)
        # A newer ledger cut invalidates a quote, not the monitor's subscription.
        for ms in (31, 3517):
            for view in ("positions", "decisions", "settings", "account"):
                health = board.get("status", {"view": view}, force=True, now_ms=T + ms)["health"]
                self.assertEqual((health["book"], health["mark"]), ("正常", "正常"))
        self.assertFalse(board.state.fresh("Book"))
        self.assertFalse(self.right.state.fresh("Book"))

    def test_monitor_gap_and_recovery_do_not_require_a_new_account_version(self):
        board = Board(self.root, strategy=FAST)
        path = self.root / FAST / "status.json"
        batch = self.right.store.last_batch
        for ms, book_state, mark_state, want in (
            (1, "gap", "ok", ("断流", "正常")),
            (2, "ok", "stale", ("正常", "过期")),
            (3, "ok", "ok", ("正常", "正常")),
            (4, ["ok"], "NEVER_SEND", ("未知", "未知")),
        ):
            path.write_text(json.dumps(dict(
                session=self.right.recorder.session, running=True, updated_ms=T + ms,
                hl_book=book_state, hl_mark=mark_state, binance_book="gap",
            )), encoding="utf-8")
            for view in ("positions", "decisions", "settings", "account"):
                health = board.get("status", {"view": view}, force=True, now_ms=T + ms)["health"]
                self.assertEqual((health["book"], health["mark"]), want)
                self.assertEqual(health["binance"], "断流")
        self.assertEqual(self.right.store.last_batch, batch)

    def test_monitor_before_resume_cannot_mark_new_connection_healthy(self):
        out = self.root / FAST
        cp = self.right.store.decision_checkpoint()
        cp["runtime"]["resumed_ms"] = T + 5
        (out / "status.json").write_text(json.dumps(dict(
            session=cp["recorder"]["session"], running=True, updated_ms=T + 4, hl_book="ok",
        )), encoding="utf-8")
        with _Read(out / "paper.sqlite") as reader:
            self.assertEqual(reader.monitor_since(cp), T + 5)
            self.assertEqual(_status(out / "status.json", cp["recorder"]["session"],
                                     T + 6, since=reader.monitor_since(cp)), {})

    def test_flat_account_uses_monitor_channels_and_rejects_stale_evidence(self):
        path = self.root / FAST / "status.json"
        info = dict(
            session=self.right.recorder.session,
            running=True,
            updated_ms=T + 5000,
            hl_book="ok",
            hl_mark="ok",
        )
        self.assertEqual(self.view(6000)["health"]["book"], "未知")
        path.write_text(json.dumps(info), encoding="utf-8")
        channels = self.view(6000)["health"]
        self.assertEqual((channels["book"], channels["mark"]), ("正常", "正常"))
        path.write_text(json.dumps(dict(info, hl_mark="gap", hl_book="stale")), encoding="utf-8")
        channels = self.view(6000)["health"]
        self.assertEqual((channels["book"], channels["mark"]), ("过期", "断流"))
        for other in (
            dict(session=self.left.recorder.session),
            dict(running=False),
            dict(updated_ms=T - 1),
            dict(updated_ms=T + 7000),
            dict(hl_book=["ok"], hl_mark="unknown"),
        ):
            path.write_text(json.dumps(info | other), encoding="utf-8")
            channels = self.view(6000)["health"]
            self.assertEqual((channels["book"], channels["mark"]), ("未知", "未知"))
        path.write_text(json.dumps(info), encoding="utf-8")
        self.assertEqual(self.view(21000)["health"]["book"], "失联")

    def test_live_feed_health_cannot_refresh_a_stale_position_valuation(self):
        self.open()
        path = self.root / FAST / "status.json"
        path.write_text(
            json.dumps(
                dict(
                    session=self.right.recorder.session,
                    running=True,
                    updated_ms=T + 5000,
                    hl_mark="ok",
                )
            ),
            encoding="utf-8",
        )
        current = self.view(6000)
        self.assertEqual(current["health"]["mark"], "正常")
        self.assertIsNone(current["summary"]["equity"])
        self.assertIsNone(current["positions"][0]["pnl"])

    def test_http_is_loopback_read_only_and_sanitizes_errors(self):
        route = "/api/dashboard?strategy=aggressive"
        status, headers, body = request(self.root, route)
        self.assertEqual(status, 200)
        self.assertIn(b"Cache-Control: no-store", headers)
        self.assertNotIn(b"Access-Control-Allow-Origin", headers)
        self.assertEqual(json.loads(body)["strategy"], FAST)
        for path in (
            route + "&strategy=aggressive",
            "/api/dashboard?strategy=../",
            "/api/dashboard?path=/",
        ):
            self.assertEqual(request(self.root, path)[0], 400)
        for header in (
            "Origin: https://evil.invalid",
            "Sec-Fetch-Site: cross-site",
            "Host: attacker.invalid",
        ):
            self.assertEqual(request(self.root, route, header=header)[0], 403)
        status, headers, body = request(self.root, route, method="POST")
        self.assertEqual(status, 405)
        self.assertIn(b"Allow: GET", headers)
        self.assertEqual(json.loads(body), {"error": "READ_ONLY"})
        self.assertEqual(request(self.root, "/paper.sqlite")[0], 404)
        empty = self.root / "absent"
        self.assertEqual(request(empty, route)[0], 404)
        self.assertFalse(empty.exists())
        (empty / FAST).mkdir(parents=True)
        db = empty / FAST / "paper.sqlite"
        db.write_bytes(b"CORRUPT-PRIVATE-DATA")
        status, _, body = request(empty, route)
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body), {"error": "SNAPSHOT_UNAVAILABLE"})
        self.assertEqual(db.read_bytes(), b"CORRUPT-PRIVATE-DATA")
        db.unlink()
        db.symlink_to(self.root / FAST / "paper.sqlite")
        self.assertEqual(request(empty, route)[0], 404)


class LedgerProjection(TestCase):
    def test_trigger_and_actual_stop_fill_are_not_double_counted(self):
        s, rows = enter(flat())
        s, more = send(s, "Mark", dict(mark="98000"))
        _, (p,) = project(s, rows + more, {1: 5})
        self.assertEqual((p["status"], p["reason"]), ("closed", "触发止损"))
        fill, trigger = p["events"][:2]
        self.assertEqual((fill["action"], fill["role"], fill["price"]), ("STOP", "Taker", 99999))
        self.assertEqual(
            (trigger["action"], trigger["role"], trigger["price"]), ("PROTECT", None, 98000)
        )

    def test_funding_and_manual_exit_are_separate_events_and_counted_once(self):
        state, rows = enter(flat())
        state, funding = send(
            state, "FundingSettled", dict(settlement_ms=state.now + 1, oracle_px="100000", rate="0.0001")
        )
        state, close = send(state, "Control", dict(action="FLATTEN_STOP"))
        summary, (p,) = project(state, rows + funding + close, {1: 5})
        self.assertEqual((p["reason"], p["events"][0]["source"]), ("手动平仓", "手动"))
        self.assertEqual(p["events"][1]["action"], "FUNDING")
        self.assertEqual(summary["funding"], D("-.5"))
        self.assertEqual(sum(e["pnl"] or 0 for e in p["events"]), p["pnl"])
        self.assertEqual(summary["realized"], p["pnl"])

    def test_mark_gap_keeps_the_inventory_but_prevents_false_valuation(self):
        s, rows = enter(flat(True), short=True)
        s, gap = send(s, "Gap", dict(stream="Mark", active=True))
        summary, (p,) = project(s, rows + gap, {1: 5})
        self.assertEqual((summary["shorts"], p["side"]), (1, "SHORT"))
        self.assertIsNone(summary["equity"])
        self.assertIsNone(p["notional"])
        self.assertIsNone(p["pnl"])


def request(root, path, *, header="", method="GET"):
    """Exercise the real handler without requiring a listening socket."""
    raw = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:8786\r\n{header}\r\n\r\n".encode()
    out = BytesIO()
    sock = SimpleNamespace(
        makefile=lambda *a: BytesIO(raw), sendall=out.write, settimeout=lambda _: None
    )
    _Handler(sock, ("127.0.0.1", 1234), SimpleNamespace(root=root, server_port=8786))
    headers, body = out.getvalue().split(b"\r\n\r\n", 1)
    return int(headers.split()[1]), headers, body
