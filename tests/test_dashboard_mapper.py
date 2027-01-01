"""Every API response must opt fields in, including nested records."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase

from fly.dashboard import mapper
from fly.dashboard.decision_index import DecisionIndex, _Row


def tagged(**fields):
    return dict(fields, internal={"prompt": "NEVER_SEND"})


class DashboardContracts(TestCase):
    def setUp(self):
        self.index = DecisionIndex()
        self.row = _Row(
            "d-" + "a" * 64,
            1234567890000,
            "定时唤醒",
            "WAIT",
            False,
            "等" * 50,
            "执行失败",
            tokens_in=0,
            tokens_out=0,
        )
        self.index._put(self.row)

    def test_decision_list_limits_all_filters_to_the_same_latest_100(self):
        t = self.row.at
        old_link = self.index.link(self.row.id)
        for i in range(1, 131):
            # Two decisions share a millisecond at the cutoff.
            action = "OPEN" if i <= 31 else "REVIEW" if i == 32 else "WAIT"
            self.index._put(replace(
                self.row, id=f"d-{i:064x}", at=t + i // 2, action=action,
                success=i != 30, tokens_in=1,
            ))

        first = mapper.decisions(self.index.page(), self.index)
        self.assertEqual(first["counts"], dict(all=100, trades=1, REVIEW=1, WAIT=98, issues=0))
        self.assertEqual(len(first["rows"]), 20)
        self.assertEqual(self.index.page("trades")["rows"][0]["id"], f"d-{31:064x}")
        self.assertEqual(self.index.page(since=t + 16)["total"], 99)
        self.assertEqual(self.index.page(until=t + 15)["rows"], [])
        last = self.index.page(page=999)
        self.assertEqual((last["page"], len(last["rows"])), (5, 20))
        self.assertEqual(last["rows"][-1]["id"], f"d-{31:064x}")

        # A frozen page excludes new arrivals without resurrecting older records.
        self.index._put(replace(self.row, id="d-" + "b" * 64, at=t + 66, success=True))
        frozen = self.index.page(page=5, until=first["until"])
        self.assertEqual((frozen["total"], len(frozen["rows"])), (99, 19))
        self.assertEqual(frozen["rows"][-1]["id"], f"d-{32:064x}")
        self.assertEqual(self.index.page("trades")["total"], 0)
        self.assertEqual(self.index.detail(old_link)["id"], self.row.id)
        usage = self.index.usage(t + 66)
        self.assertEqual((usage["count"], usage["reviews"], usage["monthTokens"]), (131, 1, 130))

    def test_recent_categories_merge_late_reviews_once_and_restore_displaced_rows(self):
        self.index._plan_mode = True
        t = self.row.at
        for i in range(1, 1001):
            self.index._put(replace(self.row, id=f"d-{i:064x}", at=t + i, stage="PLAN", success=True))
        for i in range(200):
            self.index._put(replace(self.row, id=f"review-{i+2000:064x}", at=t + i,
                                    action="REVIEW", stage="REVIEW", success=True))
        self.assertEqual(self.index.page("PLAN")["total"], 100)
        self.assertEqual(self.index.page("REVIEW")["total"], 0)
        self.assertEqual(self.index.usage(t)["reviews"], 200)
        review = replace(self.row, id="review-" + "b" * 64, at=t + 1100, action="REVIEW", stage="REVIEW")
        self.index._put(review)
        self.assertEqual(self.index.page("PLAN")["total"], 99)
        self.assertEqual(self.index.page("issues")["rows"][0]["id"], review.id)
        categories = self.index._keys
        self.assertTrue(all(len(keys) <= 100 for keys in categories.values()))
        self.index._put(replace(review, tokens_in=11))
        self.assertEqual(self.index.page("REVIEW")["rows"][0]["tokens"], 11)
        self.assertIs(self.index._keys, categories)
        self.index._put(replace(review, at=t + 500, tokens_in=11))
        self.assertEqual(self.index.page("PLAN", 5)["rows"][-1]["at"], t + 901)
        self.assertFalse(self.index.page("issues")["rows"])
        self.assertEqual(self.index.usage(t)["reviews"], 201)
        self.assertEqual(self.index.usage(t)["monthTokens"], 11)

    def test_late_empty_bills_do_not_displace_the_oldest_visible_decision(self):
        t = self.row.at
        for i in range(1, 100):
            self.index._put(replace(self.row, id=f"d-{i:064x}", at=t + i, success=True))
        before = self.index.page(page=5)
        version = self.index.version
        cid = "d-" + "b" * 64
        rid = "review-" + "c" * 64
        self.index._pending = (cid, t + 100, "条件触发", True, "deepseek", 1, "", False, None, False)
        self.index._finish(None, 1, dict(
            command_id=cid, snapshot_id=cid[2:], model="deepseek", snapshot_ms=t + 100,
            reason="EMPTY", outcome="REJECTED", billing_status="NO_RECEIPT",
        ))
        self.assertEqual(self.index.usage(t)["monthTokens"], 0)
        self.index._review(rid, t + 101, status="EMPTY")
        usage = dict(input_tokens=4481, output_tokens=198, cache_hit_tokens=1408, reasoning_tokens=198)
        for key in (rid, cid, cid):
            self.index._bill(self.index._rows[key], dict(billing_status="EMPTY", usage=usage))
            self.assertIsNone(self.index.detail(key))
        self.assertEqual(self.index.usage(t), dict(count=101, reviews=1, monthTokens=9358, projected=None))
        self.assertEqual(self.index.page(page=5), before)
        self.assertEqual(self.index.version, version)

    def test_timeout_without_usage_preserves_known_monthly_tokens(self):
        day = 86_400_000
        t = self.row.at
        self.index._started = t
        known = replace(self.row, tokens_in=300000, tokens_out=169814)
        self.index._put(known)
        timeout = replace(self.row, id="d-" + "b" * 64, at=t + 1, action="ERROR", success=False)
        self.index._bill(timeout, dict(model="deepseek", billing_status="REPLY_TIMEOUT", usage=None))
        usage = self.index.usage(t + day)
        page = dict(rows=[], counts={}, page=1, summary={})
        self.assertEqual(
            mapper.positions(page, tagged(**usage), 0, "i")["usage"],
            dict(count=2, reviews=0, monthTokens=469814, projected=usage["projected"]),
        )
        self.index._put(replace(known, tokens_in=300500))
        self.assertEqual(self.index.usage(t + day)["monthTokens"], 470314)
        self.index._put(replace(timeout, tokens_in=1000, tokens_out=250))
        settled = self.index.usage(t + day)
        self.assertNotIn("missingUsage", settled)
        self.assertEqual(settled["monthTokens"], 471564)
        self.assertIsNotNone(settled["projected"])

    def test_header_stream_control_and_receipt(self):
        raw = tagged(
            mode="RUNNING",
            revision=1,
            online=True,
            pending="cancel",
            error=None,
            target=None,
            manual={"plan": "NEVER_SEND"},
        )
        control = mapper.control(raw, "session")
        self.assertNotIn("NEVER_SEND", repr(control))
        self.assertEqual(
            mapper.receipt(raw, "session"),
            dict(ok=True, control=dict(mode="RUNNING", revision=1, pending="cancel", token="session")),
        )
        snapshot = tagged(
            strategy="aggressive",
            model="mock",
            accountVersion=7,
            now=12,
            control=tagged(**control),
            health=tagged(book="正常"),
            versions=tagged(positions="p", inventory="i", decisions="d"),
        )
        quote = tagged(
            id="1",
            seq=3,
            row=tagged(price=None, pnl=None, notional=None),
            summary=tagged(equity=None, available=None, unrealized=None),
        )
        for view in ("positions", "decisions", None):
            info = mapper.status(snapshot, quote, view)
            self.assertNotIn("NEVER_SEND", repr(info))
            self.assertEqual("quote" in info, view == "positions")
            self.assertEqual(info["control"], control)
            if view == "positions":
                self.assertIsNone(info["quote"]["row"]["price"])
                self.assertIsNone(mapper.status(snapshot, None, view)["quote"])
            self.assertEqual(
                set(info.get("versions", {})),
                {"positions", "inventory"} if view == "positions" else {"decisions"} if view else set(),
            )

    def test_position_list_detail_and_confirmation(self):
        active = tagged(
            id="p",
            status="held",
            qty=1,
            side="LONG",
            stop=2,
            accountVersion=0,
            progress=tagged(qty=2, filled=1),
            orders=["NEVER_SEND"],
        )
        closed = dict(active, status="closed")
        page = tagged(rows=[active, closed], counts=tagged(all=2), page=1, summary=tagged(holding=1))
        result = mapper.positions(page, tagged(count=0), 8, "i")
        self.assertNotIn("NEVER_SEND", repr(result))
        self.assertEqual(result["rows"][0]["progress"], dict(qty=2, filled=1))
        self.assertTrue({"stop", "progress", "accountVersion"}.isdisjoint(result["rows"][1]))
        self.assertEqual(result["usage"], dict(count=0))
        inventory = SimpleNamespace(rows={"p": active}, current="p", stats=tagged(pending=1))
        self.assertEqual(
            mapper.exposure(inventory, 7),
            dict(accountVersion=7, pending=1, position=dict(side="LONG", qty=1)),
        )
        payload = tagged(
            orders=[
                tagged(id="c", action="ADD", cancelable=False, cancelling=True),
                tagged(id="d", action="TP", cancelable=False, cancelling="NEVER_SEND", submitting=1),
                tagged(id="e", action="OPEN", cancelable=True, submitting=True),
            ],
            fills=[
                tagged(id="c", qty=1, decisionId=self.row.id, commandId="NEVER_SEND"),
                tagged(id="b", qty=2, decisionId="no-longer-retained", fillId="NEVER_SEND"),
            ],
            realized=0,
        )
        detail = mapper.position(payload, self.index, "i")
        self.assertNotIn("NEVER_SEND", repr(detail))
        self.assertEqual(
            detail,
            dict(
                inventory="i",
                orders=[
                    dict(action="ADD", id="c", cancelable=False, cancelling=True),
                    dict(action="TP", id="d", cancelable=False),
                    dict(action="OPEN", id="e", cancelable=True, submitting=True),
                ],
                fills=[dict(id="c", qty=1, decisionId="a" * 12), dict(id="b", qty=2)],
                realized=0,
            ),
        )

    def test_decisions_keep_false_and_zero_omit_missing_and_private_data(self):
        page = self.index.page()
        page["rows"][0].update(
            tagged(
                reason="NEVER_SEND",
                model="NEVER_SEND",
                qty=42,
                side=None,
                leverage={"private": "NEVER_SEND"},
            )
        )
        result = mapper.decisions(page, self.index)
        self.assertNotIn("NEVER_SEND", repr(result))
        self.assertEqual(
            result["rows"],
            [
                dict(
                    id="a" * 12,
                    at=self.row.at,
                    trigger="定时唤醒",
                    action="WAIT",
                    tokens=0,
                    success=False,
                    summary="等" * 23 + "…",
                )
            ],
        )
        raw = self.index.detail("a" * 12)
        raw.update(tagged(positionId="orphan", summary="NEVER_SEND"))
        detail = mapper.decision(raw, {})
        self.assertNotIn("NEVER_SEND", repr(detail))
        self.assertNotIn("positionId", detail)
        self.assertEqual(detail["reason"], "等" * 50)
        self.assertEqual(detail["inputTokens"], 0)
        self.assertEqual(detail["outputTokens"], 0)

    def test_ambiguous_old_short_link_never_resolves_to_another_decision(self):
        old = self.index.link(self.row.id)
        self.assertEqual(self.index.detail(old)["id"], self.row.id)
        other = replace(self.row, id="d-" + "b" * 52 + old, reason="另一条")
        self.index._put(other)
        self.assertIsNone(self.index.detail(old))
        for cid in [self.row.id, other.id]:
            self.assertEqual(self.index.link(cid), cid)
            self.assertEqual(self.index.detail(cid)["id"], cid)
