# -*- coding: utf-8 -*-
"""v3.1.0 条目 2：心流状态机（说完没有 / flow_single 与 flow_thread）。

钉死的三件事：
  · alive=30 分钟只说「上次接话的对象还在活跃窗口」，**不代表**对方这一句说完；
    「说完没有」是独立记录 + 8 秒短窗口，谁把两者混用谁就把这个测试搞红；
  · 上次接的人换掉了（现在说话的是别人）→ 只能算接一句（flow_single），
    不能拿「接力」的身份去插别人的对话；
  · 等对方说完、模型答 NO、验收打回，三种「没接」都要留下原因，
    状态页才分得清「没机会」和「她判断接不上」。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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
    api.logger = logging.getLogger("autonomous_social_v310_flow_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import state as state_mod  # noqa: E402
from social.clock import QUIET_CLOCK_LOCAL  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _engine(now: float = NOW) -> SocialEngine:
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
    eng._night_windows = {}
    eng._city_offset = {}
    eng.running = True
    return eng


def _group(eng: SocialEngine, bid: str = "b1", gid: str = "g1", **over):
    g = eng.state.group(bid, gid)
    g["umo"] = f"aiocqhttp:GroupMessage:{gid}"
    g["flow_open_until"] = NOW + 600.0
    g.update(over)
    eng.state.mark_dirty()
    return g


class UtterDoneTest(unittest.TestCase):
    def test_unfinished_tail_waits(self):
        done, why = state_mod.utter_done("我今天，", 2.0, 1)
        self.assertFalse(done)
        self.assertIn("没打完", why)

    def test_complete_sentence_is_ready_even_if_just_arrived(self):
        done, why = state_mod.utter_done("在吗", 1.0, 1)
        self.assertTrue(done)
        self.assertIn("收尾", why)

    def test_burst_counts_as_done(self):
        done, why = state_mod.utter_done("我今天", 1.0, state_mod.FLOW_UTTER_BURST_COUNT)
        self.assertTrue(done)
        self.assertIn("连着说了", why)

    def test_open_tail_waits_then_gives_up(self):
        done, why = state_mod.utter_done("我跟你讲，", 10.0, 1)
        self.assertFalse(done)
        self.assertIn("没说完", why)
        done2, why2 = state_mod.utter_done("我跟你讲，", 25.0, 1)
        self.assertTrue(done2)
        self.assertIn("等够", why2)

    def test_complete_sentence_after_window_is_done(self):
        done, why = state_mod.utter_done("那我去吃饭了", 12.0, 1)
        self.assertTrue(done)
        self.assertIn("收尾", why)

    def test_privacy_mode_without_text_still_finishes(self):
        done, _why = state_mod.utter_done("", 9.0, 1)
        self.assertTrue(done)


class FlowUtterStateTest(unittest.TestCase):
    def test_no_turn_yet_fails_open(self):
        eng = _engine()
        _group(eng)
        utter = eng.state.flow_utter("b1", "g1", NOW)
        # 没有记录就判不了：按可以接放行，不能把心流卡死。
        self.assertTrue(utter["done"])
        self.assertFalse(utter["known"])
        self.assertIn("没有这一波的记录", utter["reason"])

    def test_fresh_turn_is_not_done(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "我今天，", NOW - 2.0)
        utter = eng.state.flow_utter("b1", "g1", NOW)
        self.assertFalse(utter["done"])
        self.assertEqual(utter["speaker"], "阿澈")
        self.assertEqual(utter["count"], 1)

    def test_reply_resets_the_burst(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "在吗", NOW - 30.0)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "在吗", NOW - 20.0)
        self.assertEqual(eng.state.flow_utter("b1", "g1", NOW)["count"], 2)
        eng.state.note_flow_reply("b1", "g1", NOW - 10.0, "在的", reply_to="阿澈")
        self.assertEqual(eng.state.flow_utter("b1", "g1", NOW)["count"], 0)


class FlowRoundIndependentTest(unittest.TestCase):
    def test_alive_does_not_mean_done(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_reply("b1", "g1", NOW - 60.0, "嗯嗯", reply_to="阿澈")
        eng.state.note_flow_turn("b1", "g1", "阿澈", "我跟你讲，", NOW - 2.0)
        rnd = eng.state.flow_round("b1", "g1")
        self.assertTrue(rnd["alive"])          # 30 分钟窗口里
        self.assertFalse(rnd["utter"]["done"])  # 但这一句没说完
        self.assertTrue(rnd["reply_participating"])

    def test_other_speaker_is_not_participating(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_reply("b1", "g1", NOW - 60.0, "嗯嗯", reply_to="阿澈")
        eng.state.note_flow_turn("b1", "g1", "小北", "我也在", NOW - 30.0)
        rnd = eng.state.flow_round("b1", "g1")
        self.assertTrue(rnd["alive"])
        self.assertFalse(rnd["reply_participating"])


class FlowModeTest(unittest.TestCase):
    def test_no_window_is_single(self):
        eng = _engine()
        _group(eng)
        mode, why = eng._flow_mode("b1", "g1", NOW)
        self.assertEqual(mode, "flow_single")
        self.assertIn("30 分钟窗口", why)

    def test_same_speaker_is_thread(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_reply("b1", "g1", NOW - 120.0, "嗯嗯", reply_to="阿澈")
        eng.state.note_flow_turn("b1", "g1", "阿澈", "然后呢", NOW - 40.0)
        mode, why = eng._flow_mode("b1", "g1", NOW)
        self.assertEqual(mode, "flow_thread")
        self.assertIn("阿澈", why)

    def test_switched_speaker_falls_back_to_single(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_reply("b1", "g1", NOW - 120.0, "嗯嗯", reply_to="阿澈")
        eng.state.note_flow_turn("b1", "g1", "小北", "你们在聊什么", NOW - 40.0)
        mode, why = eng._flow_mode("b1", "g1", NOW)
        self.assertEqual(mode, "flow_single")
        self.assertIn("接过了话头", why)

    def test_burst_is_thread_even_if_no_reply(self):
        eng = _engine()
        _group(eng, flow_open_until=NOW + 600.0)
        # 直接把窗口算成开着：alive 需要 last_flow_reply_to_at，这里用一次很旧的接话。
        eng.state.note_flow_reply("b1", "g1", NOW - 300.0, "嗯", reply_to="阿澈")
        eng.state.note_flow_turn("b1", "g1", "阿澈", "第一句", NOW - 60.0)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "第二句", NOW - 50.0)
        mode, _why = eng._flow_mode("b1", "g1", NOW)
        self.assertEqual(mode, "flow_thread")


class FlowGateTest(unittest.TestCase):
    def test_waits_when_not_done(self):
        eng = _engine()
        _group(eng)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "我跟你讲，", NOW - 2.0)
        asyncio.run(eng._flow_reply_inner("b1", "g1", NOW))
        g = eng.state.group("b1", "g1")
        self.assertIn("还没说完", str(g.get("flow_skip_reason") or ""))

    def test_passes_gate_when_done(self):
        eng = _engine()
        _group(eng)

        async def _boom(*_a, **_k):
            raise RuntimeError("no generator in this test")

        eng.generator = SimpleNamespace(group_message=_boom)
        eng.state.note_flow_turn("b1", "g1", "阿澈", "那我去吃饭了", NOW - 12.0)
        asyncio.run(eng._flow_reply_inner("b1", "g1", NOW))
        g = eng.state.group("b1", "g1")
        self.assertNotIn("还没说完", str(g.get("flow_skip_reason") or ""))

    def test_recheck_is_deduped_per_group(self):
        async def _run():
            eng = _engine()
            eng._schedule_flow_recheck("b1", "g1", 5.0)
            eng._schedule_flow_recheck("b1", "g1", 5.0)
            self.assertEqual(len(eng._flow_recheck), 1)
            for task in list(eng._bg_tasks):
                task.cancel()

        asyncio.run(_run())

    def test_status_page_shows_this_wave_and_skip(self):
        eng = _engine()
        _group(eng, group_name="测试群")
        eng.state.note_flow_turn("b1", "g1", "阿澈", "我跟你讲，", NOW - 2.0)
        eng.state.note_flow_mode("b1", "g1", "flow_single", NOW)
        eng.state.note_flow_skip("b1", "g1", NOW, "还没说完：才过了 2 秒")
        text = eng.group_status_text()
        self.assertIn("心流这一波", text)
        self.assertIn("阿澈", text)
        self.assertIn("还没说完", text)
        self.assertIn("接一句", text)
        self.assertIn("心流上次没接", text)


if __name__ == "__main__":
    unittest.main()
