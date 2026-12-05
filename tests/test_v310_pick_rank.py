# -*- coding: utf-8 -*-
"""v3.1.0 条目 4：找对人多因子排序 + 状态页「为什么没选她」。

钉死的东西：
  · 念头仍是主序——排序分再高也压不过念头差；
  · 同分（真机上一批人都是 4.00）时才看第二层：回避中、待回复、矩阵限制扣分，
    这个角色的特别关心、最近真的说过话加分；
  · 状态页要能一句话说清「为什么没选她」，不能只给一句「没选中」。
"""

from __future__ import annotations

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
    api.logger = logging.getLogger("autonomous_social_v310_rank_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.clock import QUIET_CLOCK_LOCAL  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _engine(now: float = NOW, **cfg) -> SocialEngine:
    tmp = str(Path(tempfile.mkdtemp()) / "state.json")
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=tmp,
        data_dir=str(Path(tmp).parent),
        time_source=_Clock(now),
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


def _u(uid: str = "u1", **over) -> dict:
    u = {
        "umo": f"aiocqhttp:FriendMessage:{uid}",
        "last_seen": NOW - 3600.0,
        "last_spoken": NOW - 2 * 3600.0,
        "last_message": "在忙",
        "last_spoken_text": "那你先忙",
        "conversation": [
            {"dir": "in", "text": "在忙", "ts": NOW - 3600.0},
            {"dir": "out", "text": "那你先忙", "ts": NOW - 2 * 3600.0},
        ],
        "pending_result": "replied",
        "silent_sent": 0,
        "urge": 4.0,
        "fire_gate": 2.10,
        "no_reply_streak": 0,
    }
    u.update(over)
    return u


def _seed(eng: SocialEngine, bid: str, uid: str, **over) -> None:
    eng.state.user(bid, uid).update(_u(uid, **over))
    eng.state.mark_dirty()


class CandidateScoreTest(unittest.TestCase):
    def test_clean_user_has_no_penalty(self):
        eng = _engine()
        _seed(eng, "b1", "u_clean")
        u = eng.state.find_user("b1", "u_clean")
        sc, plus, minus = eng._candidate_score("b1", "u_clean", u, 4.0, NOW)
        self.assertGreater(sc, 0.0)
        self.assertEqual(minus, [])
        self.assertIn("6 小时内真的说过话", plus)

    def test_silence_costs_score_but_does_not_remove(self):
        """v4.0.0：对方沉默仍是扣分项（排到后面），但不再是「回避=别找她」。

        旧断言看的是「回避中」这条理由，它来自 silent_giveup_days——那个函数
        在配置为 0 时恒为 0，而 0 现在是默认值，于是沉默事实会整个消失。
        现在扣分看的是实测天数（_peer_silent_days），与开关无关。
        """
        eng = _engine()
        _seed(
            eng, "b1", "u_silent",
            last_seen=NOW - 10 * 86400.0, silent_sent=3, conversation=[],
        )
        u = eng.state.find_user("b1", "u_silent")
        sc, _plus, minus = eng._candidate_score("b1", "u_silent", u, 4.0, NOW)
        self.assertLess(sc, 0.0)
        self.assertTrue(any("10 天没开口" in m for m in minus), minus)
        self.assertFalse(any("回避" in m for m in minus), minus)

    def test_waiting_reply_is_penalised(self):
        eng = _engine()
        _seed(eng, "b1", "u_wait", pending_result="waiting")
        u = eng.state.find_user("b1", "u_wait")
        _sc, _plus, minus = eng._candidate_score("b1", "u_wait", u, 4.0, NOW)
        self.assertTrue(any("等着对方回" in m for m in minus))

    def test_special_care_this_role_adds(self):
        eng = _engine()
        _seed(eng, "b1", "u_care", special_care=True)
        u = eng.state.find_user("b1", "u_care")
        sc_care, plus, _m = eng._candidate_score("b1", "u_care", u, 4.0, NOW)
        self.assertIn("这个角色的特别关心", plus)
        _seed(eng, "b1", "u_plain")
        u2 = eng.state.find_user("b1", "u_plain")
        sc_plain, _p2, _m2 = eng._candidate_score("b1", "u_plain", u2, 4.0, NOW)
        self.assertGreater(sc_care, sc_plain)


class RankOrderTest(unittest.TestCase):
    def _order(self, eng: SocialEngine, bid: str = "b1"):
        moment = eng._moment_of(bid, NOW)
        ready = eng.settle_minds(bid, NOW, moment, None, None, min_urge=0.0)
        return [uid for uid, _u, _urge in ready]

    def test_urge_still_beats_every_bonus(self):
        """排序分只有 ±0.7，压不过念头差——不然就把节奏改乱了。"""
        eng = _engine()
        _seed(eng, "b1", "u_high", urge=3.60, special_care=True)
        _seed(eng, "b1", "u_low", urge=3.20, pending_result="waiting")
        order = self._order(eng)
        self.assertLess(order.index("u_high"), order.index("u_low"))

    def test_tie_at_full_urge_puts_avoidance_last(self):
        eng = _engine()
        _seed(eng, "b1", "u_clean", urge=4.0)
        _seed(
            eng, "b1", "u_avoid", urge=4.0,
            last_seen=NOW - 10 * 86400.0, silent_sent=3, conversation=[],
        )
        order = self._order(eng)
        self.assertLess(order.index("u_clean"), order.index("u_avoid"))

    def test_tie_at_full_urge_prefers_special_care(self):
        eng = _engine()
        _seed(eng, "b1", "u_plain", urge=4.0)
        _seed(eng, "b1", "u_care", urge=4.0, special_care=True)
        order = self._order(eng)
        self.assertLess(order.index("u_care"), order.index("u_plain"))


class PickRankTextTest(unittest.TestCase):
    def test_first_place_says_so(self):
        eng = _engine()
        _seed(eng, "b1", "u_first", urge=4.0)
        _seed(eng, "b1", "u_second", urge=3.0)
        line = eng._pick_rank_text("b1", "u_first", NOW)
        self.assertIn("找对人", line)
        self.assertIn("第 1/2", line)
        self.assertNotIn("为什么没选她", line)

    def test_second_place_explains_why_not_her(self):
        eng = _engine()
        _seed(eng, "b1", "u_first", urge=4.0)
        _seed(eng, "b1", "u_second", urge=3.0)
        line = eng._pick_rank_text("b1", "u_second", NOW)
        self.assertIn("为什么没选她", line)
        self.assertIn("u_first", line)
        self.assertIn("念头更高", line)

    def test_tie_explains_the_penalty(self):
        eng = _engine()
        _seed(eng, "b1", "u_clean", urge=4.0)
        _seed(eng, "b1", "u_silent", urge=4.0,
              last_seen=NOW - 10 * 86400.0, silent_sent=3, conversation=[])
        line = eng._pick_rank_text("b1", "u_silent", NOW)
        self.assertIn("为什么没选她", line)
        self.assertIn("扣分项", line)
        self.assertIn("10 天没开口", line)

    def test_unknown_user_returns_empty(self):
        eng = _engine()
        _seed(eng, "b1", "u_first")
        self.assertEqual(eng._pick_rank_text("b1", "nobody", NOW), "")

    def test_rank_line_appears_in_chain(self):
        eng = _engine()
        _seed(eng, "b1", "u_first", urge=4.0)
        _seed(eng, "b1", "u_second", urge=3.0)
        why = eng._why_not_sending("b1", "u_second", NOW, preview=True)
        chain = eng._outreach_chain_text("b1", "u_second", NOW, why, preview=True)
        self.assertIn("找对人：", chain)
        self.assertIn("为什么没选她", chain)
        # 结论仍然是最后一行，不被排序行顶掉
        self.assertTrue(chain.splitlines()[-1].startswith("- 当前结论："))


if __name__ == "__main__":
    unittest.main()
