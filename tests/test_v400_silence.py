"""v4.0.0：对方沉默不再「全面停发」，改成「放慢节奏 + 一句回访」。

v1.28.9 的设计是：对方连着几天没开口就**全面**停发（连问候也停），只有对方先
开口才恢复。用户的验收标准推翻了它——「新装 24 小时 ≥3 条主动消息，其中 ≥1 条
不依赖对方先开口」。真忙的人恰恰不会先开口，于是这条闸把人永久锁在「等对方先
说话」里，她安静地消失，主人只看到「她好几天没动静」。

v4.0.0 把同一件事拆成两个都不断言的出口：

1. silent_giveup_days > 0 时，_gap_left 把最小间隔乘 SILENT_PRESSURE_FACTOR
   （2.5 倍）——节奏变慢，念头还在；
2. 沉默满 SILENT_CHECKIN_DAYS（7 天）时发一句预置的「我在，你忙你的」，
   每段沉默只发一次，不提问、不讨要回应。

本文件盯五件事：放慢倍数、硬闸真的没了、回访判据的每个边界、回访走预置文本
且落在模型闸门之前、面板文案不再说「回避/停发」。

按仓库惯例自带最小 astrbot 桩。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

# ─── 路径与最小 astrbot 桩（与其它测试同款，幂等） ───
_HERE = Path(__file__).resolve().parent
if (_HERE.parent / "_conf_schema.json").is_file():
    PLUGIN_ROOT = _HERE.parent
else:
    PLUGIN_ROOT = _HERE.parent / "astrbot_plugin_autonomous_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v400_silence_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.config import (  # noqa: E402
    SILENT_CHECKIN_DAYS,
    SILENT_GIVEUP_DAYS_DEFAULT,
    SILENT_GIVEUP_DAYS_MAX,
    SILENT_GIVEUP_DAYS_MIN,
    SILENT_PRESSURE_FACTOR,
    SocialConfig,
)
from social.engine import SILENCE_CHECKIN_TEXT, SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400.0


class _Clock:
    """可控时间源（引擎的 _time() 会做单调钳制，所以固定时刻就够）。"""

    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _engine(**cfg) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=_Clock(),
    )
    # 间隔抖动关掉：本文件断言的是倍数关系，抖动会让数字每次都变。
    eng.cfg.gap_jitter_low = 0.0
    eng.cfg.gap_jitter_high = 0.0
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _quiet_off(eng: SocialEngine) -> SocialEngine:
    """把安静时段压成零长：断言结果不能取决于跑测试时本机是几点。"""
    eng.cfg.quiet_start = 0
    eng.cfg.quiet_end = 0
    return eng


def _user(eng: SocialEngine, bid: str = "b1", uid: str = "u1", **fields):
    """在 state 里造一个用户条目（umo 必须直接赋值，默认结构里是空串）。"""
    user = eng.state.user(bid, uid)
    user["umo"] = "aiocqhttp:private:u1"
    user["__uid"] = uid
    user.update(fields)
    return user


# ─── 1. 放慢，而不是停发 ──────────────────────────────────────────


class SilenceOnlySlowsTest(unittest.TestCase):
    """沉默唯一的机械后果是「间隔乘 2.5」——这是本功能与旧「回避」的分界线。"""

    def _pair(self, **fields):
        off = _quiet_off(_engine(silent_giveup_days=0))
        on = _quiet_off(_engine(silent_giveup_days=3))
        u_off = _user(off, **fields)
        u_on = _user(on, **fields)
        return off, u_off, on, u_on

    def test_silence_multiplies_the_gap_by_the_pressure_factor(self):
        fields = dict(last_seen=NOW - 4 * DAY, silent_sent=2, last_sent=NOW - 100)
        off, u_off, on, u_on = self._pair(**fields)
        gap_off = off._gap_left(u_off, "mid", NOW)
        gap_on = on._gap_left(u_on, "mid", NOW)
        # 中档（mid）在档位表里等于「中档基准」，所以缩放系数正好是 1：
        # 间隔就是 min_gap_minutes，放慢后是它的 2.5 倍。用配置算期望值，
        # 免得默认值一改这里就跟着红（红的该是「倍数」，不是「60 分钟」）。
        base_minutes = float(off.cfg.min_gap_minutes)
        self.assertAlmostEqual(
            gap_on - gap_off,
            base_minutes * 60.0 * (SILENT_PRESSURE_FACTOR - 1),
            places=6,
        )

    def test_peer_who_just_spoke_is_not_slowed(self):
        fields = dict(last_seen=NOW - 60, silent_sent=2, last_sent=NOW - 100)
        off, u_off, on, u_on = self._pair(**fields)
        self.assertAlmostEqual(
            off._gap_left(u_off, "mid", NOW), on._gap_left(u_on, "mid", NOW), places=6
        )

    def test_special_care_never_gets_slowed(self):
        """特别关心的人沉默多久都该被找：那条路完全不看沉默。"""
        fields = dict(last_seen=NOW - 30 * DAY, silent_sent=9, last_sent=NOW - 100)
        off, u_off, on, u_on = self._pair(**fields)
        self.assertAlmostEqual(
            off._gap_left(u_off, "mid", NOW, special_care=True),
            on._gap_left(u_on, "mid", NOW, special_care=True),
            places=6,
        )

    def test_turning_it_off_keeps_the_old_pace(self):
        """默认就是 0（关）：连放慢都不做，回到「对方多久没开口都照常」。"""
        eng = _quiet_off(_engine(silent_giveup_days=0))
        u = _user(eng, last_seen=NOW - 30 * DAY, silent_sent=9, last_sent=NOW - 100)
        self.assertAlmostEqual(
            eng._gap_left(u, "mid", NOW),
            float(eng.cfg.min_gap_minutes) * 60.0 - 100,
            places=6,
        )


# ─── 2. 硬闸真的没了 ─────────────────────────────────────────────


class NoHardBlockTest(unittest.TestCase):
    """三道闸 + 面板 + 收口都不再把沉默当「不许说话」。"""

    def _silent(self, **cfg):
        cfg.setdefault("silent_giveup_days", 3)
        eng = _quiet_off(_engine(**cfg))
        u = _user(eng, last_seen=NOW - 4 * DAY, silent_sent=3, last_message="嗯")
        return eng, u

    def test_avoidance_note_is_always_empty(self):
        eng, u = self._silent()
        self.assertEqual(eng._avoidance_note(u, NOW), "")
        u["last_seen"] = NOW - 40 * DAY
        self.assertEqual(eng._avoidance_note(u, NOW), "")

    def test_gate_reason_does_not_report_silence(self):
        eng, u = self._silent()
        why = eng.gate_reason("b1", "u1", u, NOW, None)
        self.assertNotIn("没开口", why)
        self.assertNotIn("先不主动", why)

    def test_greet_gate_does_not_report_silence(self):
        """问候是唯一绕过 pending 的路径，旧版正是它把「每天一句早安」也停了。"""
        eng, u = self._silent()
        for kind in ("morning", "night", "midday"):
            with self.subTest(kind=kind):
                self.assertNotIn("没开口", eng.greet_gate("b1", "u1", u, NOW, None, kind=kind))

    def test_thread_gate_does_not_report_silence(self):
        eng, u = self._silent()
        self.assertNotIn("没开口", eng.thread_gate("b1", "u1", u, NOW, None))

    def test_thread_mark_says_slowed_not_avoiding(self):
        eng, u = self._silent()
        mark = eng._thread_mark("b1", "u1", NOW, u)
        self.assertIn("放慢中", mark)
        self.assertIn("4 天没开口", mark)
        self.assertNotIn("回避中", mark)

    def test_thread_mark_is_quiet_by_default(self):
        """默认 0：沉默再久面板也不该多一行，否则等于把「关掉的规则」画出来。"""
        eng = _quiet_off(_engine(silent_giveup_days=0))
        u = _user(eng, last_seen=NOW - 40 * DAY, silent_sent=9)
        self.assertNotIn("放慢中", eng._thread_mark("b1", "u1", NOW, u))


# ─── 3. 回访判据的每个边界 ───────────────────────────────────────


class SilenceCheckinTest(unittest.TestCase):
    """「我在，你忙你的」——每段沉默只发一次，且必须真的沉默够了才发。"""

    def _eng(self, **cfg):
        return _quiet_off(_engine(**cfg))

    def test_checkin_fires_after_the_threshold(self):
        eng = self._eng()
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent=2)
        self.assertEqual(eng._silence_checkin_text(u, NOW), SILENCE_CHECKIN_TEXT)

    def test_not_before_the_threshold(self):
        eng = self._eng()
        u = _user(eng, last_seen=NOW - 6.9 * DAY, silent_sent=2)
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_threshold_is_seven_days(self):
        self.assertEqual(float(SILENT_CHECKIN_DAYS), 7.0)

    def test_needs_a_sent_message_during_the_silence(self):
        """她这段时间一条都没发过 → 谈不上「我还在」，先由正常链路找一次。"""
        eng = self._eng()
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent=0)
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_needs_a_real_last_seen(self):
        """播种/老数据里 last_seen=0 不算「沉默」——没有起点就没有天数。"""
        eng = self._eng()
        u = _user(eng, last_seen=0.0, silent_sent=5)
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_once_per_silence_window(self):
        eng = self._eng()
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent=2, silence_checkin_at=NOW - 60)
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_a_new_silence_window_earns_a_new_checkin(self):
        """对方开口过（last_seen 变新），又沉默了 7 天、且距上次回访超过 30 天 → 再发一次。"""
        eng = self._eng()
        u = _user(
            eng,
            last_seen=NOW - 8 * DAY,
            silent_sent=2,
            silence_checkin_at=NOW - 31 * DAY,
        )
        self.assertEqual(eng._silence_checkin_text(u, NOW), SILENCE_CHECKIN_TEXT)

    def test_same_user_is_throttled_to_once_per_thirty_days(self):
        """v4.3.7：同一句固定文本给同一个人 30 天内只发一次。

        原来「每段沉默一次」——对方一开口又沉默，她就再发一次同一句；
        长期不回的人会反复收到，读起来像定时催收。
        """
        eng = self._eng()
        u = _user(
            eng,
            last_seen=NOW - 8 * DAY,
            silent_sent=2,
            silence_checkin_at=NOW - 20 * DAY,
        )
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_global_gap_blocks_a_second_person(self):
        """v4.3.7：同一句 7 天内只发给一个人——多人同时沉默时不能轮流转。"""
        eng = self._eng()
        eng._m["silence_checkin_global_at"] = NOW - 2 * DAY
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent=2)
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")

    def test_global_gap_expires(self):
        """过了 7 天就允许发给下一个人。"""
        eng = self._eng()
        eng._m["silence_checkin_global_at"] = NOW - 8 * DAY
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent=2)
        self.assertEqual(eng._silence_checkin_text(u, NOW), SILENCE_CHECKIN_TEXT)

    def test_text_is_not_a_question(self):
        """不提问、不讨要说法：一句话说完就完。"""
        self.assertEqual(SILENCE_CHECKIN_TEXT, "我在，你忙你的")
        for mark in ("?", "？", "吗", "好不好", "在不在"):
            self.assertNotIn(mark, SILENCE_CHECKIN_TEXT)

    def test_dirty_fields_do_not_raise(self):
        eng = self._eng()
        u = _user(eng, last_seen=NOW - 8 * DAY, silent_sent="abc", silence_checkin_at="x")
        self.assertEqual(eng._silence_checkin_text(u, NOW), "")


# ─── 4. 回访接在链路的哪一环 ─────────────────────────────────────


class SpeakInnerWiringTest(unittest.TestCase):
    """回访必须是**预置文本**，并且落在模型闸门之前。

    落在模型后面的话，模型在这种局面最爱写「你是不是不想理我」或者干脆答 NO，
    而这句话的意义正是「不经过判断，也一定说得出口」。
    """

    def setUp(self) -> None:
        self.src = inspect.getsource(SocialEngine._speak_inner)

    def test_checkin_runs_before_the_model_gate(self):
        self.assertIn("_silence_checkin_text", self.src)
        self.assertLess(
            self.src.index("_silence_checkin_text"),
            self.src.index("if parts is None and allow_veto:"),
            "沉默回访被排到模型闸门后面了：模型一否决，这句话就永远发不出去",
        )

    def test_checkin_does_not_ask_the_model(self):
        start = self.src.index("_silence_checkin_text")
        end = self.src.index("if parts is None and allow_veto:")
        block = self.src[start:end]
        self.assertIn("parts = [_checkin]", block)
        # 只认「真的调用」，不认注释里的名字：这一段前后都有解释性注释会提到
        # _generate_parts / _decide_proactive，按裸字符串断言会被注释误伤。
        self.assertNotIn("await SocialEngine._generate_parts(", block)
        self.assertNotIn("await SocialEngine._decide_proactive(", block)

    def test_checkin_stamps_the_window(self):
        start = self.src.index("_silence_checkin_text")
        end = self.src.index("if parts is None and allow_veto:")
        self.assertIn("silence_checkin_at", self.src[start:end])


# ─── 5. 面板文案 ─────────────────────────────────────────────────


class SilencePanelTest(unittest.TestCase):
    """主人看到「她好几天没动静」时，面板必须说清是「放慢」而不是「停了」。"""

    def test_status_line_is_on(self):
        eng = _quiet_off(_engine(silent_giveup_days=3))
        text = eng._avoidance_status_text()
        self.assertIn("沉默降频", text)
        self.assertIn("3 天", text)
        self.assertIn("2.5 倍", text)
        self.assertIn("不会停发", text)
        self.assertNotIn("全面停发", text)

    def test_status_line_is_off(self):
        eng = _quiet_off(_engine(silent_giveup_days=0))
        text = eng._avoidance_status_text()
        self.assertIn("沉默降频", text)
        self.assertIn("关", text)

    def test_status_page_carries_the_line(self):
        eng = _quiet_off(_engine(silent_giveup_days=3))
        _user(eng, last_seen=NOW - 4 * DAY, silent_sent=3)
        text = asyncio.run(eng.status_text())
        self.assertIn("- 沉默降频：开", text)
        self.assertIn("｜对方已 4 天没开口（放慢中）", text)


# ─── 6. 配置默认值与范围 ─────────────────────────────────────────


class SilentGiveupConfigTest(unittest.TestCase):
    def test_default_is_zero(self):
        """默认 0：新装不该被一条自己没选过的规则放慢。"""
        self.assertEqual(SocialConfig().silent_giveup_days, 0)
        self.assertEqual(SILENT_GIVEUP_DAYS_DEFAULT, 0)
        self.assertEqual(SocialConfig.from_astrbot({}).silent_giveup_days, 0)

    def test_schema_default_is_zero(self):
        import json

        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(schema["silent_giveup_days"]["default"], 0)

    def test_still_configurable(self):
        self.assertEqual(
            SocialConfig.from_astrbot({"silent_giveup_days": 3}).silent_giveup_days, 3
        )

    def test_range_and_clamp(self):
        self.assertEqual(SILENT_GIVEUP_DAYS_MIN, 0)
        self.assertEqual(SILENT_GIVEUP_DAYS_MAX, 30)
        self.assertEqual(
            SocialConfig.from_astrbot({"silent_giveup_days": -1}).silent_giveup_days, 0
        )
        self.assertEqual(
            SocialConfig.from_astrbot({"silent_giveup_days": 999}).silent_giveup_days, 30
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
