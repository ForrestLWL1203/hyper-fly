"""Optional evidence is frozen with a plan and never carries execution rights."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from fly.decision.authorization import authorize, validate_envelope
from fly.decision.wave_evidence import packet
from fly.market.candles import HOUR
from fly.market.model import canonical, digest
from fly.market.waves import WaveBook
from fly.runtime.plan_session import Cut
from fly.store import Store
from tests.market.test_paper import T
from tests.test_mandate import prepared, push
from tests.test_planning import decline, pullback


def evidence(inputs, *, pivot=48000, market_id=None, seq=None):
    market = inputs.market
    pairs = [(48000, 48300), (47500, 48100), (46000, 47000),
             (47500, 49000), (49000, 49800), (49900, 51000),
             (49500, 50000), (49000, 49400), (pivot, 49000),
             (48500, 49100), (48300, 50300)]
    rows = [[T + (i - len(pairs)) * HOUR, str(lo), str(hi), str(lo), str(hi), "1"]
            for i, (lo, hi) in enumerate(pairs)]
    book = WaveBook()
    book.ingest(dict(venue="hl", kind="seed", seq=seq or market["through_cursor"], recv_ms=T,
                     payload=dict(interval="1h", rows=rows)))
    return packet(book.snapshot(), market_id or market["snapshot_id"], T)


def use(inputs, impact="ENTRY"):
    return dict(ref=inputs.wave["frames"]["1h"]["ref"], impact=impact,
                why="局部收回支持回撤方案，跌破原支撑撤销")


def send(inputs, proposal, session=None):
    session = session or inputs.start()
    return session.submit(canonical(dict(proposal, id=session.id)), inputs)


class WavePlanningTests(TestCase):
    def setUp(self):
        self.plain = prepared(self)
        # prepared() seeds extra window fixtures after taking a market snapshot.
        market = self.plain.market
        market["snapshot_id"] = digest({k: v for k, v in market.items() if k != "snapshot_id"})
        self.assist = replace(self.plain, wave=evidence(self.plain))

    def test_optional_user_context_changes_no_quote_authority_or_order_terms(self):
        one, two = self.plain.start(), self.assist.start()
        self.assertNotEqual(one.id, two.id)
        left, right = one.audit["frame"], two.audit["frame"]
        for key in ("decision_cut", "market_id", "actions", "root_version", "evidence", "capacity"):
            self.assertEqual(left[key], right[key])
        self.assertNotIn("波浪", one.request()[0]["content"])
        rules, root, facts = two.request()
        self.assertIn("分歧前共同段", rules["content"])
        self.assertIn("可选佐证", rules["content"])
        self.assertEqual(root, one.request()[1])
        ref = use(self.assist)["ref"]
        self.assertIn(ref, facts["content"])
        self.assertNotIn(ref, rules["content"])
        self.assertNotIn("bars", facts["content"])
        base = send(self.plain, pullback(), one)
        aided = send(self.assist, pullback(wave=use(self.assist)), two)
        unused = send(self.assist, pullback())
        for result in (base, aided, unused):
            self.assertEqual(result["status"], "PROPOSED", result)
            self.assertFalse(result["authorized"])
            for key in ("references", "conditions", "quote"):
                self.assertEqual(result[key], base[key])
        self.assertFalse(self.plain.store.state.orders)

    def test_wait_does_not_authorize_or_register_trigger(self):
        s = self.assist.start()
        wait = dict(action="WAIT", intent="NO_SETUP", wave=use(self.assist, "WAIT"), why="两案无法共用退出")
        result = send(self.assist, wait, s)
        self.assertEqual(result["status"], "WAIT")
        self.assertNotIn("conditions", result)
        with self.assertRaisesRegex(ValueError, "NOT_PROPOSED"):
            authorize(s, self.assist, at_ms=T + 1)
        self.assertFalse(self.plain.store.state.orders)
        self.assertIsNone(self.plain.store.state.plan)

    def test_rejects_wrong_frame_hidden_card_and_malformed_use_without_retry(self):
        a, b = self.assist, replace(self.plain, wave=evidence(self.plain, pivot=47999))
        self.assertNotEqual(use(a)["ref"], use(b)["ref"])
        for base in ("A", "B"):
            with self.assertRaisesRegex(ValueError, "WAVE_UNAVAILABLE"):
                replace(a, baseline=base).start()
        for bad in (evidence(a, market_id="0" * 64), evidence(a, seq=8)):
            with self.assertRaises(ValueError):
                replace(a, wave=bad).start()
        malformed = [None, [], use(b), use(a, "WAIT"), use(a, "HOLD"), dict(use(a), action="OPEN"),
                     dict(use(a), why=""), dict(use(a), why="x" * 121)]
        for item in malformed:
            r = send(a, pullback(wave=item))
            self.assertEqual(r["status"], "REJECTED")
            self.assertEqual(r["issue"]["path"], "wave")
        r = send(self.plain, pullback(wave=use(a)))
        self.assertEqual(r["issue"]["reason"], "WAVE_UNAVAILABLE")
        wait = dict(action="WAIT", intent="NO_SETUP", wave=use(a), why="放弃")
        self.assertEqual(send(a, wait)["issue"]["reason"], "WAVE_IMPACT")
        self.assertEqual(send(b, pullback(wave=use(a)), a.start())["issue"]["reason"],
                         "PLANNING_CONTEXT_CHANGED")

    def test_auxiliary_ref_cannot_replace_regular_evidence_or_trigger(self):
        ref = use(self.assist)["ref"]
        for p in (pullback(anchor=ref), pullback(invalidation=dict(ref=ref, confirm="MARK")),
                  pullback(trigger=dict(ref=ref)), pullback(supporting_methods=[
                      dict(method="RANGE", ref=ref, effect="多头")])):
            r = send(self.assist, dict(p, wave=use(self.assist)))
            self.assertNotIn(r["status"], ("PROPOSED", "WAIT"))
            self.assertFalse(r["authorized"])

    def test_changed_market_and_old_card_fail_closed_without_repricing_the_plan(self):
        a = self.assist
        older = dict(a.wave, version="wave.0")
        older["digest"] = digest({k: v for k, v in older.items() if k != "digest"})
        with self.assertRaisesRegex(ValueError, "WAVE_SNAPSHOT_MISMATCH"):
            replace(a, wave=older).start()
        market = deepcopy(a.market)
        market["venues"]["hl"]["flow"]["last_px"] = "49498"
        with self.assertRaisesRegex(ValueError, "WAVE_SNAPSHOT_MISMATCH"):
            replace(a, market=market).start()
        cut = Cut(*a.capture(), market)
        s = a.start()
        self.assertEqual(send(cut, pullback(wave=use(a)), s)["issue"]["reason"],
                         "PLANNING_CONTEXT_CHANGED")
        s = a.start()
        self.assertEqual(send(a, pullback(wave=use(a)), s)["status"], "PROPOSED")
        with self.assertRaisesRegex(ValueError, "PLANNING_CONTEXT_CHANGED"):
            authorize(s, cut, at_ms=T + 1)

    def test_unsafe_note_never_enters_supplement_or_authorized_context(self):
        a = self.assist
        unsafe = dict(use(a), why="api_key=fake")
        s = a.start()
        result = send(a, pullback(action="PREVIEW", wave=unsafe), s)
        self.assertEqual(result["status"], "REJECTED")
        self.assertEqual(result["issue"]["reason"], "WAVE_REASON")
        self.assertNotIn(unsafe["why"], canonical(s.audit))
        s = a.start()
        send(a, pullback(wave=use(a)), s)
        cmd = authorize(s, a, at_ms=T + 1)
        proof = cmd["plan"]["mandate"]
        proof["proposal"]["wave"] = unsafe
        proof["seal"] = digest({k: v for k, v in proof.items() if k != "seal"})
        with self.assertRaisesRegex(ValueError, "INVALID_MANDATE"):
            validate_envelope(cmd)

    def test_supplement_keeps_original_ref_and_cannot_invent_or_change_impact(self):
        a = self.assist
        for first, final in (({}, dict(wave=use(a))), (dict(wave=use(a)), {}),
                             (dict(wave=use(a)), dict(wave=use(a, "EXIT")))):
            s = a.start()
            self.assertEqual(send(a, pullback(action="PREVIEW", **first), s)["status"], "SUPPLEMENT")
            self.assertIn(use(a)["ref"], s.request()[-1]["content"])
            self.assertEqual(send(a, pullback(**final), s)["issue"]["reason"], "MANDATE_CHANGED")
        s = a.start()
        send(a, pullback(action="PREVIEW", wave=use(a)), s)
        self.assertEqual(send(a, pullback(wave=use(a)), s)["status"], "PROPOSED")
        s = a.start()
        send(a, pullback(action="PREVIEW"), s)
        wait = decline(wave=use(a, "WAIT"))
        self.assertEqual(send(a, wait, s)["issue"]["reason"], "MANDATE_CHANGED")
        s = a.start()
        send(a, pullback(action="PREVIEW", wave=use(a)), s)
        self.assertEqual(send(a, wait, s)["status"], "WAIT")

    def test_c_keeps_fixed_management_d_permits_dynamic_review_both_fall_back(self):
        for group in ("C", "D"):
            plain = replace(self.plain, baseline=group)
            marked = replace(self.assist, baseline=group)
            self.assertNotIn("波浪", plain.start().request()[0]["content"])
            self.assertIn("波浪", marked.start().request()[0]["content"])
            self.assertEqual(send(plain, pullback(on_horizon="EXIT"))["status"], "PROPOSED")
            reply = send(marked, pullback(wave=use(marked, "SIZE")))
            if group == "C":
                self.assertEqual(reply["issue"]["reason"], "BASELINE_FIXED_MANAGEMENT")
            else:
                self.assertEqual(reply["status"], "PROPOSED")
            p = pullback(on_horizon="EXIT", supporting_methods=[
                dict(method="RANGE", ref="1h.low", effect="重复前低")])
            self.assertEqual(send(marked, p)["issue"]["reason"], "DUPLICATE_SUPPORT")

    def test_authorization_persists_and_cannot_move_between_revisions(self):
        a = self.assist
        b = replace(self.plain, wave=evidence(self.plain, pivot=47999))
        s = a.start()
        self.assertEqual(send(a, pullback(wave=use(a)), s)["status"], "PROPOSED")
        with self.assertRaisesRegex(ValueError, "PLANNING_CONTEXT_CHANGED"):
            authorize(s, b, at_ms=T + 1)
        command = authorize(s, a, at_ms=T + 1)
        for key, value in (("market_hash", "0" * 64), ("root_version", "0" * 64),
                           ("model_version", "v2"), ("baseline", "D")):
            other = deepcopy(command)
            proof = other["plan"]["mandate"]
            proof["context"][key] = value
            proof["seal"] = digest({k: v for k, v in proof.items() if k != "seal"})
            with self.assertRaisesRegex(ValueError, "INVALID_MANDATE"):
                validate_envelope(other)
        # Replacing even a consistent card+reference cannot reuse a proposal id.
        for replace_card in (False, True):
            other = deepcopy(command)
            proof = other["plan"]["mandate"]
            proof["proposal"]["wave"] = use(b)
            if replace_card:
                proof["context"]["wave"] = b.wave
            proof["seal"] = digest({k: v for k, v in proof.items() if k != "seal"})
            with self.assertRaisesRegex(ValueError, "INVALID_MANDATE"):
                validate_envelope(other)
        push(a.store, "Command", command)
        push(a.store, delta=100)
        self.assertEqual(len(a.store.state.fills), 1)
        with Store(self.db_path, readonly=True) as reader:
            self.assertTrue(reader.verify())
            locked = reader.state.plan.mandate
            self.assertEqual(locked["proposal"]["wave"], use(a))
            self.assertEqual(locked["context"]["wave"], a.wave)
            self.assertNotIn("root", locked["context"])
