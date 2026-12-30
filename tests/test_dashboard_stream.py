"""Exercise the wire and query boundaries without real accounts or model calls."""

from contextlib import closing
from decimal import Decimal
from http.client import HTTPConnection
from io import BytesIO
import gzip
import json
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from fly.dashboard import __main__ as api
from fly.dashboard.board import Board, _Read
from fly.dashboard.incremental import restore
from fly.runtime import compact_state
from fly.store import Store, _pack
from tests import test_dashboard_api as fixture
from tests.market.test_paper import T, book, mark, stream, trade
from tests.support import events
from tests.test_live_store import stage
from tests.test_runtime_paired import FAST, recover, wait


class DashboardPages(TestCase):
    setUp = fixture.PaperDashboard.setUp
    open = fixture.PaperDashboard.open

    def test_filters_and_bounds_and_exact_field_sets(self):
        wait(self.pair, T)
        for i in range(1, 22):
            recover(self.pair, T + i * 200)
            wait(self.pair, T + i * 200)

        def get(path, expected=200):
            status, _, raw = fixture.request(self.root, "/api/" + path)
            self.assertEqual(status, expected, path)
            return json.loads(raw)

        first = get("decisions?kind=WAIT")
        self.assertEqual(len(first["rows"]), 20)
        self.assertEqual(set(first), {"rows", "counts", "until", "page"})
        self.assertEqual(
            set(first["rows"][0]),
            set("id at trigger action summary success latency tokens".split()),
        )
        decision = get("decision?id=" + first["rows"][0]["id"])
        self.assertNotIn("summary", decision)
        for forbidden in (
            "messages",
            "prompt",
            "input",
            "output",
            "qty",
            "plan",
            "frame",
            "orderId",
            "control",
            "usage",
        ):
            self.assertNotIn(forbidden, decision)
        self.assertEqual(get("decisions?page=2")["counts"]["all"], 22)
        self.assertEqual(len(get("decisions?page=2")["rows"]), 2)
        self.assertTrue({"positions", "decisions", "summary", "usage"}.isdisjoint(get("dashboard")))
        self.assertEqual(set(get("status")["versions"]), {"positions", "inventory"})
        self.assertEqual(set(get("status?view=decisions")["versions"]), {"decisions"})
        for encoding, compressed in [
            ("br, gzip", True),
            ("gzip;q=0", False),
            ("gzip;q=0.8", True),
            ("gzip;q=0.000", False),
        ]:
            _, headers, payload = fixture.request(
                self.root, "/api/decisions?kind=WAIT", header="Accept-Encoding: " + encoding
            )
            self.assertEqual(b"Content-Encoding: gzip" in headers, compressed)
            self.assertEqual(json.loads(gzip.decompress(payload) if compressed else payload), first)
            if compressed:
                self.assertLess(len(payload), len(gzip.decompress(payload)))
        self.assertEqual(get("positions")["usage"]["count"], 22)
        self.assertNotIn("quote", get("status?view=decisions"))
        for bad in (
            "decision",
            "position?id=../x",
            "status?view=bad",
            "positions?side=UP",
            "positions?focus=abc&page=2",
            "decisions?page=0",
            "positions?page=1&page=2",
            "decisions?days=-1",
            "decisions?kind=unknown",
            "decisions?size=10000",
            "decisions?until=X",
        ):
            get(bad, 400)
        get("decision?id=absent", 404)
        get("position?id=absent", 404)

    def test_new_mark_changes_only_price_payload_and_preserves_mutation_revision(self):
        self.open()
        board = Board(self.root)

        def status(ms):
            return board.get("status", {"view": "positions"}, force=True, now_ms=T + ms)

        initial = status(111)
        page = board.get("positions")
        row = page["rows"][0]
        self.assertNotIn("orders", row)
        self.assertNotIn("fills", row)
        detail = board.get("position", {"id": row["id"]})
        self.assertEqual(len(detail["fills"]), 1)
        self.assertEqual(detail["inventory"], page["inventory"])
        decision = board.get("decision", {"id": detail["fills"][0]["decisionId"]})
        self.assertEqual(decision["positionId"], row["id"])
        self.assertEqual(board.get("exposure")["position"]["qty"], row["qty"])
        with patch.object(_Read, "inventory", side_effect=AssertionError("unnecessary restore")):
            for event in stream(mark(500, "48200"), book(500, "48199", "48201")):
                self.pair.add(event)
            self.pair.pulse(T + 501)
            latest = status(501)
            self.assertEqual(initial["versions"], latest["versions"])
            self.assertEqual(Decimal(latest["quote"]["row"]["pnl"]), Decimal("5.97"))
            self.assertGreater(latest["quote"]["seq"], page["seq"])
            self.assertIsNone(status(10_000)["quote"]["summary"]["equity"])

    def test_partial_and_expired_order_advance_from_same_read_only_cache(self):
        board = Board(self.root)

        def read(ms):
            return board.get("positions", force=True, now_ms=T + ms)

        self.assertEqual(read(1)["counts"]["all"], 0)
        self.open(execution="ALO", limit_px="47999", rest_ttl_ms=500)
        page = read(111)
        self.assertEqual(page["rows"][0]["status"], "pending")
        with patch.object(_Read, "_unpack_state", side_effect=AssertionError("unexpected cold rebuild")):
            for event in stream(trade(200, "a", "0.004"), book(210), trade(250, "b", "0.003")):
                self.pair.add(event)
            self.pair.pulse(T + 260)
            partial = read(260)
            self.assertNotEqual(page["inventory"], partial["inventory"])
            self.assertEqual(Decimal(partial["rows"][0]["qty"]), Decimal(".005"))
            self.pair.pulse(T + 711)
            done = read(711)
            self.assertNotEqual(partial["inventory"], done["inventory"])
            self.assertEqual(done["rows"][0]["pending"], 0)
            detail = board.get("position", {"id": done["rows"][0]["id"]})
            self.assertTrue(detail["fills"][0]["cancelled"])
            self.assertEqual(detail["inventory"], done["inventory"])
            self.assertEqual(board.get("decisions")["rows"][0]["success"], True)

    def test_append_path_reuses_terminal_fills_and_plan_checkpoints(self):
        with Store(self.root / "test.sqlite", compact=True) as ledger:
            prior = None
            for event in events("alo_cancel_stop"):
                ledger.apply_group([event], stage=stage)
                state = ledger.state
                if prior:
                    result = restore(ledger.db, compact_state.pack(state), prior)
                    self.assertEqual(_pack(result), _pack(state))
                prior = state

    def test_stream_on_loopback_delivers_a_completed_decision_and_can_reconnect(self):
        def frame(response):
            lines = []
            while line := response.readline():
                if line == b"\n":
                    break
                lines.append(line.decode().strip())
            event = next(s[7:] for s in lines if s.startswith("event: "))
            return event, json.loads(next(s[6:] for s in lines if s.startswith("data: ")))

        with api.create_server(self.root, 0) as server, patch.object(api, "STREAM_SECONDS", 0.03):
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                for attempt in range(2):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
                        client.request("GET", "/api/events?view=decisions")
                        with client.getresponse() as response:
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.headers["X-Accel-Buffering"], "no")
                            self.assertIn("text/event-stream", response.headers["Content-Type"])
                            kind, initial = frame(response)
                            self.assertEqual((kind, initial["sequence"]), ("status", 1))
                            self.assertNotIn("rows", initial)
                            self.assertNotIn("quote", initial)
                            if attempt == 0:
                                wait(self.pair, T)
                                board = server.boards[FAST]
                                board.invalidate()
                                kind, change = frame(response)
                                self.assertEqual((kind, change["sequence"]), ("delta", 2))
                                self.assertNotIn("model", change)
                                self.assertNotEqual(
                                    initial["versions"]["decisions"], change["versions"]["decisions"]
                                )
                                self.assertEqual(board.get("decisions")["counts"]["all"], 1)
                            else:
                                self.assertEqual(initial["versions"], change["versions"])
            finally:
                server.shutdown()
                thread.join()

    def test_idle_stream_heartbeat_and_release_on_disconnect(self):
        output = BytesIO()
        handler = api._Handler.__new__(api._Handler)
        handler.wfile = output
        handler.connection = object()
        handler.request_version = "HTTP/1.1"
        handler.requestline = "GET /api/events HTTP/1.1"
        handler.command = "GET"
        state = {"now": 123, "versions": {"decisions": "1"}}
        board = Board(self.root)
        with (
            patch.object(board, "get", side_effect=[state, state, BrokenPipeError()]),
            patch.object(api, "monotonic", side_effect=[1, 15]),
            patch.object(api, "select", return_value=([], [], [])),
        ):
            handler._events(board, {})
        data = output.getvalue()
        self.assertEqual(data.count(b"event: status"), 1)
        self.assertIn(b"event: heartbeat\ndata: 123", data)
        self.assertEqual(data.count(b"versions"), 1)
        for _ in range(32):
            self.assertTrue(board.streams.acquire(blocking=False))
