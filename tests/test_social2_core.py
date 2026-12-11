# -*- coding: utf-8 -*-
"""social2 M0/M1 单元测试：纯函数全覆盖，不碰 AstrBot、不联网。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
ROOT = _HERE.parent if (_HERE.parent / "metadata.yaml").is_file() else _HERE.parent / "astrbot_plugin_autonomous_social"
sys.path.insert(0, str(ROOT))

from social2 import gate, parse, postcheck  # noqa: E402
from social2.models import (Evidence, Job, Session, STATE_DEFERRED,  # noqa: E402
                            STATE_EXPIRED, STATE_PENDING, STATE_READY, STATE_SENT)


def _epoch(h: int, m: int = 0) -> float:
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, m, 0, 0, 0, -1))


class QuietHoursTest(unittest.TestCase):
    def test_cross_midnight(self):
        self.assertTrue(gate.in_quiet(_epoch(23, 30), 23, 7))
        self.assertTrue(gate.in_quiet(_epoch(3), 23, 7))
        self.assertFalse(gate.in_quiet(_epoch(7), 23, 7))
        self.assertFalse(gate.in_quiet(_epoch(13), 23, 7))

    def test_same_start_end_disables(self):
        for h in (0, 12, 23):
            self.assertFalse(gate.in_quiet(_epoch(h), 8, 8))

    def test_day_time_window(self):
        self.assertTrue(gate.in_quiet(_epoch(13), 12, 14))
        self.assertFalse(gate.in_quiet(_epoch(15), 12, 14))


class GateMatrixTest(unittest.TestCase):
    def _job(self) -> Job:
        return Job(id="j1", umo="u1", due_at=0.0)

    def _sess(self, **kw) -> Session:
        base = dict(umo="u1")
        base.update(kw)
        return Session(**base)

    def test_disabled_wins_first(self):
        r = gate.evaluate(self._job(), self._sess(enabled=False), _epoch(12),
                          evidence_count=0, quiet_start=12, quiet_end=14)
        self.assertEqual(r.code, "disabled")

    def test_quiet_before_evidence(self):
        r = gate.evaluate(self._job(), self._sess(), _epoch(2), evidence_count=0,
                          quiet_start=23, quiet_end=7)
        self.assertEqual(r.code, "quiet_hours")

    def test_budget_cap(self):
        r = gate.evaluate(self._job(), self._sess(budget_used_today=6), _epoch(12),
                          evidence_count=2, daily_cap=6)
        self.assertEqual(r.code, "budget")

    def test_breaker(self):
        r = gate.evaluate(self._job(), self._sess(), _epoch(12), evidence_count=2,
                          breakers_ok=False)
        self.assertEqual(r.code, "budget")

    def test_recent_reply(self):
        now = _epoch(12)
        r = gate.evaluate(self._job(), self._sess(last_user_at=now - 30), now,
                          evidence_count=2)
        self.assertEqual(r.code, "recent_reply")

    def test_no_evidence(self):
        r = gate.evaluate(self._job(), self._sess(), _epoch(12), evidence_count=0)
        self.assertEqual(r.code, "no_evidence")

    def test_too_soon_with_jitter(self):
        now = _epoch(12)
        r = gate.evaluate(self._job(), self._sess(last_proactive_at=now - 300), now,
                          evidence_count=2)
        self.assertEqual(r.code, "too_soon")

    def test_too_soon_doubles_after_two_silent(self):
        now = _epoch(12)
        # 40 分钟：正常够（30*1.2=36），但连欠两次要 72 分钟，所以被拦
        r = gate.evaluate(self._job(), self._sess(last_proactive_at=now - 2400,
                                                  silent_streak=2), now,
                          evidence_count=2)
        self.assertEqual(r.code, "too_soon")

    def test_group_not_addressed(self):
        r = gate.evaluate(self._job(), self._sess(is_group=True), _epoch(12),
                          evidence_count=2)
        self.assertEqual(r.code, "group_not_addressed")

    def test_group_cold_window_allows(self):
        r = gate.evaluate(self._job(), self._sess(is_group=True, cold_window=True),
                          _epoch(12), evidence_count=2)
        self.assertTrue(r.ok)

    def test_all_pass(self):
        r = gate.evaluate(self._job(), self._sess(), _epoch(12), evidence_count=2)
        self.assertTrue(r.ok)
        self.assertEqual(r.code, "")


class JobStateMachineTest(unittest.TestCase):
    def test_pending_to_ready(self):
        j = Job(id="j", umo="u", due_at=100.0, state=STATE_PENDING)
        self.assertEqual(j.ready_if_due(99.0).state, STATE_PENDING)
        self.assertEqual(j.ready_if_due(100.0).state, STATE_READY)

    def test_defer_keeps_evidence(self):
        j = Job(id="j", umo="u", evidence_ids=("e1", "e2"), state=STATE_READY)
        d = j.defer(1000.0, 15, code="no_evidence")
        self.assertEqual(d.state, STATE_DEFERRED)
        self.assertEqual(d.attempts, 1)
        self.assertEqual(d.evidence_ids, ("e1", "e2"))
        self.assertEqual(d.due_at, 1000.0 + 900)

    def test_expired_after_three_attempts(self):
        j = Job(id="j", umo="u", evidence_ids=("e1",), state=STATE_READY)
        j = j.defer(0.0, 15, code="a")
        j = j.defer(100.0, 15, code="b")
        j = j.defer(200.0, 15, code="c")
        self.assertEqual(j.state, STATE_EXPIRED)
        self.assertEqual(j.attempts, 3)
        self.assertEqual(len(j.trace), 3)

    def test_sent_sets_next_due(self):
        j = Job(id="j", umo="u", state=STATE_READY)
        s = j.mark_sent(1000.0, "在呢", 45.0)
        self.assertEqual(s.state, STATE_SENT)
        self.assertEqual(s.due_at, 1000.0 + 45 * 60)


class ParseTest(unittest.TestCase):
    def test_ok_send(self):
        p = parse.parse("SEND\n今天风挺大的\nNEXT: 40")
        self.assertEqual((p.action, p.text, p.next_minutes), ("SEND", "今天风挺大的", 40.0))

    def test_ok_no(self):
        p = parse.parse("NO\n没什么可说的\nNEXT: 60")
        self.assertEqual((p.action, p.reason, p.next_minutes), ("NO", "没什么可说的", 60.0))

    def test_bom_and_crlf(self):
        p = parse.parse("\ufeffSEND\r\n想你了\r\nNEXT: 30\r\n")
        self.assertEqual(p.action, "SEND")
        self.assertEqual(p.next_minutes, 30.0)

    def test_code_fence_stripped(self):
        p = parse.parse("\u0060\u0060\u0060\nSEND\n刚到家\nNEXT: 20\n\u0060\u0060\u0060")
        self.assertEqual((p.action, p.text), ("SEND", "刚到家"))

    def test_fullwidth_colon(self):
        p = parse.parse("SEND\n吃了吗\nNEXT：55")
        self.assertEqual(p.next_minutes, 55.0)

    def test_missing_next_uses_default(self):
        p = parse.parse("SEND\n嗯")
        self.assertEqual((p.action, p.next_minutes), ("SEND", parse.DEFAULT_NEXT_MINUTES))

    def test_next_clamped_low(self):
        self.assertEqual(parse.parse("SEND\nx\nNEXT: 1").next_minutes, parse.MIN_NEXT_MINUTES)

    def test_next_clamped_high(self):
        self.assertEqual(parse.parse("SEND\nx\nNEXT: 9999").next_minutes, parse.MAX_NEXT_MINUTES)

    def test_empty(self):
        self.assertEqual(parse.parse("   \n\n ").code, "empty")

    def test_no_marker(self):
        self.assertEqual(parse.parse("今天天气不错").code, "no_decision_marker")

    def test_send_without_body(self):
        self.assertEqual(parse.parse("SEND\nNEXT: 30").code, "send_without_text")


class PostcheckTest(unittest.TestCase):
    def test_clean_passes(self):
        self.assertIsNone(postcheck.check("刚到家，累死了", evidence_texts=["刚到家"]))

    def test_protocol_leak(self):
        self.assertEqual(postcheck.check("SEND 好了", evidence_texts=[]), "protocol_leak")

    def test_ai_self(self):
        self.assertEqual(postcheck.check("作为一个AI我不能", evidence_texts=[]), "out_of_bounds")

    def test_fabricated_number(self):
        self.assertEqual(postcheck.check("我买了3个", evidence_texts=[]), "fabricated")

    def test_number_with_material_ok(self):
        self.assertIsNone(postcheck.check("我买了3个", evidence_texts=["买了3个"]))

    def test_too_long(self):
        self.assertEqual(postcheck.check("啊" * 200, evidence_texts=[]), "length")

    def test_repeat(self):
        self.assertEqual(postcheck.check("今天真冷", evidence_texts=[],
                                          recent=["今天真冷"]), "repeat")

    def test_cross_session(self):
        self.assertEqual(postcheck.check("刚下班", evidence_texts=[],
                                          same_tick=["刚下班"]), "cross_session")

    def test_rewrite_only_length(self):
        self.assertEqual(postcheck.REWRITE_ALLOWED, ("length",))


class EvidenceTest(unittest.TestCase):
    def test_ttl(self):
        ev = Evidence(id="e", umo="u", kind="msg", text="x", created_at=0.0, ttl=100.0)
        self.assertTrue(ev.is_fresh(50.0))
        self.assertFalse(ev.is_fresh(150.0))

    def test_legacy_id_is_stable(self):
        a = {"about": "很久没见了", "due": 1796910021.0}
        e1 = Evidence.from_legacy(a, "u1", 0)
        e2 = Evidence.from_legacy(a, "u1", 0)
        self.assertEqual(e1.id, e2.id)
        self.assertTrue(e1.id.startswith("legacy-"))


if __name__ == "__main__":
    unittest.main()
