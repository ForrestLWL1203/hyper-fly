"""Hyperliquid compact L2 updates over synthetic public frames."""

import base64
import json
import unittest
import zlib

from fly.market.sources import hyperliquid as hl
from tests.market.test_sources import T, hl_book, validate_output


def l2(**data):
    return dict(channel="l2", data=data)


def full():
    data = hl_book()["data"]
    data["levels"][0].extend([dict(px="50098", sz="5"), dict(px="50096", sz="6")])
    return l2(s=data)


def diff(**extra):
    return {
        **dict(
            c="BTC",
            t=T + 1,
            r=[[0, 2], []],
            l=[[dict(p="50099.5", s="4"), dict(p="50096", s="9")], [dict(p="50100.2", s="7")]],
        ),
        **extra,
    }


def compressed(d):
    return zlib.compress(json.dumps(d).encode(), wbits=-15)


def b64(raw):
    return base64.b64encode(raw).decode()


class CompactBook(unittest.TestCase):
    def setUp(self):
        self.d = hl.Decoder()

    def test_snapshot_indexed_updates_and_replay(self):
        snapshot = self.d.decode(full())
        update = self.d.decode(l2(u=diff()))
        self.assertEqual(
            update[0][2],
            dict(
                book_id=f"hl:{T + 1}",
                bids=[["50099.5", "4"], ["50099", "2"], ["50096", "9"]],
                asks=[["50100.2", "7"], ["50101", "0.1"]],
            ),
        )
        self.assertEqual(snapshot[0][2]["bids"][0][0], "50100")
        self.assertEqual(self.d.decode(l2(c=b64(compressed(diff())))), [])
        next_diff = diff(t=T + 2, r=[[], [1]], l=[[], [dict(p="50101.50", s="4.2")]])
        out = self.d.decode(l2(c=b64(compressed(next_diff))))
        self.assertEqual(out[0][2]["asks"], [["50100.2", "7"], ["50101.5", "4.2"]])
        validate_output("hl", snapshot + update + out)

    def test_reject_nonatomic_or_stale_changes_reset_and_require_snapshot(self):
        cases = [
            diff(c="ETH"),
            diff(t=T - 1),
            diff(t=T),
            diff(r=[[0, 0], []]),
            diff(r=[[1, 4], []]),
            diff(r=[[True], []]),
            diff(r=[[-1], []]),
            diff(l=[[dict(p="50099.5", s="0")], []]),
            diff(l=[[dict(p="50098", s="1"), dict(p="50098.0", s="2")], []]),
            diff(l=[[], [dict(p="49999", s="8")]]),
            diff(l=[[], []], r=[[], [0]]),
            diff(l=[[], [dict(p="1", s="1")] * 21]),
        ]
        for bad in cases:
            with self.subTest(bad):
                self.d.decode(full())
                with self.assertRaises(ValueError):
                    self.d.decode(l2(u=bad))
                with self.assertRaisesRegex(ValueError, "NEEDS_SNAPSHOT"):
                    self.d.decode(l2(u=diff()))

    def test_deflate_is_bounded_uses_raw_stream_and_rejects_trailing_bytes(self):
        raw = compressed(diff())
        for corrupt in [
            "!bad",
            b64(raw[:-1]),
            b64(raw + b"trailing"),
            b64(zlib.compress(json.dumps(diff()).encode())),
            b64(compressed(dict(text="x" * (hl.MAX_DIFF + 1)))),
        ]:
            self.d.decode(full())
            with self.assertRaisesRegex(ValueError, "COMPRESSED_DIFF"):
                self.d.decode(l2(c=corrupt))
            with self.assertRaisesRegex(ValueError, "NEEDS_SNAPSHOT"):
                self.d.decode(l2(u=diff()))

    def test_single_variant_and_same_time_conflict(self):
        self.d.decode(full())
        with self.assertRaisesRegex(ValueError, "INVALID_L2"):
            self.d.decode(l2(u=diff(), s=full()["data"]["s"]))
        self.d.decode(full())
        self.d.decode(l2(u=diff()))
        with self.assertRaisesRegex(ValueError, "CLOCK_REGRESSED"):
            self.d.decode(l2(u=diff(r=[[], []])))
