# -*- coding: utf-8 -*-
"""social2 M5 迁移与 M3 投递的测试。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
ROOT = _HERE.parent if (_HERE.parent / "metadata.yaml").is_file() else _HERE.parent / "astrbot_plugin_autonomous_social"
sys.path.insert(0, str(ROOT))

from social2 import deliver, migrate  # noqa: E402

NOW = 1_700_000_000.0

LEGACY = {
    "version": 2,
    "bots": {"b1": {"users": {
        "u1": {
            "umo": "p:FriendMessage:u1",
            "conversation": [
                {"dir": "in", "text": "明天要面试", "ts": NOW - 600},
                {"dir": "out", "text": "加油", "ts": NOW - 500},
            ],
            "last_proactive_sent": NOW - 7200,
            "no_reply_streak": 2,
            "anchors": [{"about": "很久没见了", "due": NOW - 100}],
        },
        "u2": {"umo": "p:GroupMessage:g1", "conversation": [], "anchors": []},
        "bad": "not-a-dict",
    }}},
}


class MigrateTest(unittest.TestCase):
    def test_sessions_and_evidence(self):
        sessions, evidence = migrate.convert(LEGACY, NOW)
        self.assertEqual(len(sessions), 2)
        self.assertIn("p:FriendMessage:u1", sessions)
        s = sessions["p:FriendMessage:u1"]
        self.assertEqual(s.last_user_at, NOW - 600)
        self.assertEqual(s.last_bot_at, NOW - 500)
        self.assertEqual(s.silent_streak, 2)
        self.assertFalse(s.is_group)
        self.assertTrue(sessions["p:GroupMessage:g1"].is_group)
        texts = {e.text for e in evidence.values() if e.umo == "p:FriendMessage:u1"}
        self.assertIn("明天要面试", texts)
        self.assertIn("很久没见了", texts)

    def test_evidence_has_ref_or_legacy_id(self):
        _, evidence = migrate.convert(LEGACY, NOW)
        for ev in evidence.values():
            self.assertTrue(ev.id)
            if ev.id.startswith("legacy-"):
                self.assertEqual(ev.ref, "")
            else:
                self.assertTrue(ev.ref)

    def test_jobs_carry_evidence_ids(self):
        sessions, evidence = migrate.convert(LEGACY, NOW)
        jobs = migrate.jobs_for(sessions, evidence)
        self.assertEqual(len(jobs), 2)
        by_umo = {j.umo: j for j in jobs}
        self.assertTrue(by_umo["p:FriendMessage:u1"].evidence_ids)

    def test_snapshot_is_json_safe(self):
        import json
        snap = migrate.snapshot(LEGACY, NOW)
        json.dumps(snap)  # 不抛异常即可
        self.assertEqual(snap["version"], 1)
        self.assertEqual(len(snap["sessions"]), 2)

    def test_source_state_not_mutated(self):
        import copy
        before = copy.deepcopy(LEGACY)
        migrate.snapshot(LEGACY, NOW)
        self.assertEqual(LEGACY, before)


class _Ctx:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = []

    async def send_message(self, umo, payload):
        self.calls.append((umo, payload))
        return self.behaviour(umo, payload)


class DeliverTest(unittest.TestCase):
    def _run(self, coro):
        return asyncio.new_event_loop().run_until_complete(coro)

    def test_ok(self):
        ctx = _Ctx(lambda u, p: True)
        d = self._run(deliver.send(ctx, "p:FriendMessage:u1", "在呢"))
        self.assertEqual(d.state, deliver.SEND_OK)
        self.assertEqual(len(ctx.calls), 1)

    def test_false_is_not_sent(self):
        ctx = _Ctx(lambda u, p: False)
        d = self._run(deliver.send(ctx, "p:FriendMessage:u1", "在呢"))
        self.assertEqual(d.state, deliver.SEND_NOT_SENT)

    def test_dead_user_marker(self):
        def boom(u, p):
            raise RuntimeError("对方不是你的好友")
        d = self._run(deliver.send(_Ctx(boom), "p:FriendMessage:u1", "在呢"))
        self.assertEqual(d.state, deliver.SEND_DEAD)
        self.assertFalse(d.retryable)

    def test_timeout_is_unknown_not_retried(self):
        async def slow(u, p):
            raise asyncio.TimeoutError("timeout")
        class C:
            send_message = staticmethod(slow)
        d = self._run(deliver.send(C(), "p:FriendMessage:u1", "在呢"))
        self.assertEqual(d.state, deliver.SEND_UNKNOWN)
        self.assertFalse(d.retryable)

    def test_chain_typeerror_falls_back_to_text(self):
        ctx = _Ctx(lambda u, p: True if isinstance(p, str) else (_ for _ in ()).throw(TypeError("bad")))
        d = self._run(deliver.send(ctx, "p:FriendMessage:u1", "在呢",
                                   chain_factory=lambda t: object()))
        self.assertEqual(d.state, deliver.SEND_OK)
        self.assertEqual(len(ctx.calls), 2)
        self.assertIsInstance(ctx.calls[-1][1], str)

    def test_friend_word_alone_is_not_dead(self):
        """正常聊天里出现「好友」不能被当成不可达。"""
        def boom(u, p):
            raise RuntimeError("发送到好友列表时出错")
        d = self._run(deliver.send(_Ctx(boom), "p:FriendMessage:u1", "在呢"))
        self.assertNotEqual(d.state, deliver.SEND_DEAD)

    def test_bad_umo_rejected(self):
        d = self._run(deliver.send(_Ctx(lambda u, p: True), "bad", "x"))
        self.assertEqual(d.state, deliver.SEND_NOT_SENT)


if __name__ == "__main__":
    unittest.main()
