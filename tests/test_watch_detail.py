"""Watch evidence belongs in accepted decision details, never in list fields."""

from unittest import TestCase

from fly.dashboard.decisions import _wake_detail, _wake_info


class WatchDetailTests(TestCase):
    def test_pending_evidence_is_distinct_from_the_observed_price(self):
        for check, name in (("flow", "主动成交"), ("depth", "盘口深度"), ("oi", "持仓量")):
            with self.subTest(check=check):
                level = dict(metric="price", direction="LONG", check=check)
                hit = dict(level, reason="watch", operator=">=", threshold="48900",
                           observed="48901", path=["48750", "48900"])
                _, touch = _wake_info(dict(reasons=["watch"], observations=[hit]))
                self.assertEqual(touch, f"本次触发 候选多 成交价≤$48750 → ≥$48900，实际 $48901，需核对{name}。")
                watch = dict(level, direction="SHORT", operator=">=", value="49180")
                result = dict(action="WAIT", outcome="ACCEPTED", watch=[watch])
                self.assertEqual(_wake_detail(touch, True, result),
                                 touch + f"下次提醒 候选空 成交价≥$49180（单次触价），需核对{name}。")

    def test_skips_are_explained_only_for_accepted_idle_waits(self):
        notes = dict(watch_skipped=dict(incomplete=1, split=2, reviewed=3))
        result = dict(action="WAIT", outcome="APPROVED", notes=notes)
        self.assertEqual(_wake_detail("", True, result),
                         "未设提醒（1 项缺少方向或核对内容，2 项疑似拆分同一价格路径，3 项同向提醒已复核）。")
        malformed = dict(result, notes=dict(watch_skipped=dict(format=2, path=1, price=1)))
        self.assertEqual(_wake_detail("", True, malformed),
                         "未设提醒（2 项提醒格式无效，1 项价格顺序无效，1 项提醒价格无效）。")
        self.assertEqual(_wake_detail("旧记录。", False, result), "旧记录。")
        for change in (dict(outcome="REJECTED"), dict(action="OPEN"), dict(notes={})):
            self.assertEqual(_wake_detail("旧记录。", True, dict(result, **change)), "旧记录。")

    def test_untrusted_checks_and_counts_do_not_reach_the_detail(self):
        level = dict(metric="mark", operator=">=", value="48500")
        result = dict(action="WAIT", outcome="ACCEPTED", watch=[level])
        original = "下次提醒 标记价≥$48500（单次触价）。"
        self.assertEqual(_wake_detail("", True, result), original)
        for bad in ("private", 0, 65, True, 1.5, [], {}, None):
            notes = dict(watch_skipped=dict(private=2, incomplete=bad))
            changed = dict(result, watch=[dict(level, check=bad)], notes=notes)
            self.assertEqual(_wake_detail("", True, changed), original)
        result["notes"] = dict(watch_skipped=dict(private=3, reviewed=64, split="private"))
        self.assertEqual(_wake_detail("", True, result), original + "未设提醒（64 项同向提醒已复核）。")
