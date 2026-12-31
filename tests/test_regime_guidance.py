"""Guidance must reach both deployed styles without replacing reviewed memory."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.decision.context import Texts
from fly.decision.wire import decode
from fly.review.brief import window
from fly.review.prompt import _card, render
from fly.review.protocol import style_for
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import STRATEGIES, payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_wire import HELD, ITEM, OPEN, WAIT, choice
from tests.test_runtime_session import Controlled


class RegimeGuidanceTests(TestCase):
    def test_seeds_are_distinct_and_valid_as_reviewed_guidance(self):
        roots = set()
        for name in STRATEGIES:
            root = Texts.read(trader=name).style
            self.assertEqual(root, style_for(root, strategy=name))
            self.assertNotIn("几十分钟到数小时", root)
            for detail in ("震荡", "短线", "趋势", "等待", "滑点", "止损", "止盈", "小时级"):
                self.assertIn(detail, root)
            roots.add(root)
        self.assertEqual(len(roots), len(STRATEGIES))

    def test_bias_and_horizon_are_visible_without_new_execution_fields(self):
        why = "趋势偏多｜小时级约2小时｜回踩前高守住，目标前阻力，止损在回踩低点外留波动空间"
        opening = dict(OPEN, why=why, basis_tf="1h", horizon_min=120)
        self.assertEqual(decode(choice(opening), ITEM), opening)
        held = dict(WAIT, why="震荡中性｜短线约45分钟｜边界未破，保留原保护", plan_state="valid")
        self.assertEqual(decode(choice(held), HELD), held)
        # Existing valid descriptions continue to work even without the title.
        self.assertEqual(decode(choice(WAIT), ITEM), WAIT)
        card = dict(count=1, held=True, style_hash="h", why=why)
        self.assertIn("回踩前高守住", _card("waits", card, 16)["why"])
        self.assertEqual(_card("waits", card, None)["why"], why)

    def test_upgrade_keeps_saved_style_and_reviews_actual_wait_boundaries(self):
        saved = "区间边界观察主动成交与价格反应。"
        for name in STRATEGIES:
            with self.subTest(name=name), TemporaryDirectory() as directory:
                path = Path(directory) / "paper.sqlite"
                with patch("fly.decision.context._strategy_system", return_value="旧固定模板"):
                    with Store(path, compact=True) as db:
                        old = LiveSession(
                            db, Controlled(db), start_ms=T, payload=payload(name),
                            texts=Texts.read(trader=name, saved_style=saved),
                        )
                        for row in stream(mark(0), book(0)):
                            old.add(row)
                        old.pulse(T + 1)
                        previous = old.worker.requests[0]
                        old.worker.answer("WAIT", next_min=15)
                        old.pulse(T + 10)
                        old.pulse(T + 11)
                        old.close(T + 100)
                with Store(path, compact=True) as db:
                    actor = LiveSession(
                        db, Controlled(db), start_ms=T + 200, payload=payload(name), resume=True
                    )
                    for row in stream(
                        mark(210, "45000"), book(210, "44999", "45001"),
                        trade(210, "t1", "0.02", "45000"),
                    ):
                        actor.add(row)
                    actor.pulse(T + 211)
                    request = actor.worker.requests[0]
                    self.assertNotEqual(previous["template_hash"], request["template_hash"])
                    self.assertEqual(previous["style_hash"], request["style_hash"])
                    system, root, _ = [m["content"] for m in request["messages"]]
                    self.assertIn(saved, root)
                    for detail in (
                        "上沿", "下沿", "持有周期", "触发仅复核", "能否到达", "止损后",
                        "整体偏多、偏空或中性", "短线或小时级及预计时长", "触发点与决策依据",
                        "1～4小时", "止盈止损距离", "无最低持有时间",
                        "10～20分钟短线", "独立于看盘周期和复核间隔", "无trigger的IOC",
                        "单根15m反向K线", "不足以减平或收紧止损", "勿只平移门槛",
                    ):
                        self.assertIn(detail, system)
                    self.assertNotIn("优先评估1～4小时", system)
                    self.assertNotIn("跨日", system)
                    why = "震荡中性｜短线约45分钟｜区间内部净空间有限，观察两侧边界"
                    actor.worker.answer(
                        "WAIT", why=why, review="看边缘受阻或突破",
                        next_min=15, watch=[
                            dict(metric="price", operator=">=", value="46000", direction="LONG", check="flow"),
                            dict(metric="price", operator="<=", value="43000", direction="SHORT", check="depth"),
                        ],
                    )
                    actor.pulse(T + 220)
                    actor.pulse(T + 221)
                    actor.close(T + 300)
                    self.assertTrue(db.verify())
                    review = render(window(db, preview=True))
                    instructions, data = [m["content"] for m in review["messages"]]
                    self.assertIn("区间回归和趋势延续", instructions)
                    self.assertIn("远端突破", instructions)
                    self.assertIn("止盈止损距离", instructions)
                    self.assertIn("平等评估10～20分钟短线和小时级", instructions)
                    self.assertIn("单根反向K线", instructions)
                    self.assertNotIn("优先1～4小时", instructions)
                    evidence = json.loads(data)
                    self.assertEqual(evidence["current_style"], saved)
                    self.assertIn(why, [case["why"] for case in evidence["entry_cases"]])
                    self.assertIn(
                        ["hl.price>=46000 LONG flow", "hl.price<=43000 SHORT depth"],
                        [case["watch_sample"] for case in evidence["entry_cases"]],
                    )
