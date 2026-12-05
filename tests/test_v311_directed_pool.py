# -*- coding: utf-8 -*-
"""v3.1.1：显式定向目标进候选池（方案 A：定向池准入）。

真机根因（不是排序问题）：指定目标是「3989477337:3881756548」，可他在念头榜上只有
0.28，settle_minds 的准入门槛是 effective_gate（2.10 上下），于是他**压根没进候选
池**——状态页显示他排第 27/27，其实是「不在池子里」。所以抬 preferred 分没有用。

这一版钉死四条不变量：

1. 入池钥匙只有一个：显式 special_care_targets 命中本角色（care_route == owner）。
   special_care_auto 的自动认定不算，care_policy=preferred 单独也不作钥匙。
2. 定向池只是**不看念头门槛**，不是免打扰豁免：权限矩阵、刚聊上、待回复、发送隔离
   照常拦人，并且拦截原因要能在状态页看到。
3. 定向池命中后，同一角色本轮不再从普通榜补发（一轮一条）；没有命中才回落普通榜。
4. 状态页三层：命中/未命中原因、本轮是否回落、这一位在不在池里。
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = (
    _HERE.parent
    if (_HERE.parent / "_conf_schema.json").is_file()
    else _HERE.parent / "astrbot_plugin_autonomous_social"
)


def _install_stub() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v311_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update(
        {"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event}
    )


_install_stub()
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from social import desire  # noqa: E402
from social.clock import QUIET_CLOCK_LOCAL  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
DT = datetime.datetime(2026, 8, 22, 15, 0)
BID = "b1"
TARGET = "u_target"
HOT = "u_hot"


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _engine(**cfg) -> SocialEngine:
    tmp = str(Path(tempfile.mkdtemp()) / "state.json")
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=tmp,
        data_dir=str(Path(tmp).parent),
        time_source=_Clock(NOW),
    )
    eng.cfg.quiet_start = 0
    eng.cfg.quiet_end = 0
    eng.cfg.quiet_clock = QUIET_CLOCK_LOCAL
    eng.cfg.quiet_use_core_night = True
    eng.cfg.use_core_clock = True
    eng.cfg.special_care_ignore_quiet = False
    eng._night_windows = {}
    eng._city_offset = {}
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _u(uid: str, **over) -> dict:
    u = {
        "umo": f"aiocqhttp:FriendMessage:{uid}",
        "last_seen": NOW - 3 * 3600.0,
        "last_spoken": NOW - 4 * 3600.0,
        "last_message": "在忙",
        "last_spoken_text": "那你先忙",
        "conversation": [
            {"dir": "in", "text": "在忙", "ts": NOW - 3 * 3600.0},
            {"dir": "out", "text": "那你先忙", "ts": NOW - 4 * 3600.0},
        ],
        "pending_result": "replied",
        "silent_sent": 0,
        "urge": 0.4,
        "urge_at": NOW,
        "fire_gate": 2.10,
        "no_reply_streak": 0,
    }
    u.update(over)
    return u


def _seed(eng: SocialEngine, bid: str, uid: str, **over) -> None:
    eng.state.user(bid, uid).update(_u(uid, **over))
    eng.state.mark_dirty()


def _settle(eng: SocialEngine, bid: str = BID):
    return eng.settle_minds(bid, NOW, DT, None, None)


def _ready_uids(ready) -> list:
    return [str(uid) for uid, _u, _urge in ready]


def _pool(eng: SocialEngine, bid: str = BID):
    return eng._directed_pool(bid, NOW)


class PoolAdmissionTest(unittest.TestCase):
    """入池钥匙：只有显式 targets 命中本角色。"""

    def test_low_urge_explicit_target_enters_the_pool(self):
        """0.28 那种念头也进池——这是本条目的全部意义。"""
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        _seed(eng, BID, HOT, urge=4.0)
        hits, notes = _pool(eng)
        self.assertEqual([h[0] for h in hits], [TARGET], notes)
        gate = desire.effective_gate(eng.state.user(BID, TARGET), desire.URGE_CEILING)
        self.assertLess(0.4, gate, "前提：这个人的念头确实够不着门槛")

    def test_low_urge_target_is_ready_even_below_gate(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        ready = _settle(eng)
        self.assertIn(TARGET, _ready_uids(ready))
        self.assertIn(
            TARGET,
            [uid for uid, _u in (eng._directed_round.get(BID) or [])],
            "命中的人必须被记下来，try_once 才知道这轮只找她",
        )

    def test_special_care_auto_is_not_a_pool_key(self):
        """auto 是关系推断，不是用户点名——不进池。"""
        eng = _engine(special_care_auto=True, special_care_targets=[])
        _seed(eng, BID, TARGET, urge=0.4, special_care=True)
        hits, _notes = _pool(eng)
        self.assertEqual(hits, [])
        self.assertNotIn(TARGET, _ready_uids(_settle(eng)))

    def test_preferred_policy_alone_is_not_a_pool_key(self):
        eng = _engine(
            special_care_targets=[],
            care_policy=["bot:b1:u_target=preferred"],
        )
        _seed(eng, BID, TARGET, urge=0.4)
        hits, _notes = _pool(eng)
        self.assertEqual(hits, [])
        self.assertNotIn(TARGET, _ready_uids(_settle(eng)))

    def test_target_for_another_role_is_reported_not_used(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, "b2", TARGET, urge=0.4)
        hits, notes = _pool(eng, "b2")
        self.assertEqual(hits, [])
        self.assertTrue(any("不是她" in n for n in notes), notes)

    def test_no_targets_configured_says_so(self):
        eng = _engine()
        _seed(eng, BID, TARGET, urge=0.4)
        lines = eng._directed_pool_lines(BID, TARGET, NOW)
        self.assertTrue(lines)
        self.assertIn("没有配置", lines[0])


class DirectedHardGatesTest(unittest.TestCase):
    """定向池不看念头门槛，但一条硬闸都不放过。"""

    def _assert_blocked(self, eng: SocialEngine, expect: str) -> None:
        hits, notes = _pool(eng)
        self.assertEqual(hits, [])
        joined = " / ".join(notes)
        self.assertIn(TARGET, joined, notes)
        self.assertIn(expect, joined, notes)

    def test_reply_only_policy_still_vetoes(self):
        eng = _engine(
            special_care_targets=["b1:u_target"],
            care_policy=["bot:b1:u_target=reply_only"],
        )
        _seed(eng, BID, TARGET, urge=0.4)
        self._assert_blocked(eng, "只回话")
        self.assertNotIn(TARGET, _ready_uids(_settle(eng)))

    def test_recent_talk_still_blocks(self):
        eng = _engine(special_care_targets=["b1:u_target"], recent_talk_minutes=45)
        _seed(eng, BID, TARGET, urge=0.4, last_seen=NOW - 30.0, last_spoken=NOW - 60.0)
        self._assert_blocked(eng, "刚聊上")

    def test_waiting_reply_still_blocks(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4, pending_result="waiting")
        self._assert_blocked(eng, "追着说")
        self.assertNotIn(TARGET, _ready_uids(_settle(eng)))

    def test_silence_no_longer_blocks_the_directed_pool(self):
        """v4.0.0：对方沉默不再把人从定向池里摘掉，只把节奏放慢。

        旧行为是「超过 silent_giveup_days 天没开口 → 完全停发」（理由句
        「先不主动了」）。定向池是用户点名要联系的人，就算很久没回，也该有
        「我在，你忙你的」这一类回访——它还在池子里，只是间隔被 ×2.5。
        详细的间隔断言在 tests/test_v400_silence.py。
        """
        eng = _engine(special_care_targets=["b1:u_target"], silent_giveup_days=5)
        _seed(
            eng, BID, TARGET, urge=0.4,
            last_seen=NOW - 8 * 86400.0, silent_sent=3,
        )
        hits, _notes = _pool(eng)
        self.assertEqual([h[0] for h in hits], [TARGET])

    def test_send_blocked_still_blocks(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        eng.state.block_send(BID, TARGET, NOW + 3600.0, "平台不可达")
        hits, notes = _pool(eng)
        self.assertEqual(hits, [])
        self.assertTrue(any("发送隔离" in n for n in notes), notes)
        self.assertNotIn(TARGET, _ready_uids(_settle(eng)))


class StatusPageTest(unittest.TestCase):
    """状态页得说清：命中没有、回落没有、这一位在不在池里。"""

    def test_hit_line_names_the_target_and_says_no_fallback(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        lines = eng._directed_pool_lines(BID, TARGET, NOW)
        text = "\n".join(lines)
        self.assertIn("定向池：命中", text)
        self.assertIn(TARGET, text)
        self.assertIn("本轮是否回落普通榜：否", text)
        self.assertIn("在定向池里", text)

    def test_miss_line_gives_the_reason_and_says_fallback(self):
        eng = _engine(
            special_care_targets=["b1:u_target"],
            care_policy=["bot:b1:u_target=blocked"],
        )
        _seed(eng, BID, TARGET, urge=0.4)
        text = "\n".join(eng._directed_pool_lines(BID, TARGET, NOW))
        self.assertIn("定向池：未命中", text)
        self.assertIn("本轮是否回落普通榜：是", text)
        self.assertIn("没进定向池", text)

    def test_chain_text_contains_the_pool_block(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        text = eng._outreach_chain_text(BID, TARGET, NOW, "")
        self.assertIn("定向池：", text)
        self.assertIn("本轮是否回落普通榜：", text)


class PreviewConsistencyTest(unittest.TestCase):
    """预览与真实一轮同口径：真发时只从池里挑，预览就不许展示别人。"""

    def _engine_with_two(self):
        eng = _engine(special_care_targets=["b1:u_target"])
        _seed(eng, BID, TARGET, urge=0.4)
        _seed(eng, BID, HOT, urge=4.0)

        async def _fake_preview(bid, uid, u, urge, now, core_root):
            return "刚看到你上次说的那件事，后来怎么样了"

        eng._preview_one = _fake_preview
        return eng

    def test_preview_shows_the_directed_target(self):
        eng = self._engine_with_two()
        text = _run(eng._preview_run(BID, NOW, ""))
        self.assertIn(TARGET, text)
        self.assertIn("定向池指定", text)
        self.assertNotIn(HOT, text, "真实一轮不会补发普通榜，预览也不该拿别人当样例")

    def test_preview_falls_back_to_ordinary_ranking(self):
        eng = _engine()
        _seed(eng, BID, TARGET, urge=0.4)
        _seed(eng, BID, HOT, urge=4.0)

        async def _fake_preview(bid, uid, u, urge, now, core_root):
            return "刚看到你上次说的那件事，后来怎么样了"

        eng._preview_one = _fake_preview
        text = _run(eng._preview_run(BID, NOW, ""))
        self.assertIn(HOT, text)
        self.assertNotIn("定向池指定", text)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class RoundNoFallbackTest(unittest.TestCase):
    """定向池命中后，同一角色本轮不再从普通榜补发（一轮一条）。"""

    def _engine(self, hit: bool):
        from test_v12742_round_and_quotes import _RoundEngine

        class _DirectedRoundEngine(_RoundEngine):
            def settle_minds(self, *a, **k):
                ready = super().settle_minds(*a, **k)
                bid = a[0] if a else k.get("bid", "bot1")
                self._directed_round = {bid: [("u0", 0.4)]} if hit else {}
                return ready

        eng = _DirectedRoundEngine(n_users=2, budget=3)
        eng.cfg.special_care_targets = ["bot1:u0"]
        return eng

    def test_only_the_directed_target_is_tried(self):
        eng = self._engine(hit=True)
        _run(eng.try_once())
        self.assertEqual(eng.attempts, 1, "普通榜上的人这轮必须让路，不许补发")

    def test_without_a_hit_the_ordinary_round_still_runs(self):
        eng = self._engine(hit=False)
        _run(eng.try_once())
        self.assertEqual(eng.attempts, 2, "池里没人就该照常按念头榜挑")
