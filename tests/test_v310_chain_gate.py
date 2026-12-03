# -*- coding: utf-8 -*-
"""v3.1.0 条目 1/3：同目标撞车单列、预览结论与门槛同源。

钉死两件事（用户 m03918 明确要求）：

1. private_same_target_gap 单独成行、不参与前 8 排行——它是多角色机制的核心
   验收指标，不能被 awaiting_reply 这类大户挤出页面；
2. 预览结论必须和真实发送判定用同一个门槛函数（desire.effective_gate），
   不能出现「念头 4.00 ……还没攒够（要到 2.10）」这种自相矛盾。

另钉一条边界：preview 只是说明文字，改不了闸门判定与投递行为。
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
    api.logger = logging.getLogger("autonomous_social_v310_chain_gate_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import desire  # noqa: E402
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


def _u(**over) -> dict:
    u = {
        "umo": "aiocqhttp:FriendMessage:u1",
        "last_seen": NOW - 2 * 3600.0 - 60,
        "last_spoken": NOW - 2 * 3600.0,
        "last_message": "今天路上好堵",
        "last_spoken_text": "那你早点休息吧",
        "conversation": [
            {"dir": "in", "text": "今天路上好堵", "ts": NOW - 2 * 3600.0 - 600},
            {"dir": "out", "text": "那你早点休息吧", "ts": NOW - 2 * 3600.0},
        ],
        "pending_result": "replied",
        "silent_sent": 0,
    }
    u.update(over)
    return u


def _seed(eng: SocialEngine, bid: str, uid: str, u: dict) -> None:
    eng.state.user(bid, uid).update(u)
    eng.state.mark_dirty()


# ─── 条目 3：预览结论与门槛同源 ─────────────────────────────


class PreviewConclusionTest(unittest.TestCase):
    def _why(self, eng: SocialEngine, preview: bool, **over) -> str:
        uid = "u_preview"
        _seed(eng, "b1", uid, _u(**over))
        return eng._why_not_sending("b1", uid, NOW, preview=preview)

    def test_preview_says_enough_never_short(self):
        """用户点名的第一条：urge 4.00 / gate 2.10 / 预览，不许出现「没攒够」。"""
        eng = _engine()
        txt = self._why(eng, True, urge=4.0, fire_gate=2.10, no_reply_streak=0)
        self.assertNotIn("没攒够", txt)
        self.assertIn("只生成", txt)
        self.assertIn("不投递", txt)
        self.assertIn("闸门都过了", txt)
        self.assertIn("4.00", txt)
        self.assertIn("2.10", txt)

    def test_raised_gate_shows_the_real_number(self):
        """用户点名的第二条：fire_gate 抬到 2.75 就显示 2.75，不能还写 2.10。"""
        eng = _engine()
        txt = self._why(eng, True, urge=4.0, fire_gate=2.75, no_reply_streak=0)
        self.assertIn("2.75", txt)
        self.assertNotIn("2.10", txt)

    def test_below_gate_says_not_yet_with_the_real_gate(self):
        eng = _engine()
        txt = self._why(eng, True, urge=1.2, fire_gate=2.10, no_reply_streak=0)
        self.assertIn("念头还没到", txt)
        self.assertIn("1.20", txt)
        self.assertIn("2.10", txt)
        self.assertIn("被冷落抬高", txt)

    def test_non_preview_stays_conservative(self):
        """非预览不能暗示「马上要发」：只说规则闸没拦，不说投不投。"""
        eng = _engine()
        txt = self._why(eng, False, urge=4.0, fire_gate=2.10, no_reply_streak=0)
        self.assertIn("规则闸未发现拦截", txt)
        self.assertNotIn("不投递", txt)
        self.assertNotIn("马上", txt)

    def test_gate_helper_is_the_send_decision_function(self):
        """cap 同源：助手结果必须逐字等于发送判定用的 effective_gate(…, URGE_CEILING)。"""
        eng = _engine()
        u = _u(urge=3.0, fire_gate=2.55, no_reply_streak=1)
        _seed(eng, "b1", "u_same", u)
        got = SocialEngine._fire_gate_for(eng.state.find_user("b1", "u_same"))
        want = desire.effective_gate(u, desire.URGE_CEILING)
        self.assertAlmostEqual(got, want, places=6)
        # streak=1 按 STREAK_GATE_STEP 抬高（当前 0.05），关键是不等于裸 fire_gate
        self.assertAlmostEqual(got, 2.60, places=6)

    def test_chain_conclusion_matches_preview_and_status(self):
        """同一组数字：预览态说「只生成、不投递」，状态页态说「规则闸未发现拦截」。"""
        eng = _engine()
        why_p = self._why(eng, True, urge=4.0, fire_gate=2.10, no_reply_streak=0)
        why_s = eng._why_not_sending("b1", "u_preview", NOW)
        self.assertIn("不投递", why_p)
        self.assertNotIn("不投递", why_s)
        chain_p = eng._outreach_chain_text("b1", "u_preview", NOW, why_p, preview=True)
        chain_s = eng._outreach_chain_text("b1", "u_preview", NOW, why_s)
        self.assertIn("【主动链路】", chain_p)
        self.assertIn("- 角色：", chain_p)
        self.assertIn("- 目标：u_preview", chain_p)
        self.assertIn(why_p, chain_p)
        self.assertIn(why_s, chain_s)
        self.assertAlmostEqual(
            float(why_p.split("门槛 ")[1].split("）")[0]), 2.10, places=2
        )


# ─── 条目 1：同目标撞车单列 ─────────────────────────────────


ST = "private_same_target_gap"


class SameTargetGapTest(unittest.TestCase):
    def test_block_records_the_target_uid(self):
        eng = _engine()
        eng._blocked(ST, "她两分钟前刚找过 3881756548，别撞车", uid="3881756548", bid="b1")
        row = eng._gate_trace[-1]
        self.assertEqual(row["code"], ST)
        self.assertEqual(row["detail"]["uid"], "3881756548")
        self.assertEqual(row["detail"]["bid"], "b1")

    def test_counts_survive_but_code_leaves_the_top_ranking(self):
        """10 个大户压在前面，它也不能被挤掉：top 里没有它，same_target 里有。"""
        eng = _engine()
        for i in range(10):
            for _ in range(9 - i):
                eng._blocked(f"noise_{i}", "别的原因")
        eng._blocked(ST, "撞车了", uid="3881756548")
        rep = eng.gate_report()
        codes = [row[0] for row in rep["top"]]
        self.assertNotIn(ST, codes)
        self.assertEqual(len(codes), 8)
        self.assertEqual(rep["counts_today"][ST], 1)
        self.assertEqual(rep["same_target"]["today"], 1)
        self.assertEqual(rep["same_target"]["last"]["detail"]["uid"], "3881756548")
        self.assertTrue(rep["same_target"]["last"]["text"])

    def test_gate_text_has_its_own_line_with_target(self):
        eng = _engine()
        for i in range(10):
            for _ in range(9 - i):
                eng._blocked(f"noise_{i}", "别的原因")
        eng._blocked(ST, "撞车了", uid="3881756548")
        txt = eng._gate_text()
        self.assertIn("同目标撞车", txt)
        self.assertIn("今日 1 次", txt)
        self.assertIn("目标：3881756548", txt)
        self.assertIn("最近一次", txt)
        # 前 8 排行里不能再重复出现这个码
        head = txt.split("同目标撞车")[0]
        self.assertNotIn(ST, head)

    def test_gate_text_says_zero_explicitly(self):
        """开着但今天没撞过 → 明说「今天还没有」，不然和「没这功能」长得一样。"""
        eng = _engine(private_same_target_gap_seconds=60)
        eng._blocked("cooldown", "离上一条才过 5 分钟")
        txt = eng._gate_text()
        self.assertIn("今天还没有", txt)

    def test_gate_text_says_disabled_when_gap_is_zero(self):
        eng = _engine(private_same_target_gap_seconds=0)
        eng._blocked("cooldown", "离上一条才过 5 分钟")
        txt = eng._gate_text()
        self.assertIn("已关闭", txt)

    def test_gate_text_shows_it_even_with_no_other_reason(self):
        """trace 被挤空、只剩当天计数：这段也不能整段消失。"""
        eng = _engine(private_same_target_gap_seconds=60)
        eng._gate_counts[ST] = 2
        txt = eng._gate_text()
        self.assertIn("今日 2 次", txt)

    def test_fresh_engine_still_says_nothing_happened(self):
        """全新状态：这段也要出来，写「今天还没有」，而不是整段消失。"""
        eng = _engine()
        txt = eng._gate_text()
        self.assertIn("同目标撞车", txt)
        self.assertIn("今天还没有", txt)


if __name__ == "__main__":
    unittest.main()
