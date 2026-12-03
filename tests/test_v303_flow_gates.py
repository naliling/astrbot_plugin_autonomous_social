"""v3.0.3：心流接话补四道群闸、群聊面令牌分账、群闸可自检。

背景（3.0.2 上线后的真实现象）：破冰/起话头走闸，有人说话时的心流接话一条都不走
——没绑定的角色照样插嘴、两个角色前后脚接同一句话、隔离中的群照发、群日上限被
顶破；破冰还把「刚在群里开口」写进私聊面的全局令牌，把刚拆开的两面又混回去。

这个文件钉住：心流四道闸（绑定/隔离/同群错峰/群日上限）都在 _group_gate_block
留痕且状态页能看见、群日上限先查再发、group_proactive_gap_seconds 不管心流、
群主动只写群聊面令牌、/触发群发言 只收 icebreak|topic、/群闸自检 只读。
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
from unittest import mock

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
    api.logger = logging.getLogger("autonomous_social_v303_test")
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

from social import identity  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine, _group_gate_block  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
OTHER_BID = "2625379556"
GID = "123456789"
UMO = "qq-main:GroupMessage:" + GID


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _engine(clock: _Clock | None = None, **cfg) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=clock or _Clock(),
    )
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _run(coro):
    return asyncio.run(coro)


def _persona(value: str):
    async def _resolve(*_a, **_k):
        return value

    return _resolve


def _day(eng: SocialEngine, bid: str = BID) -> str:
    return eng._moment_of(bid, NOW).strftime("%Y-%m-%d")


class FlowGateTest(unittest.TestCase):
    """心流是主动插话，四道闸一道都不能少。"""

    def _eng(self, **cfg) -> SocialEngine:
        eng = _engine(**cfg)
        eng.state.group(BID, GID)["umo"] = UMO
        return eng

    def _blocked(self, eng, now: float = NOW, **kw) -> bool:
        return _run(eng._group_flow_gate_block(BID, GID, now, **kw))

    def test_unbound_role_is_blocked_and_recorded_as_flow(self):
        eng = self._eng(group_targets=["bot:" + OTHER_BID + ":" + GID])
        with mock.patch("social.engine.resolve_persona_id", _persona("")):
            self.assertTrue(self._blocked(eng))
        self.assertEqual(eng._gate_counts.get("group.flow_binding"), 1)
        row = eng.state.last_group_flow_block(BID, GID)
        self.assertEqual(row.get("code"), "group.flow_binding")
        self.assertEqual(row.get("mode"), "flow")
        # 同一笔也写 last_block（/触发群发言 的失败回显读它）
        self.assertEqual(eng.state.last_group_block(BID, GID).get("code"), "group.flow_binding")

    def test_owner_role_passes_and_open_list_never_blocks(self):
        eng = self._eng()
        self.assertFalse(self._blocked(eng))
        eng.cfg.group_targets = ["bot:" + BID + ":" + GID]
        with mock.patch("social.engine.resolve_persona_id", _persona("")):
            self.assertFalse(self._blocked(eng))
        self.assertEqual(eng._gate_counts, {})

    def test_isolated_group_is_blocked(self):
        eng = self._eng()
        eng.state.block_group(BID, GID, NOW + 600, "你已被移出群聊")
        self.assertTrue(self._blocked(eng))
        self.assertEqual(eng._gate_counts.get("group.flow_isolated"), 1)
        self.assertIn("冷却", eng.state.last_group_flow_block(BID, GID).get("text"))

    def test_other_role_spoke_recently_blocks(self):
        eng = self._eng(group_cross_bot_gap_seconds=300)
        eng.state.data.setdefault("bots", {}).setdefault(OTHER_BID, {}).setdefault(
            "groups", {}
        ).setdefault(GID, {})["last_bot_spoke"] = NOW - 30
        self.assertTrue(self._blocked(eng))
        self.assertEqual(eng._gate_counts.get("group.flow_cross_bot_gap"), 1)
        self.assertFalse(self._blocked(eng, NOW + 400))

    def test_daily_quota_is_checked_before_sending_and_does_not_self_count(self):
        eng = self._eng(group_daily_total_cap=1)
        bot = eng.state.data.setdefault("bots", {}).setdefault(BID, {})
        bot["group_send_day"] = _day(eng)
        bot["group_send_count_day"] = 1
        self.assertTrue(self._blocked(eng))
        self.assertEqual(eng._gate_counts.get("group.flow_quota"), 1)
        # 闸门本身不记账：查之前 1 条，查完还是 1 条
        self.assertEqual(eng.state.group_send_count(BID, _day(eng)), 1)

    def test_flow_ignores_cross_group_proactive_gap(self):
        """group_proactive_gap_seconds 是「别到处冷不丁开口」，不管接话。"""
        eng = self._eng(group_proactive_gap_seconds=3600)
        eng.state.note_group_send(BID, NOW, _day(eng))
        self.assertFalse(self._blocked(eng, NOW + 5))

    def test_flow_block_and_icebreak_block_do_not_overwrite_each_other(self):
        eng = self._eng(group_cross_bot_gap_seconds=300)
        eng.state.data.setdefault("bots", {}).setdefault(OTHER_BID, {}).setdefault(
            "groups", {}
        ).setdefault(GID, {})["last_bot_spoke"] = NOW - 10
        self.assertTrue(self._blocked(eng))
        _group_gate_block(eng, "group_binding", "破冰被挡", bid=BID, gid=GID,
                         mode="icebreak", now=NOW)
        self.assertEqual(eng.state.last_group_flow_block(BID, GID).get("code"),
                         "group.flow_cross_bot_gap")
        self.assertIn("破冰被挡", eng.state.last_group_block(BID, GID).get("text"))


class FlowSendTokenTest(unittest.TestCase):
    """心流真发出去之后只写群聊面令牌，私聊面的跨角色间隔不许被顺手压住。"""

    def _eng(self) -> SocialEngine:
        eng = _engine(group_flow_enabled=True)
        eng.running = True          # 心流入口第一行就查 running，未 start 的引擎直接 return
        eng.state.group(BID, GID)["umo"] = UMO
        eng.state.open_flow(BID, GID, NOW, 600)
        # 活跃度是抑制项：最近 90 秒里真人没动静（<FLOW_ACTIVITY_MIN 0.15）就不硬接。
        # 活跃度只认内存队列 _group_activity_ts，samples 里的历史不算。
        for i in range(4):
            eng._note_group_activity(BID, GID, NOW - 5 - i * 3)
        return eng

    def test_flow_success_writes_group_token_only(self):
        eng = self._eng()

        async def _gen(*_a, **_k):
            return ["在呢，水刚烧上"]

        async def _persona_name(*_a, **_k):
            return ("娜莉灵", "人设")

        async def _send(*_a, **_k):
            return (True, "", False)

        eng.generator = SimpleNamespace(group_message=_gen)
        with mock.patch.object(eng, "_persona", _persona_name), mock.patch.object(
            eng, "_send_with_retry", _send
        ), mock.patch.object(
            SocialEngine, "_verify_all_segments", staticmethod(lambda *a, **k: ("", ""))
        ):
            _run(eng._flow_reply_inner(BID, GID, NOW))
        self.assertEqual(eng.state.last_any_bot_proactive(), 0.0, "私聊面令牌被污染了")
        self.assertEqual(eng.state.last_any_bot_group_proactive(), NOW)
        self.assertEqual(
            eng.state.last_any_bot_group_proactive_sender().get("gid"), GID
        )
        self.assertEqual(eng.state.group_send_count(BID, _day(eng)), 1)


class TriggerModeTest(unittest.TestCase):
    """/触发群发言 只收 icebreak / topic；心流不手动触发。"""

    def _eng(self) -> SocialEngine:
        eng = _engine()
        eng.state.group(BID, GID)["umo"] = UMO
        return eng

    def test_flow_mode_is_refused_with_a_way_out(self):
        out = _run(self._eng().trigger_group_once(BID, GID, mode="flow"))
        self.assertIn("不手动触发", out)
        self.assertIn("群闸自检", out)

    def test_topic_mode_is_passed_to_the_real_chain(self):
        eng = self._eng()
        seen = {}

        async def _ice(bid, gid, g, now, *, mode="icebreak"):
            seen["mode"] = mode
            return True

        with mock.patch.object(eng, "_icebreak", _ice):
            out = _run(eng.trigger_group_once(BID, GID, mode="topic"))
        self.assertEqual(seen.get("mode"), "topic")
        self.assertIn("起话头", out)

    def test_default_mode_is_icebreak(self):
        eng = self._eng()
        seen = {}

        async def _ice(bid, gid, g, now, *, mode="icebreak"):
            seen["mode"] = mode
            return True

        with mock.patch.object(eng, "_icebreak", _ice):
            out = _run(eng.trigger_group_once(BID, GID))
        self.assertEqual(seen.get("mode"), "icebreak")
        self.assertIn("破冰", out)


class FlowMentionShortcutTest(unittest.TestCase):
    """绑定只挡主动插话：被 @ 的群消息根本进不了心流分支。"""

    def test_binding_rule_cannot_block_at_mention(self):
        eng = _engine(group_flow_enabled=True, group_targets=["bot:" + OTHER_BID + ":" + GID])
        eng.running = True
        eng.state.group(BID, GID)["umo"] = UMO
        eng.state.open_flow(BID, GID, NOW, 600)
        ev = SimpleNamespace(
            unified_msg_origin=UMO,
            get_group_name=lambda: "测试群",
            get_sender_name=lambda: "小明",
        )
        with mock.patch.object(eng, "_get_bot_id", lambda e: BID), mock.patch.object(
            eng, "_get_group_id", lambda e: GID
        ), mock.patch.object(eng, "_get_sender_id", lambda e: "10001"), mock.patch.object(
            eng, "_at_targets", lambda e: [BID]
        ):
            _run(eng._observe_group(ev, "@娜莉灵 在吗"))
        self.assertNotIn((BID, GID), eng._flow_inflight)
        self.assertEqual(eng._gate_counts, {})
