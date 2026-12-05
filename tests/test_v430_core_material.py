"""v4.3.0：主动消息重新带上她自己的身体、日程、自我认知与目标。

根因（本轮源码核实）：`engine._speak_inner` 里 `core_context` 恒为空串，
`_brief_context_lines` / `_core_context_with_brief` 写好了却没有调用者，
`generator._material_block` 的 body 传的是 `{}`（注释还写着「Core body state is
not proactive-message material」），`_body_line` 全仓无调用者。于是主动消息里只剩
称呼、好感与关系档位——普通聊天里那个有身体、有日程、有自己目标的她，在主动消息里
不存在，两条链路读起来像两个人。

本文件盯三件事：
1. Core 契约 `self_view` 块被正确读进视图（角色级，脏数据不炸，老 Core 为空）；
2. 三个素材行函数各只给「最相关的一条」，且**不输出数值**；
3. 主动消息 prompt 里真的出现身体感觉、日程、自我认知，且背景行不再只有称呼。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if (_HERE.parent / "_conf_schema.json").is_file():
    PLUGIN_ROOT = _HERE.parent
else:
    PLUGIN_ROOT = _HERE.parent / "astrbot_plugin_autonomous_social"


def _install_stub() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v430_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.config import SocialConfig  # noqa: E402
from social.core_bridge import CoreBridge  # noqa: E402
from social.generator import (  # noqa: E402
    MessageGenerator,
    _body_line_from_brief,
    _day_line,
    _self_line,
)

NOW = 1_700_000_000.0


BRIEF = {
    "v": 4,
    "task": "proactive",
    "her": {"char_name": "小娜", "persona_label": "温柔"},
    "outfit": {"enabled": True, "text": "白色毛衣", "source": "manual"},
    "holiday": "",
    "routine": {"night_start_hour": 1.0, "night_end_hour": 9.0},
    "self_view": {
        "stable": ["我不是那种会一直追问的人，问过一次就够了"],
        "goal": "把手上那份个案笔记整理完",
        "focus": "明天要交的那页",
    },
    "self_state": {
        "available": True,
        "asleep": False,
        "energy_text": "有点累，但还撑得住",
        "feelings": [
            {"id": "f1", "text": "肩膀有点酸", "kind": "body", "salience": 0.8},
            {"id": "f2", "text": "心里有点空", "kind": "body", "salience": 0.6},
            {"id": "f3", "text": "第三条不该出现", "kind": "body", "salience": 0.4},
        ],
    },
    "day": {
        "doing": "整理个案笔记",
        "done": ["上午去了趟超市", "把衣服洗了"],
        "next": ["傍晚去趟邮局"],
        "wants": ["想喝点热的"],
    },
}


class SelfViewBlockTest(unittest.TestCase):
    def _view(self, contract):
        return CoreBridge("bridge", None)._build_self_view({"contract": contract}, "b1")

    def test_self_view_is_read_from_the_contract(self):
        view = self._view({"v": 4, "self_view": BRIEF["self_view"]})
        self.assertEqual(
            view["self_view"],
            {
                "stable": ["我不是那种会一直追问的人，问过一次就够了"],
                "goal": "把手上那份个案笔记整理完",
                "focus": "明天要交的那页",
            },
        )

    def test_stable_is_capped_at_two(self):
        view = self._view({
            "v": 4,
            "self_view": {"stable": ["一", "二", "三"], "goal": "", "focus": ""},
        })
        self.assertEqual(view["self_view"]["stable"], ["一", "二"])

    def test_old_core_without_the_block_is_empty(self):
        view = self._view({"v": 4, "identity": {"char_name": "小娜"}})
        self.assertEqual(view["self_view"], {})

    def test_dirty_blocks_do_not_crash(self):
        for contract in (
            {"v": 4, "self_view": "坏"},
            {"v": 4, "self_view": {"stable": "不是列表", "goal": {"x": 1}}},
            {"v": 4, "self_view": {"stable": [None, {"坏": 1}], "goal": ["坏"]}},
        ):
            with self.subTest(contract=contract):
                view = self._view(contract)
                self.assertIsInstance(view["self_view"], dict)

    def test_compact_does_not_consume_self_view(self):
        """自我认知不是「状态摘要」：compact() 输出不该因此多一个字。"""
        bridge = CoreBridge("bridge", None)
        old = bridge._build_self_view({"contract": {"v": 4, "persona": "小娜"}}, "b1")
        new = bridge._build_self_view(
            {"contract": {"v": 4, "persona": "小娜", "self_view": BRIEF["self_view"]}},
            "b1",
        )
        self.assertEqual(
            bridge.compact(old, include_weather=False),
            bridge.compact(new, include_weather=False),
        )


class SelfLineTest(unittest.TestCase):
    def test_carries_one_stable_line_and_one_goal(self):
        text = _self_line(BRIEF)
        self.assertIn("问过一次就够了", text)
        self.assertIn("把手上那份个案笔记整理完", text)
        self.assertNotIn("手上还挂着", text, "已经有自我认知+目标，不再塞第三条")

    def test_focus_is_used_when_there_is_no_goal(self):
        text = _self_line({"self_view": {"stable": [], "goal": "", "focus": "那页笔记"}})
        self.assertIn("那页笔记", text)

    def test_missing_or_dirty_brief_is_empty(self):
        for brief in ({}, {"self_view": None}, {"self_view": "坏"}, {"self_view": {"stable": [], "goal": "", "focus": ""}}):
            with self.subTest(brief=brief):
                self.assertEqual(_self_line(brief), "")

    def test_no_numbers_leak(self):
        text = _self_line({"self_view": {"stable": ["精力 62 的一个人"], "goal": "走 8000 步"}})
        # 原文里就有数字时不强行删（那是她自己的话），但函数不能自己加数值
        self.assertNotIn("好感", text)
        self.assertNotIn("档位", text)


class BodyLineFromBriefTest(unittest.TestCase):
    def test_feelings_and_energy_are_one_sentence(self):
        text = _body_line_from_brief(BRIEF)
        self.assertIn("肩膀有点酸", text)
        self.assertIn("有点累，但还撑得住", text)
        self.assertNotIn("第三条不该出现", text, "只取前两条")
        self.assertIn("不要在消息里报告", text)

    def test_asleep_is_said_in_words(self):
        text = _body_line_from_brief({"self_state": {"asleep": True, "feelings": []}})
        self.assertIn("快要睡着了", text)

    def test_no_numbers_from_state(self):
        text = _body_line_from_brief({
            "self_state": {"energy": 62.0, "social_energy": 71.0, "hunger": 30.0, "feelings": []},
        })
        self.assertNotIn("62", text)
        self.assertNotIn("71", text)

    def test_missing_state_is_empty(self):
        for brief in ({}, {"self_state": "坏"}, {"self_state": {}}):
            with self.subTest(brief=brief):
                self.assertEqual(_body_line_from_brief(brief), "")


class DayLineTest(unittest.TestCase):
    def test_one_item_per_category(self):
        text = _day_line(BRIEF)
        self.assertIn("上午去了趟超市", text)
        self.assertIn("整理个案笔记", text)
        self.assertIn("傍晚去趟邮局", text)
        self.assertNotIn("把衣服洗了", text, "只取第一条，别列时间表")

    def test_wants_is_the_fallback(self):
        text = _day_line({"day": {"wants": ["想喝点热的"]}})
        self.assertIn("想喝点热的", text)

    def test_missing_day_is_empty(self):
        for brief in ({}, {"day": "坏"}, {"day": {}}):
            with self.subTest(brief=brief):
                self.assertEqual(_day_line(brief), "")


class _FakeProvider:
    provider_config = {"id": "fake"}

    def get_model(self):
        return "fake-model"

    async def text_chat(self, **kw):
        return None


class _FakeCtx:
    async def get_using_provider_async(self, umo=None):
        return _FakeProvider()


class ProactivePromptMaterialTest(unittest.TestCase):
    def _prompt(self, target, core_context="") -> str:
        gen = MessageGenerator(_FakeCtx(), SocialConfig(proactive_provider_ids=[]))
        prepared = asyncio.run(gen._compose(
            "aiocqhttp:FriendMessage:u1",
            target,
            core_context,
            "想到 TA 了",
            {"msg_type_desc": "随便说点什么"},
            "你是小娜",
            None,
            decide=True,
            at=NOW,
        ))
        self.assertIsNotNone(prepared, "_compose 返回 None（provider 桩没接上？）")
        return prepared[1]

    def _target(self, **over) -> dict:
        base = {
            "umo": "aiocqhttp:FriendMessage:u1",
            "conversation": [],
            "last_message": "",
            "last_spoken_text": "",
            "last_seen": NOW - 3600.0,
            "topics": [],
            "_affection": 60.0,
            "_brief": BRIEF,
        }
        base.update(over)
        return base

    def test_prompt_carries_all_three_kinds_of_material(self):
        text = self._prompt(self._target())
        self.assertIn("问过一次就够了", text)
        self.assertIn("肩膀有点酸", text)
        self.assertIn("整理个案笔记", text)

    def test_prompt_says_they_are_background_not_a_checklist(self):
        text = self._prompt(self._target())
        self.assertIn("别在消息里念这些数值", text)
        self.assertIn("不是要念的清单", text)

    def test_no_material_means_no_empty_background_block(self):
        text = self._prompt(self._target(_brief={}))
        self.assertNotIn("【你的背景状态", text)

    def test_core_context_from_brief_reaches_the_prompt(self):
        """身份/穿着/作息行（_brief_context_lines 的产物）真的进 prompt。"""
        from social.engine import SocialEngine
        ctx = SocialEngine._brief_context_lines(BRIEF)
        self.assertIn("小娜", ctx)
        self.assertIn("白色毛衣", ctx)
        text = self._prompt(self._target(), core_context=ctx)
        self.assertIn("白色毛衣", text)

    def test_old_core_without_brief_keeps_the_old_prompt(self):
        text = self._prompt(self._target(_brief=None))
        self.assertNotIn("【你的背景状态", text)


if __name__ == "__main__":
    unittest.main()
