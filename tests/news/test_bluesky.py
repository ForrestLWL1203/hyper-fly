"""Synthetic Jetstream v2 frames. No account, API key or network needed."""

import asyncio
import importlib.util
import json
import sqlite3
import unittest
from builtins import anext
from contextlib import aclosing
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from fly.news.sources import bluesky as bs
from fly.news.store import Store

T0 = int(datetime(2026, 12, 28, 8, tzinfo=UTC).timestamp()) * 1_000_000


def event(seq=81, *, operation="create", rev="rev1", second=0, **changes):
    row = {
        "$type": "network.bsky.jetstream.subscribeEvents#commit",
        "did": bs.DID,
        "collection": "app.bsky.feed.post",
        "seq": seq,
        "time": f"2026-12-28T08:00:{second:02}.123456Z",
        "operation": operation,
        "rev": rev,
        "rkey": "post1",
    }
    if operation != "delete":
        row["cid"] = "cid" + rev
        row["record"] = {
            "$type": "app.bsky.feed.post",
            "text": "Synthetic report",
            "createdAt": "2026-12-28T03:00:00.101-05:00",
            "langs": ["en"],
            "embed": {"uri": "https://example.org/untrusted"},
        }
    row.update(changes)
    return {"$type": "message", "payload": row}


class ProtocolTests(unittest.TestCase):
    def test_pinned_public_identity(self):
        ok = {"did": bs.DID, "handle": "reuters.com"}
        with patch.object(bs, "urlopen", return_value=BytesIO(json.dumps(ok).encode())) as get:
            bs.verify_identity()
            get.assert_called_once_with(bs.PROFILE, timeout=8)
        for other in (dict(ok, did="did:other"), dict(ok, handle="other.example")):
            with patch.object(bs, "urlopen", return_value=BytesIO(json.dumps(other).encode())):
                with self.assertRaisesRegex(ValueError, "IDENTITY"):
                    bs.verify_identity()
        with patch.object(bs, "urlopen", return_value=BytesIO(b"x" * (bs.MAX_BYTES + 1))):
            with self.assertRaisesRegex(ValueError, "TOO_LARGE"):
                bs.verify_identity()

    def test_url_restricts_author_and_post_collection(self):
        url = urlsplit(bs.subscription_url())
        self.assertEqual(url.hostname, "jetstream.us-east.bsky.network")
        self.assertEqual(url.path, "/xrpc/network.bsky.jetstream.subscribeEvents")
        self.assertEqual(
            parse_qs(url.query),
            {
                "collections": ["app.bsky.feed.post"],
                "kinds": ["commit"],
                "dids": ["did:plc:jbvnehrrdqoulco4rf5gxg5r"],
            },
        )
        with self.assertRaises(ValueError):
            bs.subscription_url("arbitrary.example")
        with self.assertRaises(ValueError):
            bs.subscription_url(cursor=True)

    def test_fields_timestamps_and_versions(self):
        created, seq = bs.decode(json.dumps(event()).encode())
        self.assertEqual(seq, 81)
        self.assertEqual(created["uid"], f"at://{bs.DID}/app.bsky.feed.post/post1")
        self.assertEqual(created["url"], "https://bsky.app/profile/reuters.com/post/post1")
        self.assertEqual(created["published_ms"], T0 // 1000 + 101)
        self.assertEqual(created["stream_us"], T0 + 123456)
        self.assertEqual(created["language"], "en")
        self.assertNotIn("embed", created)
        edited, _ = bs.decode(json.dumps(event(82, operation="update", rev="rev2")))
        deleted, _ = bs.decode(event(83, operation="delete", rev="rev3", second=3))
        self.assertEqual([created["uid"], edited["uid"]], [deleted["uid"]] * 2)
        self.assertEqual(
            (edited["operation"], edited["rev"], edited["cid"]), ("UPDATE", "rev2", "cidrev2")
        )
        self.assertEqual((deleted["operation"], deleted["text"]), ("DELETE", ""))
        self.assertEqual(deleted["published_ms"], T0 // 1000 + 3123)
        self.assertNotIn("cid", deleted)

    def test_other_events_ignored_and_malformed_commits_rejected(self):
        for frame in (event(did="other"), event(collection="other"), event(**{"$type": "identity"})):
            self.assertIsNone(bs.decode(frame))
        for frame in (
            b"not json",
            {},
            event(seq=True),
            event(seq=-1),
            event(time="2026-10-19"),
            event(operation="unknown"),
            event(record=None),
            event(cid=None),
            event(rkey="../other"),
        ):
            with self.assertRaises(ValueError):
                bs.decode(frame)
        for text in (" ", "x" * 4097, "\ud800"):
            frame = event()
            frame["payload"]["record"]["text"] = text
            with self.assertRaises(ValueError):
                bs.decode(frame)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def drive(self, *attempts, checkpoint=None, emit=None):
        self.urls = []
        self.log = []

        async def stream(url):
            self.urls.append(url)
            for frame in attempts[len(self.urls) - 1]:
                if isinstance(frame, Exception):
                    raise frame
                yield frame
            raise asyncio.CancelledError

        with (
            patch.object(bs, "_listen", stream),
            patch.object(bs.time, "time_ns", return_value=(T0 + 5_000_000) * 1000),
            patch.object(bs.asyncio, "sleep") as sleep,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await bs.consume(checkpoint, emit or (lambda *args: self.log.append(args)))
        self.sleeps = [call.args[0] for call in sleep.call_args_list]
        if emit:
            return
        self.stories = [(p, cp) for kind, _, p, cp in self.log if kind == "story"]
        self.health = [(p["status"], p["reason"]) for kind, _, p, _ in self.log if kind == "health"]
        self.assertTrue(all(source == "reuters" for _, source, _, _ in self.log))
        return json.loads(json.dumps(next(cp for *_, cp in reversed(self.log) if cp)))

    async def test_inclusive_resume_and_cross_node_rewind(self):
        cp = await self.drive(
            [None, event(), bs._Offline("disconnect")],
            [None, event(), bs._Offline("disconnect")],
            [
                None,
                event(4),
                event(5, operation="update", rev="rev2", second=1),
                event(6, operation="delete", rev="rev3", second=8),
                bs._HEARTBEAT,
            ],
        )
        self.assertEqual(
            self.urls,
            [
                bs.subscription_url(),
                bs.subscription_url("east", 81),
                bs.subscription_url("west", T0 + 123456 - 10_000_000),
            ],
        )
        self.assertEqual([p["operation"] for p, _ in self.stories], ["CREATE", "UPDATE", "DELETE"])
        self.assertEqual([p["backfill"] for p, _ in self.stories], [True, True, False])
        self.assertEqual(cp["sequences"], {"east": 81, "west": 6})
        self.assertEqual(cp["recovery"], "time")
        self.assertEqual(self.health.count(("ok", "overlap")), 2)
        self.assertEqual(self.health[-1], ("ok", "pong"))
        self.assertLess(self.sleeps[0], self.sleeps[1])
        await self.drive([None, event(6, operation="delete", rev="rev3", second=8)], checkpoint=cp)
        self.assertEqual(self.urls, [bs.subscription_url("west", 6)])
        self.assertFalse(self.stories)

    async def test_rewind_keeps_cursor_until_last_revision(self):
        original = await self.drive([None, event(second=3)])
        earlier = event(1, rkey="older", rev="oldrev")
        cp = await self.drive(
            [bs._Offline("http_400", cursor_rejected=True)],
            [None, earlier, earlier, event(2, second=3)],
            checkpoint=original,
        )
        self.assertEqual(len(self.stories), 1)
        post, progress = self.stories[0]
        self.assertTrue(post["backfill"])
        self.assertEqual(progress["seq"], 81)
        self.assertEqual(cp["sequences"], {"east": 81, "west": 2})
        self.assertNotIn("gap", [s for s, _ in self.health])

    async def test_first_disconnect_before_any_post(self):
        cp = await self.drive([None, bs._HEARTBEAT])
        self.assertIsNone(cp["seq"])
        await self.drive([None, event()], checkpoint=cp)
        self.assertEqual(self.urls, [bs.subscription_url("east", cp["stream_us"] - 10_000_000)])
        self.assertTrue(self.stories[0][0]["backfill"])

    async def test_missing_anchor_bad_frame_and_expired_cursor_are_explicit_gaps(self):
        original = await self.drive([None, event()])
        await self.drive([None, "broken", event(90, rev="rev2", second=8)], checkpoint=original)
        self.assertIn(("gap", "invalid_frame"), self.health)
        self.assertIn(("gap", "missing_overlap"), self.health)
        rejected = bs._Offline("http_400", cursor_rejected=True)
        cp = await self.drive([rejected], [rejected], [None], checkpoint=original)
        self.assertIn(("gap", "cursor_unavailable"), self.health)
        self.assertNotIn("cursor", self.urls[-1])
        self.assertIsNone(cp["seq"])
        self.assertEqual(original["seq"], 81)

    async def test_durable_write_failure_not_treated_as_a_socket_error(self):
        cp = await self.drive([None, event()])

        def fail(kind, source, payload, progress):
            if kind == "story":
                raise OSError("disk full")

        with self.assertRaisesRegex(OSError, "disk full"):
            await self.drive([None, event(), event(82, rev="rev2")], checkpoint=cp, emit=fail)
        self.assertEqual(cp["seq"], 81)
        self.assertEqual(len(self.urls), 1)

    async def test_sqlite_abort_and_restart_replay_the_unwritten_revision(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "news.db"
            edited = event(82, operation="update", rev="rev2")
            with Store(path, create=True) as store:
                await self.drive([None, event()], emit=store.emit)
                store.db.execute("""
                    CREATE TEMP TRIGGER abort_story AFTER INSERT ON receipts
                    WHEN NEW.kind = 'story' BEGIN SELECT RAISE(ABORT, 'disk error'); END
                """)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "disk error"):
                    await self.drive(
                        [None, event(), edited], checkpoint=store.checkpoint(), emit=store.emit
                    )
                self.assertEqual(store.checkpoint()["seq"], 81)
            with Store(path) as store:
                await self.drive(
                    [None, event(), edited], checkpoint=store.checkpoint(), emit=store.emit
                )
                self.assertEqual(store.checkpoint()["seq"], 82)
                rows = store.db.execute(
                    "SELECT body FROM receipts WHERE kind='story' ORDER BY seq"
                ).fetchall()
                self.assertEqual(
                    [json.loads(row[0])["payload"]["rev"] for row in rows], ["rev1", "rev2"]
                )
                self.assertNotIn("Synthetic report", rows[0][0])

    async def test_heartbeat_only_after_three_pongs(self):
        async def ping():
            return asyncio.sleep(0)

        ws = SimpleNamespace(ping=AsyncMock(side_effect=ping))
        with patch.object(bs, "_PING_SECONDS", 0):
            async with aclosing(bs._frames(ws)) as frames:
                self.assertIs(await anext(frames), bs._HEARTBEAT)
        self.assertEqual(ws.ping.await_count, 3)

    @unittest.skipUnless(importlib.util.find_spec("websockets"), "optional live dependency")
    async def test_identity_failure_never_subscribes_and_disconnect_cleans_up(self):
        client = MagicMock()
        ws = client.return_value.__aenter__.return_value
        ws.subprotocol = bs.PROTOCOL
        ws.recv = AsyncMock(side_effect=[event(), ConnectionAbortedError()])
        with (
            patch("websockets.asyncio.client.connect", client),
            patch.object(bs, "verify_identity") as check,
        ):
            check.side_effect = ValueError("mismatch")
            with self.assertRaisesRegex(bs._Offline, "identity_"):
                await anext(bs._listen("url"))
            client.assert_not_called()
            check.side_effect = None
            stream = bs._listen("url")
            self.assertIsNone(await anext(stream))
            self.assertEqual(await anext(stream), event())
            with self.assertRaises(bs._Offline):
                await anext(stream)
            self.assertEqual(client.call_args.kwargs["subprotocols"], ["xrpc.v1.json"])
            self.assertEqual(client.call_args.kwargs["max_size"], bs.MAX_BYTES)
            client.return_value.__aexit__.assert_awaited_once()
