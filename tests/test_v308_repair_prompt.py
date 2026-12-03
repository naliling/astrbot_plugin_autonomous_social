"""v3.0.8：被拦回来的「改一版」提示词。

引擎的验收链只回一个拒绝码（too_long / evidence_missing / segment_rejected /
verify_rejected / no_natural_opening / unsupported_activity / duplicate_inflight），
重生成时要把「哪里不合格、只改这一处」带回提示词。这个文件钉住三件事：

1. `_repair_block` 是纯函数：None / 空 dict 给空串，七个码各有固定文案，未知码兜底；
2. 块尾固定提醒「不要因为被拦就改说另一件事」，并只要求输出正文；
3. `_compose` 在 repair=None 时提示词逐字不变，repair 非 None 时把块追加在最后。
"""

from __future__ import annotations

import asyncio
import logging
import sys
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
    api.logger = logging.getLogger("autonomous_social_v308_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    star = types.ModuleType("astrbot.api.star")

    class _Context:
        pass

    class _Star:
        def __init__(self, *a, **k):
            pass

    star.Context = _Context
    star.Star = _Star

    class _EventMessageType:
        ALL = "ALL"

    filter_mod = types.ModuleType("astrbot.api.event.filter")

    def _pass_decorator(*_a, **_k):
        def _wrap(func):
            return func

        return _wrap

    filter_mod.EventMessageType = _EventMessageType
    filter_mod.command = _pass_decorator
    filter_mod.event_message_type = _pass_decorator
    event.filter = filter_mod
    event.AstrMessageEvent = type("AstrMessageEvent", (), {})
    api.star = star
    api.event = event
    api.AstrBotConfig = dict
    astrbot.api = api
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.event.filter": filter_mod,
            "astrbot.api.star": star,
        }
    )


_install_stub()
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from social import generator  # noqa: E402
from social.config import SocialConfig  # noqa: E402

NOW = 1_700_000_000.0
HEAD = "【上一版没通过，改一版】"
TAIL = "只输出改好的正文本身"
KEEP_TOPIC = "不要因为被拦就改说另一件事"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Provider:
    id = "p1"

    async def text_chat(self, **kw):
        return None


class _Ctx:
    async def get_using_provider_async(self, umo=None):
        return _Provider()


def _gen():
    return generator.MessageGenerator(_Ctx(), SocialConfig())


def _prompt(repair="__absent__"):
    gen = _gen()
    kwargs = {} if repair == "__absent__" else {"repair": repair}
    out = _run(gen._compose(
        "umo",
        {"conversation": []},
        "ctx",
        "由头",
        {"mode": "probe"},
        "人设",
        None,
        decide=True,
        at=NOW,
        **kwargs,
    ))
    assert out is not None, "provider 可用时 _compose 不该返回 None"
    return out[1]


class RepairBlockTest(unittest.TestCase):
    """`_repair_block` 本身：纯函数、逐码固定文案。"""

    def test_none_and_empty_dict_give_empty_string(self):
        self.assertEqual(generator._repair_block(None), "")
        self.assertEqual(generator._repair_block({}), "")

    def test_too_long_carries_actual_and_limit_numbers(self):
        block = generator._repair_block(
            {"code": "too_long", "actual": 88, "limit": 60}
        )
        self.assertIn("上一版太长", block)
        self.assertIn("实际 88 字", block)
        self.assertIn("上限 60 字", block)
        self.assertIn("压到 60 字以内", block)
        self.assertIn("内容、语气、要不要说这件事都不要改", block)

    def test_too_long_without_numbers_still_renders(self):
        block = generator._repair_block({"code": "too_long"})
        self.assertIn("实际 ? 字", block)
        self.assertIn("上限 ? 字", block)

    def test_evidence_missing_says_only_fix_that_spot(self):
        block = generator._repair_block(
            {"code": "evidence_missing", "detail": "你昨天去了海边"}
        )
        self.assertIn("你昨天去了海边", block)
        self.assertIn("删掉没有出处的细节", block)
        self.assertIn("不要换话题", block)

    def test_segment_rejected_uses_acceptance_wording(self):
        block = generator._repair_block(
            {"code": "segment_rejected", "detail": "分段标记太多"}
        )
        self.assertIn("上一版没过验收", block)
        self.assertIn("分段标记太多", block)
        self.assertIn("只改不合格的地方", block)

    def test_verify_rejected_uses_acceptance_wording(self):
        block = generator._repair_block(
            {"code": "verify_rejected", "detail": "正文里有系统提示"}
        )
        self.assertIn("上一版没过验收", block)
        self.assertIn("正文里有系统提示", block)
        self.assertIn("只改不合格的地方", block)

    def test_no_natural_opening_keeps_the_topic(self):
        block = generator._repair_block(
            {"code": "no_natural_opening", "detail": "以「在吗」开头"}
        )
        self.assertIn("开口太生硬或像模板", block)
        self.assertIn("以「在吗」开头", block)
        self.assertIn("不要换要说的事", block)

    def test_unsupported_activity_tells_her_to_delete_it(self):
        block = generator._repair_block(
            {"code": "unsupported_activity", "detail": "刚跑完十公里"}
        )
        self.assertIn("没有出处的事", block)
        self.assertIn("刚跑完十公里", block)
        self.assertIn("删掉或改成没做", block)

    def test_duplicate_inflight_asks_for_another_wording(self):
        block = generator._repair_block(
            {"code": "duplicate_inflight", "detail": "和上一条一字不差"}
        )
        self.assertIn("刚发出去的那条太像", block)
        self.assertIn("换一种说法", block)
        self.assertIn("不要重复同一句", block)

    def test_unknown_code_falls_back_to_generic_wording(self):
        block = generator._repair_block(
            {"code": "brand_new_gate", "detail": "新闸门"}
        )
        self.assertIn("上一版被拦下", block)
        self.assertIn("新闸门", block)
        self.assertIn("只改被拦的那一处，其余保持原样", block)

    def test_missing_detail_gets_placeholder_not_empty_parens(self):
        block = generator._repair_block({"code": "verify_rejected"})
        self.assertIn("未给出具体原因", block)

    def test_attempt_number_appears_on_its_own_line(self):
        block = generator._repair_block(
            {"code": "too_long", "actual": 90, "limit": 60, "attempt": 2}
        )
        lines = block.splitlines()
        self.assertEqual(lines[0], HEAD)
        self.assertEqual(lines[1], "（第 2 次重写）")
        self.assertIn("第 2 次重写", block)

    def test_attempt_is_omitted_when_absent(self):
        block = generator._repair_block({"code": "too_long", "actual": 90, "limit": 60})
        self.assertNotIn("次重写", block)
        self.assertEqual(block.splitlines()[1], "上一版太长（实际 90 字，上限 60 字）。只缩短长度：压到 60 字以内，内容、语气、要不要说这件事都不要改。")

    def test_every_known_code_keeps_tail_and_topic_guard(self):
        codes = (
            "too_long",
            "evidence_missing",
            "segment_rejected",
            "verify_rejected",
            "no_natural_opening",
            "unsupported_activity",
            "duplicate_inflight",
            "unknown_code",
        )
        for code in codes:
            with self.subTest(code=code):
                block = generator._repair_block(
                    {"code": code, "detail": "d", "actual": 1, "limit": 2}
                )
                self.assertTrue(block.startswith(HEAD))
                self.assertIn(KEEP_TOPIC, block)
                self.assertIn(TAIL, block)
                self.assertTrue(block.endswith(generator._REPAIR_TAIL))


class ComposeRepairTest(unittest.TestCase):
    """`_compose` 的接线：默认逐字不变，带 repair 时块在最后。"""

    def test_prompt_without_repair_is_byte_identical(self):
        self.assertEqual(_prompt(), _prompt(repair=None))
        self.assertNotIn(HEAD, _prompt())

    def test_repair_block_is_appended_last(self):
        repair = {"code": "too_long", "actual": 90, "limit": 60, "attempt": 1}
        prompt = _prompt(repair=repair)
        block = generator._repair_block(repair)
        self.assertTrue(prompt.endswith(block))
        self.assertIn(HEAD, prompt)
        self.assertIn("实际 90 字", prompt)
        base = _prompt()
        self.assertEqual(prompt, base + "\n\n" + block)

    def test_decide_passes_repair_through_to_compose(self):
        gen = _gen()
        seen = {}
        repair = {"code": "verify_rejected", "detail": "x"}

        async def _fake_compose(*a, **k):
            seen.update(k)
            return None

        gen._compose = _fake_compose
        out = _run(gen.decide("umo", {}, "ctx", "r", None, "", None, repair=repair))
        self.assertIsNone(out)
        self.assertIs(seen.get("repair"), repair)

    def test_decide_with_plan_puts_repair_after_plan_block(self):
        gen = _gen()
        cfg = gen.cfg
        cfg.planning_enabled = True
        cfg.time_projection_enabled = False
        repair = {"code": "duplicate_inflight", "detail": "和上一条一样"}
        seen = {}

        async def _fake_plan(*a, **k):
            return generator.Plan(decision="send", angle="说她刚做完的事")

        async def _fake_compose(*a, **k):
            return (_Provider(), "BASE", 60, True)

        async def _fake_call(provider, prompt, **k):
            seen["prompt"] = prompt
            return "SEND\n你好"

        gen.plan = _fake_plan
        gen._compose = _fake_compose
        gen._call_llm = _fake_call
        _run(gen.decide_with_plan("umo", {}, "ctx", "r", None, "", None, repair=repair))
        prompt = seen["prompt"]
        self.assertIn("【规划参考（可忽略）】", prompt)
        self.assertTrue(prompt.endswith(generator._repair_block(repair)))

    def test_both_entries_accept_repair_keyword(self):
        import inspect

        for fn in (generator.MessageGenerator.decide, generator.MessageGenerator.decide_with_plan):
            params = inspect.signature(fn).parameters
            self.assertIn("repair", params)
            self.assertIsNone(params["repair"].default)
        params = inspect.signature(generator.MessageGenerator._compose).parameters
        self.assertIn("repair", params)
        self.assertIsNone(params["repair"].default)


if __name__ == "__main__":
    unittest.main()
