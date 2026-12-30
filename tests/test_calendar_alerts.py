"""Local schedule windows, timer coalescing, and acknowledged release advice."""

from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fly.decision.calendar_alerts import CalendarAlerts, IMMINENT, LEAD, MINUTE
from fly.decision.context import Frozen, Texts, _trigger, freeze
from fly.decision.prompt import render
from fly.engine import step_group
from fly.market.core import Market
from fly.market.model import canonical
from fly.model import Event
from fly.news.schedule import import_calendar
from fly.replay import load_json
from tests.market.test_paper import SCRIPT


T = int(datetime(2026, 1, 15, 19, tzinfo=UTC).timestamp() * 1000)


def event(topic="CPI", when=T, **fields):
    return (
        dict(
            event_id=topic + ":2026-01",
            topic=topic,
            period="2026-01",
            local_time=None,
            timezone="America/New_York",
            scheduled_ms=when,
            status="SCHEDULED",
            revision=1,
            known_ms=T - 2 * LEAD,
            source="bls",
            url="https://example.org/",
        )
        | fields
    )


class CalendarFileTests(TestCase):
    def test_local_versions_and_stale_file_do_not_invent_release_or_erase_prior_window(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "calendar.json"
        row = dict(
            topic="CPI",
            period="2025-12",
            timezone="America/New_York",
            local_time="2026-01-15T14:00",
            url="https://www.bls.gov/schedule/news_release/cpi.htm",
        )
        import_calendar(path, [row], known_ms=T - LEAD, covered_until_ms=T + 40 * 86400000)
        update = T - IMMINENT
        import_calendar(path, [dict(row, local_time="2026-01-15T14:30")], known_ms=update)
        alerts = CalendarAlerts(path, start_ms=update - 1)
        before = alerts.for_decision(update - 1)
        self.assertEqual(before["revision"], 1)
        self.assertFalse(before["coverage_missing"])
        self.assertEqual(before["events"][0]["scheduled_ms"], T)
        self.assertFalse(alerts.poll(update, exposed=True))
        changed = alerts.for_decision(update)
        self.assertEqual(changed["revision"], 2)
        self.assertIn("改期", changed["lines"][0])
        self.assertEqual(changed["events"][0]["scheduled_ms"], T + 30 * MINUTE)
        self.assertEqual(before["events"][0]["scheduled_ms"], T)
        path.write_text("{broken", encoding="utf-8")
        self.assertTrue(alerts.poll(T + 15 * MINUTE, exposed=True))
        retained = alerts.for_decision(T + 15 * MINUTE)
        self.assertTrue(retained["coverage_missing"])
        self.assertEqual(retained["events"], changed["events"])


class CalendarTests(TestCase):
    def setUp(self):
        self.schedule = [event()]
        self.missing = False
        self.read = self.enterContext(patch("fly.decision.calendar_alerts._read", side_effect=self.view))
        self.alerts = CalendarAlerts("calendar", start_ms=T - LEAD - 1)

    def view(self, path, now):
        visible = {}
        changes = []
        for row in self.schedule:
            if row["known_ms"] <= now:
                visible[row["event_id"]] = row
            else:
                changes.append(row["known_ms"])
        return dict(
            events=list(visible.values()),
            checked_ms=T - 2 * LEAD,
            coverage_missing=self.missing,
            revision=max((e["revision"] for e in visible.values()), default=0),
            next_change_ms=min(changes, default=None),
        )

    def restore(self, now):
        saved = load_json(canonical(self.alerts.checkpoint()))
        self.alerts = CalendarAlerts("calendar", start_ms=now, saved=saved)

    def test_exact_boundaries_and_release_repeated_until_receipt(self):
        view = self.alerts.for_decision
        self.assertEqual(view(T - LEAD - 1)["lines"], [])
        early = view(T - LEAD)
        self.assertEqual(early["phase"], "APPROACHING")
        self.assertIn("240分钟", early["lines"][0])
        self.assertIn("2026-01-15 19:00:00 UTC", early["lines"][0])
        imminent = view(T - IMMINENT)
        self.assertEqual(imminent["phase"], "IMMINENT")
        self.assertIn("WAIT不撤单", imminent["lines"][0])
        self.assertIn("1秒", view(T - 1)["lines"][0])
        self.assertIn("实际结果未知", view(T)["lines"][0])
        end = T + 30 * MINUTE
        self.assertEqual(view(end - 1)["phase"], "OBSERVING")
        self.assertFalse(self.alerts.poll(end, exposed=True))
        urgent_view = view(end, normal=False)
        self.assertEqual(urgent_view["lines"], [])
        self.alerts.acknowledge(urgent_view)
        release = view(end)
        self.assertEqual(release["phase"], "ENDED")
        self.assertIn("不代表盘口稳定", release["lines"][0])
        self.assertIn("重新评估趋势与净收益空间", release["lines"][0])
        self.alerts.acknowledge(imminent)
        self.assertEqual(view(end + 1)["notice"], release["notice"])
        self.restore(end + 2)
        repeated = self.alerts.for_decision(end + 2)
        self.assertEqual(repeated["notice"], release["notice"])
        self.alerts.acknowledge(repeated)
        self.restore(end + 3)
        self.assertEqual(self.alerts.for_decision(end + 3)["lines"], [])

    def test_merge_release_and_press_conference_and_dedupe_wake_across_restart(self):
        self.schedule = [event("FOMC"), event("POWELL", T + 30 * MINUTE)]
        early = T - IMMINENT
        self.assertFalse(self.alerts.poll(early - 1, exposed=True))
        self.assertEqual(self.alerts.next_due_ms, early)
        (item,) = self.alerts.poll(early, exposed=True, next_review_ms=T)
        self.assertEqual(item["reason"], "CALENDAR_APPROACHING")
        self.assertIn("临近", _trigger(dict(at_ms=early, observations=[item]), {}, early)[0])
        self.assertFalse(self.alerts.poll(early, exposed=True))
        self.assertEqual(len(self.alerts.for_decision(early)["lines"]), 1)
        self.restore(T)
        self.assertFalse(self.alerts.poll(T + 15 * MINUTE, exposed=True))
        mixed = self.alerts.for_decision(T + 15 * MINUTE)
        self.assertEqual(mixed["phase"], "IMMINENT")
        self.assertIn("实际结果未知", mixed["lines"][0])
        self.assertIn("15分钟", mixed["lines"][0])
        self.assertEqual(self.alerts.for_decision(T + 30 * MINUTE)["phase"], "OBSERVING")
        final = self.alerts.for_decision(T + 90 * MINUTE)
        self.assertEqual(final["phase"], "ENDED")
        self.assertEqual({row["topic"] for row in final["events"]}, {"FOMC", "POWELL"})

    def test_no_extra_wake_when_flat_or_next_review_in_time(self):
        due = T - IMMINENT
        self.assertFalse(self.alerts.poll(due, exposed=False))
        self.assertFalse(self.alerts.poll(due + 1, exposed=True, next_review_ms=T - 1))
        self.assertFalse(self.alerts.poll(T - 1, exposed=True, next_review_ms=T - 1))
        self.alerts.for_decision(T - 1)
        self.assertFalse(self.alerts.poll(T, exposed=True))
        self.assertFalse(self.alerts.poll(T + 30 * MINUTE, exposed=True))
        self.assertEqual(self.read.call_count, 3)

    def test_imminent_wake_is_consumed_once_even_with_periodic_check_and_retiming(self):
        first = T - IMMINENT
        change = first + 3 * MINUTE
        second = T + 30 * MINUTE
        self.schedule.append(event(when=second, known_ms=change, revision=2))
        self.assertTrue(self.alerts.poll(first, exposed=True))
        self.alerts.for_decision(first, normal=False)
        self.restore(first + MINUTE)
        self.assertFalse(self.alerts.poll(first + MINUTE, exposed=True))
        self.assertFalse(self.alerts.poll(change, exposed=True))
        self.assertIn("改期", self.alerts.for_decision(change)["lines"][0])
        self.assertTrue(self.alerts.poll(second - IMMINENT, exposed=True))
        for left in (12, 9, 6, 3):
            t = second - left * MINUTE
            self.assertFalse(self.alerts.poll(t, exposed=True, next_review_ms=second))
            self.assertEqual(self.alerts.for_decision(t)["phase"], "IMMINENT")
        self.assertEqual(self.alerts.for_decision(second + 30 * MINUTE - 1)["phase"], "OBSERVING")
        end = self.alerts.for_decision(second + 30 * MINUTE)
        self.assertEqual(end["phase"], "ENDED")
        self.assertEqual(end["events"][0]["scheduled_ms"], second)
        self.assertNotIn("改期", end["lines"][0])
        self.alerts.acknowledge(end)
        self.assertFalse(self.alerts.for_decision(second + 30 * MINUTE + 1)["lines"])

    def test_safe_status_does_not_read_the_file_or_acknowledge(self):
        self.assertFalse(CalendarAlerts(None, start_ms=T).status()["enabled"])
        self.assertTrue(self.alerts.status()["enabled"])
        self.read.assert_not_called()
        self.alerts.for_decision(T)
        self.assertEqual(
            self.alerts.status(),
            dict(enabled=True, revision=1, checked_ms=T - 2 * LEAD, coverage_missing=False),
        )
        self.read.assert_called_once()
        self.restore(T + MINUTE)
        self.read.side_effect = OSError("bad file")
        self.assertIn("实际结果未知", self.alerts.for_decision(T + MINUTE)["lines"][0])
        self.assertEqual(self.alerts.status()["revision"], 1)
        self.assertTrue(self.alerts.status()["coverage_missing"])

    def test_future_revision_not_disclosed_even_when_known_exactly_at_old_deadline(self):
        revision = T - IMMINENT
        self.schedule.append(event(when=T + LEAD, known_ms=revision, revision=2))
        old = self.alerts.for_decision(revision - 10)
        self.assertEqual(old["events"][0]["revision"], 1)
        self.assertNotIn("next_change_ms", old)
        self.assertFalse(self.alerts.poll(revision, exposed=True))
        moved = self.alerts.for_decision(revision)
        self.assertIn("改期", moved["lines"][0])
        self.assertEqual(moved["events"][0]["revision"], 2)
        self.assertEqual(moved["events"][0]["known_ms"], revision)
        self.assertEqual(self.alerts.for_decision(T)["phase"], "APPROACHING")
        self.alerts.acknowledge(moved)
        self.assertTrue(self.alerts.poll(T + LEAD - IMMINENT, exposed=True))
        self.assertEqual(self.alerts.for_decision(T + LEAD + 30 * MINUTE)["phase"], "ENDED")

    def test_cancel_and_postpone_retract_seen_schedule_without_wake(self):
        for status, token in [("CANCELED", "取消"), ("POSTPONED", "新时刻待定")]:
            with self.subTest(status=status):
                self.schedule = [
                    event(),
                    event(when=None, known_ms=T - IMMINENT, revision=2, status=status),
                ]
                alerts = CalendarAlerts("calendar", start_ms=T - LEAD)
                alerts.for_decision(T - LEAD)
                self.assertFalse(alerts.poll(T - IMMINENT, exposed=True))
                notice = alerts.for_decision(T - IMMINENT)
                self.assertIn(token, notice["lines"][0])
                alerts.acknowledge(notice)
                self.assertFalse(alerts.for_decision(T)["lines"])

    def test_date_only_uses_local_day_no_wake_or_invented_deadline(self):
        for month, utc_hour in [(1, 5), (7, 4)]:
            start = datetime(2026, month, 15, utc_hour, tzinfo=UTC)
            day = int(start.timestamp() * 1000)
            self.schedule = [
                event("NFP", None, known_ms=day - LEAD, local_time=start.date().isoformat())
            ]
            alerts = CalendarAlerts("calendar", start_ms=day - 1)
            self.assertFalse(alerts.for_decision(day - 1)["lines"])
            self.assertFalse(alerts.poll(day, exposed=True))
            (text,) = alerts.for_decision(day)["lines"]
            self.assertIn("时刻待定", text)
            self.assertNotIn("距今", text)
            self.assertFalse(alerts.for_decision(day + 24 * 60 * MINUTE)["lines"])

    def test_bad_file_retains_known_schedule_and_never_blocks_a_decision(self):
        self.alerts.for_decision(T - LEAD)
        self.read.side_effect = OSError("broken")
        self.assertTrue(self.alerts.poll(T - IMMINENT, exposed=True))
        row = self.alerts.for_decision(T)
        self.assertIn("覆盖不全", row["lines"][0])
        self.assertEqual(row["revision"], 1)
        self.assertFalse(CalendarAlerts(None, start_ms=T).for_decision(T)["lines"])
        absent = CalendarAlerts("missing", start_ms=T)
        self.assertFalse(absent.for_decision(T)["lines"])

    def test_compact_prompt_keeps_calendar_and_structured_evidence(self):
        facts = dict(
            policy=dict(min_minutes=3, max_minutes=15),
            ledger=dict(lines=["账户"], changes=[], actions=["WAIT"]),
            schema="decision.1",
            utc="now",
            wake=[],
            order_ids={},
            prior=None,
            opening=None,
            held=False,
            news=["普通消息" * 80],
            news_short=[],
            market=["盘口"],
            system="S",
            style="R",
            cut={},
            previous={},
            account_version=1,
            config_version=1,
            market_id="market",
            news_id=None,
            session="demo",
            calendar=self.alerts.for_decision(T),
        )
        frame = render(Frozen(canonical(facts)), count=len, reserve=0, max_input=250)
        self.assertEqual(frame["mode"], "brief_news")
        self.assertFalse(frame["blocked"])
        self.assertEqual(frame["calendar"], facts["calendar"])
        body = frame["messages"][-1]["content"].splitlines()
        self.assertEqual(body[slice(*frame["market_span"])], ["盘口"])
        self.assertIn(facts["calendar"]["lines"][0], body)
        self.assertNotIn("example.org", str(frame))
        self.assertNotIn("普通消息", str(frame))

    def test_only_current_price_shocks_get_the_extra_context(self):
        payload = load_json(SCRIPT.read_text().splitlines()[0])["payload"]
        payload["execution_version"] = 2
        instant = dict(reason="mid_10s_bps", venue="hl", observed="95", recv_ms=T)
        early = dict(instant, count=1, recv_ms=T - 1000)
        for held, advice in [(True, "退出可成交性"), (False, "延续、修复与等待")]:
            initial = dict(payload, position=dict(qty="0.01", entry_px="48000")) if held else payload
            state, _ = step_group(None, [Event("init", 1, T, "Init", initial)])
            store = SimpleNamespace(last_batch=1, state=state, records=lambda **_: [])
            request = dict(
                account_version=state.version,
                config_version=state.config_version,
                at_ms=T,
                observations=[dict(reason="SCHEDULED", at_ms=T)],
                unconfirmed=[early],
            )
            market = Market().snapshot(T)
            previous = render(freeze(store, market, texts=Texts.read(), request=request))
            self.assertNotIn("无需猜消息", previous["messages"][-1]["content"])
            for obs in (
                instant,
                dict(instant, reason="mid_1m_bps", observed="-120"),
                dict(instant, reason="binance_shock", venue="binance", span_ms=10000),
            ):
                request["observations"] = [obs]
                frozen = freeze(store, market, texts=Texts.read(), request=request)
                current = render(frozen)
                self.assertIn("无需猜消息", current["messages"][-1]["content"])
                self.assertIn(advice, current["messages"][-1]["content"])
                self.assertEqual(current["actions"], previous["actions"])
                legacy = frozen.facts
                del legacy["shock"]
                self.assertNotIn(
                    "无需猜消息", render(Frozen(canonical(legacy)))["messages"][-1]["content"]
                )
