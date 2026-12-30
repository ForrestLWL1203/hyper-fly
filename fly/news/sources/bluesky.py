"""One public Reuters feed. Jetstream nodes are replicas, never independent reports."""

import asyncio
import json
import random
import re
import time
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import urlopen

from fly import diagnostics

HANDLE = "reuters.com"
DID = "did:plc:jbvnehrrdqoulco4rf5gxg5r"
COLLECTION = "app.bsky.feed.post"
METHOD = "network.bsky.jetstream.subscribeEvents"
PROTOCOL = "xrpc.v1.json"
PROFILE = f"https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor={HANDLE}"
MAX_BYTES = 256 * 1024
OVERLAP_US = 10_000_000


def verify_identity():
    """Verify the public AppView returns the pinned pair before opening a subscription."""
    with urlopen(PROFILE, timeout=8) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("PROFILE_TOO_LARGE")
    profile = json.loads(data)
    if not isinstance(profile, dict) or profile.get("did") != DID or profile.get("handle") != HANDLE:
        raise ValueError("REUTERS_IDENTITY_MISMATCH")


def subscription_url(node="east", cursor=None):
    if node not in ("east", "west"):
        raise ValueError("INVALID_NODE")
    query = dict(collections=COLLECTION, dids=DID, kinds="commit")
    if cursor is not None:
        if type(cursor) is not int or cursor <= 0:
            raise ValueError("INVALID_CURSOR")
        query["cursor"] = cursor
    return f"wss://jetstream.us-{node}.bsky.network/xrpc/{METHOD}?{urlencode(query)}"


def _micros(value):
    if not isinstance(value, str):
        raise ValueError("MISSING_TIME")
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None or stamp.year < 2000:
        raise ValueError("INVALID_TIME")
    return (stamp - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)


def _token(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9._:~-]{1,256}", value)
        or value in (".", "..")
    ):
        raise ValueError("INVALID_IDENTIFIER")
    return value


def decode(frame: str | bytes | dict) -> tuple[dict, int] | None:
    """Return the allow-listed post revision and node-local seq. Ignore unrelated events."""
    if not isinstance(frame, dict):
        frame = json.loads(frame)
    if not isinstance(frame, dict) or not isinstance(frame.get("payload"), dict):
        raise ValueError("INVALID_ENVELOPE")
    event = frame["payload"]
    if (
        event.get("$type") != METHOD + "#commit"
        or event.get("did") != DID
        or event.get("collection") != COLLECTION
    ):
        return None
    operation = event.get("operation")
    seq = event.get("seq")
    if operation not in ("create", "update", "delete") or type(seq) is not int or not 0 < seq < 2**63:
        raise ValueError("INVALID_COMMIT")
    key = _token(event.get("rkey"))
    stream_us = _micros(event.get("time"))
    post = dict(
        uid=f"at://{DID}/{COLLECTION}/{key}",
        url=f"https://bsky.app/profile/{HANDLE}/post/{key}",
        operation=operation.upper(),
        rev=_token(event.get("rev")),
        stream_us=stream_us,
        published_ms=stream_us // 1000,
        text="",
    )
    if operation != "delete":
        record = event.get("record")
        if not isinstance(record, dict) or record.get("$type") != COLLECTION:
            raise ValueError("INVALID_POST")
        text = record.get("text")
        # A link card may contain the only headline. Ignore descriptions and URLs.
        embed = record.get("embed")
        if (
            isinstance(text, str)
            and not re.sub(r"https?://\S+", "", text).strip()
            and isinstance(embed, dict)
        ):
            card = embed.get("external")
            if embed.get("$type") == "app.bsky.embed.external" and isinstance(card, dict):
                text = card.get("title")
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise ValueError("INVALID_POST_TEXT")
        text.encode("utf-8")  # Reject lone surrogate escapes before the storage callback.
        langs = record.get("langs")
        if (
            isinstance(langs, list)
            and len(langs) == 1
            and isinstance(langs[0], str)
            and re.fullmatch("[a-z]{2,3}", langs[0])
        ):
            post["language"] = langs[0]
        post.update(
            text=text,
            published_ms=_micros(record.get("createdAt")) // 1000,
            cid=_token(event.get("cid")),
        )
    return post, seq


class _Offline(Exception):
    def __init__(self, reason, *, cursor_rejected=False):
        super().__init__(reason)
        self.cursor_rejected = cursor_rejected


_HEARTBEAT = object()
_PING_SECONDS = 20


async def _frames(ws):
    """Keep quiet and busy links observable without requiring regular Reuters posts."""
    loop = asyncio.get_running_loop()
    due = loop.time() + _PING_SECONDS
    pongs = 0
    while True:
        if loop.time() < due:
            try:
                async with asyncio.timeout_at(due):
                    frame = await ws.recv()
            except TimeoutError:
                if loop.time() < due:
                    raise
                continue
            yield frame
            continue
        async with asyncio.timeout(10):
            pong = await ws.ping()
            await pong
        pongs += 1
        due = loop.time() + _PING_SECONDS
        if pongs % 3 == 0:
            yield _HEARTBEAT


async def _listen(url):
    """Yield None at handshake, then frames. Keep storage errors out of the retry loop."""
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus, WebSocketException

    try:
        await asyncio.wait_for(asyncio.to_thread(verify_identity), timeout=10)
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        raise _Offline(f"identity_{type(exc).__name__}") from exc
    try:
        async with connect(
            url,
            subprotocols=[PROTOCOL],
            open_timeout=10,
            close_timeout=2,
            ping_interval=None,
            max_size=MAX_BYTES,
            max_queue=16,
        ) as ws:
            if ws.subprotocol != PROTOCOL:
                raise _Offline("protocol_mismatch")
            yield None
            async for frame in _frames(ws):
                yield frame
    except InvalidStatus as exc:
        code = exc.response.status_code
        raise _Offline(f"http_{code}", cursor_rejected=code in (400, 410, 416)) from exc
    except (OSError, WebSocketException) as exc:
        raise _Offline(type(exc).__name__) from exc
    raise _Offline("stream_closed")


def _cursor(checkpoint, node):
    if not checkpoint:
        return "live", None
    if checkpoint["node"] == node and checkpoint["seq"] is not None:
        return "seq", checkpoint["seq"]
    # A different region cannot use the old region's seq, even if it looks valid.
    return "time", checkpoint["stream_us"] - OVERLAP_US


class _Receiver:
    """Progress changes in memory only after the matching receipt is durable."""

    def __init__(self, checkpoint, emit):
        self.checkpoint = checkpoint or {}
        self.node = self.checkpoint.get("node", "east")
        self.emit = emit
        self.anchor = None

    def health(self, status, reason, progress=None):
        self.emit("health", "reuters", dict(status=status, reason=reason, node=self.node), progress)
        if reason != "pong" and status != "down":
            diagnostics.emit(
                "FEED_STATUS",
                "WARNING" if status == "gap" else "INFO",
                source="reuters",
                stream=self.node,
                status=status,
                reason=reason.upper(),
                throttle=status == "gap",
            )
        if progress is not None:
            self.checkpoint = progress

    def opened(self, mode):
        self.mode = mode
        self.opened_us = time.time_ns() // 1000
        recent = self.checkpoint.get("recent")
        self.anchor = recent[-1] if mode != "live" and recent else None
        if mode == "live":
            # A disconnect before the first post must still be recoverable.
            progress = dict(node=self.node, seq=None, stream_us=self.opened_us, recovery=mode)
            self.health("ok", "connected", progress)
        else:
            self.health("recovering" if self.anchor else "ok", mode)

    def receive(self, frame):
        if frame is _HEARTBEAT:
            self.health("recovering" if self.anchor else "ok", "pong")
            return
        try:
            decoded = decode(frame)
        except (ValueError, RecursionError):
            self.health("gap", "invalid_frame")
            return
        if decoded is None:
            return
        post, seq = decoded
        post["backfill"] = post["stream_us"] < self.opened_us
        version = post["uid"] + "/" + post["rev"]
        cp = self.checkpoint
        recent = cp.get("recent", [])
        if cp["node"] == self.node and cp["seq"] is not None:
            if seq < cp["seq"] or (seq == cp["seq"] and not self.anchor):
                return
        if version != self.anchor and version in recent:
            return
        if self.anchor and version != self.anchor:
            # Time rewind can uncover earlier revisions. Persist them as history
            # without regressing the cursor during the search for our last revision.
            if self.mode == "time" and post["stream_us"] < cp["stream_us"]:
                post["backfill"] = True
                history = {**cp, "recent": recent[-15:-1] + [version, self.anchor]}
                self.emit("story", "reuters", post, history)
                self.checkpoint = history
                return
            self.health("gap", "missing_overlap")
            self.anchor = None
            self.health("ok", "resumed_after_gap")
        progress = dict(
            node=self.node,
            seq=seq,
            stream_us=post["stream_us"],
            recovery=self.mode,
            sequences={**cp.get("sequences", {}), self.node: seq},
            recent=recent if self.anchor else recent[-15:] + [version],
        )
        if self.anchor:
            self.anchor = None
            self.health("ok", "overlap", progress)
            return
        self.emit("story", "reuters", post, progress)
        self.checkpoint = progress


async def consume(checkpoint: dict | None, emit):
    """Run until cancelled. Synchronous emit must commit receipt + checkpoint atomically."""
    receiver = _Receiver(checkpoint, emit)
    failures = 0
    reset = False
    while True:
        mode, cursor = _cursor(None if reset else receiver.checkpoint, receiver.node)
        url = subscription_url(receiver.node, cursor)
        started = None
        try:
            async with aclosing(_listen(url)) as stream:
                async for frame in stream:
                    if frame is None:
                        started = time.monotonic()
                        receiver.opened(mode)
                        reset = False
                    else:
                        receiver.receive(frame)
        except _Offline as exc:
            # Adapted from Hyper-Echo hyper/execution/mirror/target_feed.py. A
            # successful handshake alone must not reset backoff on a flapping link.
            if started is not None and time.monotonic() - started >= 60:
                failures = 0
            receiver.health("down", str(exc))
            if cursor is not None and exc.cursor_rejected and mode == "time":
                receiver.health("gap", "cursor_unavailable")
                reset = True
            elif failures or (cursor is not None and exc.cursor_rejected):
                receiver.node = "west" if receiver.node == "east" else "east"
            delay = min(30, 2 ** min(5, failures) * random.uniform(0.9, 1.1))
            diagnostics.emit(
                "RECONNECT",
                "WARNING",
                source="bluesky",
                stream=receiver.node,
                reason=str(exc).upper(),
                attempt=failures + 1,
                retry_ms=int(delay * 1000),
            )
            await asyncio.sleep(delay)
            failures += 1
