"""v3.0.6：心流接话要点名接谁，状态页要说清上次接的是谁。

以前心流的提示词写「群里最近一句·仅作背景，不要求回应」，模型要么不回，要么
顺着整个群泛泛说一句，谁都不像在接；群状态页也只有「上次没接」的原因，没有
「上次接的是谁的话」。3.0.6 把最新一位群友的那句话做成「你要接的那一句」，并
禁止替别人回答/把话头递给第三人；接话对象记进状态，状态页念得出来。

这个文件钉住：flow 与破冰/起话头的提示词分叉、背景卡不进编号清单、接话对象
落盘与读回、状态页那行文字。
"""

from __future__ import annotations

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
    api.logger = logging.getLogger("autonomous_social_v306_flow_test")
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

from social import generator as gen  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
GID = "123456789"


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _mk_engine() -> SocialEngine:
    tmp = tempfile.mkdtemp()
    return SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=_Clock(),
    )


def _ctx(**over) -> dict:
    ctx = {
        "now": NOW,
        "clock_offset": 0,
        "emoji": "unknown",
        "members": ["阿岚", "小周"],
        "recent": [
            {"name": "小周", "text": "外面下雨了"},
            {"name": "阿岚", "text": "今天降温了，记得加衣服"},
        ],
        "last_flow_text": "",
        "latest": {"name": "阿岚", "text": "今天降温了，记得加衣服"},
        "context_note": "",
        "addressed": "",
        "reason": "",
        "reply_to": {"name": "阿岚", "text": "今天降温了，记得加衣服"},
    }
    ctx.update(over)
    return ctx


def _fake_generator() -> SimpleNamespace:
    return SimpleNamespace(cfg=SocialConfig())


class FlowPromptTest(unittest.TestCase):
    def _prompt(self, mode: str, ctx: dict) -> str:
        built = gen.MessageGenerator._compose_group(
            _fake_generator(), mode, ctx, "你是一个普通人。", 300
        )
        self.assertIsNotNone(built)
        return built[0]

    def test_flow_names_the_line_it_answers(self) -> None:
        prompt = self._prompt("flow", _ctx())
        self.assertIn("【你要接的那一句】", prompt)
        self.assertIn("阿岚", prompt)
        self.assertIn("今天降温了", prompt)
        self.assertIn("你这次接的是 阿岚 刚说的那一句", prompt)
        # 不许替别人答、不许把话头递出去。
        self.assertIn("不要替别的群友回答", prompt)
        self.assertIn("不要把话头递给第三个人", prompt)
        self.assertNotIn("最近一句只是上下文，不要求回应", prompt)

    def test_icebreak_does_not_claim_to_answer_anyone(self) -> None:
        # 破冰在 flow 段之前就 return 了：它用整段群背景，但没有「要接的那一句」，
        # 也不该出现「你这次接的是 X」。绑错模式会让她在静场里假装在接话。
        prompt = self._prompt("icebreak", _ctx())
        self.assertNotIn("【你要接的那一句】", prompt)
        self.assertNotIn("你这次接的是", prompt)
        self.assertIn("群里最近在聊", prompt)

    def test_topic_mode_also_keeps_background_wording(self) -> None:
        prompt = self._prompt("topic", _ctx())
        self.assertNotIn("【你要接的那一句】", prompt)

    def test_flow_without_a_latest_line_falls_back_to_plain_rules(self) -> None:
        prompt = self._prompt("flow", _ctx(latest={}, reply_to={}))
        self.assertNotIn("【你要接的那一句】", prompt)
        self.assertNotIn("【群里最近一句", prompt)


class BackgroundCardsInPromptTest(unittest.TestCase):
    def test_background_cards_do_not_enter_the_numbered_list(self) -> None:
        cards = [
            {
                "id": "a",
                "kind": "conversation",
                "source": "recent_dialogue",
                "direction": "in",
                "detail": "我今天把面包烤糊了",
                "expires_at": NOW + 3600.0,
            },
            {
                "id": "b",
                "title": "上回说的那家店",
                "detail": "你说过想去看看",
                "source": "生活素材",
                "background": True,
                "expired_at": NOW - 3600.0,
            },
        ]
        numbered = gen._evidence_card_lines(cards)
        self.assertEqual(len(numbered), 1)
        self.assertTrue(numbered[0].startswith("1. "))
        self.assertIn("面包烤糊了", numbered[0])
        self.assertNotIn("上回说的那家店", " ".join(numbered))

    def test_background_lines_are_unnumbered_and_marked_as_past(self) -> None:
        cards = [
            {
                "title": "上回说的那家店",
                "detail": "你说过想去看看",
                "source": "生活素材",
                "background": True,
            },
            {"title": "正常卡", "detail": "今天的事", "source": "生活素材"},
        ]
        lines = gen._background_card_lines(cards)
        self.assertEqual(len(lines), 1)
        self.assertIn("上回说的那家店", lines[0])
        # v3.0.7：措辞从「已经过去了」改成「旧事，只当印象」——原来的写法像在
        # 说「过去的事」，小模型仍会顺着复述；现在明确它只是印象。
        self.assertIn("旧事，只当印象", lines[0])
        self.assertFalse(lines[0].startswith("1."))

    def test_background_lines_are_capped_at_three(self) -> None:
        cards = [
            {"title": "旧事%d" % i, "detail": "细节", "background": True}
            for i in range(5)
        ]
        self.assertEqual(len(gen._background_card_lines(cards)), 3)


class FlowReplyTargetStateTest(unittest.TestCase):
    def test_note_flow_reply_records_who_it_answered(self) -> None:
        eng = _mk_engine()
        before = eng.state.last_flow_reply_to(BID, GID)
        self.assertEqual(before.get("name", ""), "")
        self.assertEqual(before.get("at", 0.0), 0.0)
        eng.state.note_flow_reply(BID, GID, NOW, "记得了，你也别冻着", reply_to="阿岚")
        row = eng.state.last_flow_reply_to(BID, GID)
        self.assertEqual(row["name"], "阿岚")
        self.assertEqual(row["at"], NOW)

    def test_note_flow_reply_without_target_keeps_it_empty(self) -> None:
        eng = _mk_engine()
        eng.state.note_flow_reply(BID, GID, NOW, "嗯")
        self.assertEqual(eng.state.last_flow_reply_to(BID, GID)["name"], "")

    def test_group_status_text_says_who_was_answered(self) -> None:
        eng = _mk_engine()
        eng.state.note_flow_reply(BID, GID, NOW, "记得了，你也别冻着", reply_to="阿岚")
        text = eng.group_status_text()
        self.assertIn("心流上次接的是 阿岚 的话", text)

    def test_group_status_text_stays_quiet_before_the_first_flow_reply(self) -> None:
        eng = _mk_engine()
        eng.state.group(BID, GID)
        text = eng.group_status_text()
        self.assertNotIn("心流上次接的是", text)


if __name__ == "__main__":
    unittest.main()
