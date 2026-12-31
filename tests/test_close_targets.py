"""An unfilled full IOC cannot silently withdraw the remaining exit mandate."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.store import Store
from tests.test_gtc_matching import Crossing


class Position(Crossing):
    def __init__(self, *, short=False, ladder=False, policy=8, timed=False):
        self.ladder, self.policy, self.timed = ladder, policy, timed
        super().__init__("1", short=short)

    def command(self, when, action, **fields):
        if action == "OPEN":
            plan = fields["plan"]
            del plan["risk_usd"]
            fields.update(position_policy=self.policy, leverage=5)
            sign = -1 if self.short else 1
            expiry = dict(rest_ttl_ms=1000) if self.timed else {}
            if self.ladder:
                plan["take_profits"] = [
                    dict(limit_px=str(100000 + sign * d), qty=q, **expiry)
                    for d, q in ((300, "0.008"), (500, "0.012"))
                ]
            else:
                plan["take_profit"] = dict(limit_px=str(100000 + sign * 300), **expiry)
        return super().command(when, action, **fields)

    def close(self, at=1300, *, marketable=True):
        px = 100000 + (1 if self.short else -1) * (20 if marketable else -20)
        return self.command(at, "CLOSE", qty=str(abs(self.s.account.qty)), execution="IOC",
                            limit_px=str(px), position_policy=self.policy)

    def hit_tp(self, at, qty):
        self.fill(at, qty, "99699" if self.short else "100301",
                  aggressor="SELL" if self.short else "BUY")


class CloseTargetTests(TestCase):
    def test_zero_fill_keeps_original_target_and_revokes_increases(self):
        p = Position()
        p.tick(1200)
        target, = p.s.live()
        p.command(1210, "ADD", execution="GTC", qty="0.001", limit_px="99800",
                  rest_ttl_ms=60000, position_policy=8)
        p.tick(1310)
        self.assertEqual(p.s.orders["add"].status, "RESTING")
        p.close(1320, marketable=False)
        p.tick(1420)
        self.assertEqual(p.s.orders["close"].filled, 0)
        self.assertEqual(p.s.orders["add"].status, "CANCELED")
        self.assertEqual(p.s.live(), [target])
        self.assertEqual(p.s.plan.stop, 99000)
        self.assertEqual(p.s.plan.tp, dict(limit_px="100300"))

    def test_partial_close_resizes_only_excess_and_keeps_original_fifo_and_deadline(self):
        for short in (False, True):
            with self.subTest(short=short):
                p = Position(short=short, ladder=True, timed=True)
                p.quote(1200, size="0.005")
                near, far = p.s.live()
                original = (far.order_id, far.accepted_seq, p.s.timers["EXPIRY/" + far.order_id])
                p.close()
                rows = p.tick(1400)
                self.assertEqual(abs(p.s.account.qty), D("0.015"))
                a, b = p.s.live()
                self.assertEqual(a, near)
                self.assertEqual((b.order_id, b.accepted_seq, p.s.timers["EXPIRY/" + b.order_id]),
                                 original)
                self.assertEqual(b.remaining, D("0.007"))
                self.assertEqual([r["qty"] for r in rows if r["kind"] == "TARGET_RESIZED"],
                                 [D("0.007")])
                p.tick(2130)
                self.assertFalse(p.s.live())

    def test_late_maker_fill_then_partial_ioc_never_reissues_sold_quantity(self):
        for short in (False, True):
            with self.subTest(short=short):
                p = Position(short=short, ladder=True)
                p.quote(1200, bid=99000, ask=101000)
                p.close()
                p.hit_tp(1350, "0.003")
                p.quote(1360, size="0.013")
                p.tick(1430)
                self.assertEqual(p.s.orders["close"].qty, D("0.017"))
                self.assertEqual(abs(p.s.account.qty), D("0.004"))
                near, = p.s.live()
                self.assertEqual((near.filled, near.remaining), (D("0.003"), D("0.004")))
                self.assertEqual(near.limit_px, 99700 if short else 100300)
                p.hit_tp(1450, "0.02")
                self.assertEqual(p.s.account.qty, 0)
                self.assertFalse(p.s.live())
                self.assertEqual(sum(f["qty"] for f in p.s.fills[1:]), D("0.02"))

    def test_late_fill_before_cancel_ack_clips_retained_target_a_second_time(self):
        p = Position(ladder=True)
        p.quote(1200, bid=99000, ask=101000)
        p.close()
        p.quote(1390, bid=100499, ask=100501, mark=100500, size="0.016")
        p.tick(1400)
        canceled, retained = p.s.live()
        self.assertEqual(canceled.status, "CANCEL_PENDING")
        self.assertEqual(retained.remaining, D("0.004"))
        p.hit_tp(1410, "0.002")
        p.tick(1450)
        final, = p.s.live()
        self.assertEqual((final.remaining, p.s.account.qty), (D("0.002"), D("0.002")))
        self.assertEqual((final.order_id, final.original_target_qty), (retained.order_id, D("0.012")))

    def test_one_late_print_can_hit_canceled_and_retained_levels(self):
        p = Position(ladder=True)
        p.quote(1200, bid=99000, ask=101000)
        p.close()
        p.quote(1390, bid=100499, ask=100501, mark=100500, size="0.011")
        p.tick(1400)
        p.fill(1410, "0.00850", "100501", aggressor="BUY")
        p.tick(1450)
        target, = p.s.live()
        self.assertEqual((target.filled, target.remaining), (D("0.0005"), D("0.0005")))
        self.assertEqual(target.remaining, p.s.account.qty)

    def test_close_does_not_displace_an_unaccepted_target_or_revive_manual_cancel(self):
        for revoke in (False, True):
            with self.subTest(revoke=revoke):
                p = Position()
                target, = p.s.live()
                self.assertEqual(target.status, "PENDING")
                p.close(1110, marketable=False)
                if revoke:
                    p.tick(1130, ("Control", dict(action="MANUAL_CANCEL", plan_id="plan",
                                                  account_version=p.s.version,
                                                  order_id=target.order_id)))
                p.tick(1400)
                self.assertEqual([o.order_id for o in p.s.live()], [] if revoke else [target.order_id])
                self.assertEqual(bool(p.s.plan.tp), not revoke)

    def test_stop_preempts_all_targets_and_pending_close(self):
        p = Position(ladder=True)
        p.tick(1200)
        p.close()
        p.quote(1350, mark=98999, bid=98999, ask=99001)
        p.tick(1500)
        self.assertEqual(p.s.orders["close"].filled, 0)
        self.assertEqual(p.s.rounds[-1]["reason"], "STOP")
        self.assertFalse(p.s.live())

    def test_reopen_during_transit_and_replay_previous_and_new_policies(self):
        for policy in (7, 8):
            with self.subTest(policy=policy), TemporaryDirectory() as folder:
                p = Position(ladder=True, policy=policy)
                p.quote(1200, size="0.01")
                p.close()
                p.tick(1430)
                path = Path(folder) / "round.sqlite"
                with Store(path) as db:
                    for group in p.groups[:-1]:
                        db.apply_group(group)
                with Store(path) as db:
                    db.apply_group(p.groups[-1])
                    self.assertTrue(db.verify())
                    self.assertEqual(db.state.live(), p.s.live())
                    self.assertEqual([o.remaining for o in db.state.live()],
                                     [] if policy == 7 else [D("0.008"), D("0.002")])
                    if policy == 8:
                        self.assertEqual(db.state.live()[-1].original_target_qty, D("0.012"))
