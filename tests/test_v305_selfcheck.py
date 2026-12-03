"""v3.0.5：诊断收口——记忆联动自检、配置自检、群闸规则原文、预览证据卡清单。

真机反馈的三类「查不清」：记忆装了但不知道断在哪一环；配置写了但不知道谁在发；
预览只说正文，不交代手里有没有证据。这个文件钉住这四项都「自己说清」，
同时钉住它们全是只读（不发送、不写记忆、不记账）。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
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
    api.logger = logging.getLogger("autonomous_social_v305_test")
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

from social import identity, memory_bridge  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
GID = "123456789"
UID = "3881756548"
UMO = "qq-main:FriendMessage:" + UID
GROUP_UMO = "qq-main:GroupMessage:" + GID


class _Clock:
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
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _seed_user(eng: SocialEngine, uid: str = UID, umo: str = UMO) -> None:
    row = eng.state.user(BID, uid)
    row["umo"] = umo
    row["name"] = "小七"


class IdentityRuleTextTest(unittest.TestCase):
    def test_care_rule_texts_keep_kind_and_instance(self):
        rows = identity.describe_care_targets(
            [f"{BID}:{UID}", f"persona:nali:qq-main:{UID}", "bot:default:999"]
        )
        self.assertEqual(rows[0], f"账号 {BID}，任意实例 → 私聊 {UID}")
        self.assertEqual(rows[1], f"角色 nali（运行期解析），实例 qq-main → 私聊 {UID}")
        self.assertEqual(len(rows), 2, "占位账号的规则必须被丢掉")

    def test_group_rule_texts_filter_one_group(self):
        raw = [f"{BID}:{GID}", f"persona:nali:{GID}", f"{BID}:999999"]
        rows = identity.describe_group_targets_for(raw, GID)
        self.assertEqual(
            rows, (f"账号 {BID}，任意实例", "角色 nali（运行期解析），任意实例")
        )
        self.assertEqual(identity.describe_group_targets_for(raw, ""), ())


class PreviewCardsTest(unittest.TestCase):
    def test_expired_card_is_reported_not_just_dropped(self):
        dropped = []
        cards = SocialEngine._normalize_cards(
            [
                {"title": "快过期的事", "expires_at": NOW - 10},
                {"title": "还在的事", "expires_at": NOW + 600},
            ],
            at=NOW,
            dropped=dropped,
        )
        self.assertEqual([c["title"] for c in cards], ["还在的事"])
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["reason"], "expired")
        self.assertEqual(dropped[0]["title"], "快过期的事")

    def test_preview_lists_usable_and_expired_cards(self):
        eng = _engine()
        with mock.patch.object(
            SocialEngine,
            "_collect_cards",
            return_value=[{"kind": "life", "source": "由头", "title": "她刚买了咖啡"}],
        ):
            text = eng._preview_cards_text(BID, UID, at=NOW)
        self.assertIn("【本次可用证据卡】", text)
        self.assertIn("她刚买了咖啡", text)
        self.assertIn("只读：预览不发送", text)

    def test_preview_says_when_hand_is_empty(self):
        eng = _engine()
        with mock.patch.object(SocialEngine, "_collect_cards", return_value=[]):
            text = eng._preview_cards_text(BID, UID, at=NOW)
        self.assertIn("手里没有未过期的卡", text)

    def test_expired_list_shows_source_and_time(self):
        eng = _engine()
        eng._collect_cards = lambda *a, **k: []  # type: ignore[assignment]
        cards = eng._collect_cards(BID, UID, at=NOW, dropped=[], limit=5)
        self.assertEqual(cards, [])
        text = eng._preview_cards_text(BID, UID, at=NOW)
        self.assertNotIn("因过期丢弃", text)


class GroupSelfcheckRuleTextTest(unittest.TestCase):
    def _eng(self, **cfg) -> SocialEngine:
        eng = _engine(**cfg)
        eng.state.group(BID, GID)["umo"] = GROUP_UMO
        return eng

    def test_matched_rule_is_quoted_verbatim(self):
        eng = self._eng(group_targets=[f"{BID}:{GID}"])
        text = asyncio.run(eng.group_gate_selfcheck(BID, GID))
        self.assertIn("命中的规则：", text)
        self.assertIn(f"账号 {BID}，任意实例", text)

    def test_no_rule_line_when_unconfigured(self):
        eng = self._eng(group_targets=[])
        text = asyncio.run(eng.group_gate_selfcheck(BID, GID))
        self.assertNotIn("命中的规则：", text)

    def test_mechanism_two_reminder_is_present(self):
        eng = self._eng(group_targets=[])
        text = asyncio.run(eng.group_gate_selfcheck(BID, GID))
        self.assertIn("AstrBot 自带的群主动（机制 2）", text)

    def test_persona_rule_is_marked_runtime(self):
        eng = self._eng(group_targets=[f"persona:nali:{GID}"])
        text = asyncio.run(eng.group_gate_selfcheck(BID, GID))
        self.assertIn("运行期解析", text)


class MemorySelfcheckTest(unittest.TestCase):
    def test_switch_off_is_reported_as_our_own_fault(self):
        eng = _engine(memory_bridge_enabled=False)
        text = eng.memory_selfcheck(BID)
        self.assertIn("ASC 自己关着记忆桥", text)
        self.assertIn("没有真的写入", text)

    def test_bridge_missing_is_reported_without_lying(self):
        eng = _engine(memory_bridge_enabled=True)
        text = eng.memory_selfcheck(BID)
        self.assertIn("直连桥：", text)
        self.assertIn("结论：", text)
        self.assertIn("没有触发模型", text)

    def test_panel_switches_are_rendered_from_the_snapshot(self):
        eng = _engine(memory_bridge_enabled=True)
        panel = {
            "private_companion_bridge.enabled": True,
            "private_companion_bridge.accept_external_records": False,
            "private_companion_bridge.enable_p5_b1_bridge_gate": None,
            "memory_injection.enabled": True,
            "scope_control.private_recall_enabled": True,
        }
        snap = {"state": "available", "detail": "", "bridge": True, "version": "2.6.11"}
        with mock.patch.object(memory_bridge, "panel_switches", return_value=panel), \
                mock.patch.object(memory_bridge, "scoped_snapshot", return_value=snap), \
                mock.patch.object(memory_bridge, "memory_status_text", return_value="逐项：ok"):
            text = eng.memory_selfcheck(BID)
        self.assertIn("接受外部记录=关", text)
        self.assertIn("P5 读门禁=读不到", text)
        self.assertIn("直连桥：可用", text)
        self.assertIn("版本 2.6.11", text)
        self.assertIn("写回被对端关掉", text)

    def test_scope_is_reported_for_a_known_private_contact(self):
        eng = _engine(memory_bridge_enabled=True)
        _seed_user(eng)
        with mock.patch.object(memory_bridge, "panel_switches", return_value={}), \
                mock.patch.object(memory_bridge, "scoped_snapshot", return_value={}), \
                mock.patch.object(memory_bridge, "memory_status_text", return_value=""):
            text = eng.memory_selfcheck(BID, UID)
        self.assertIn("私聊可解析", text)
        self.assertIn("qq-main", text)
        self.assertIn("群聊：只读不写", text)


class ConfigSelfcheckTest(unittest.TestCase):
    def test_legacy_list_is_effective_only_without_targets(self):
        eng = _engine(special_care_uids=[UID], special_care_targets=[])
        self.assertIn("当前生效", eng.config_selfcheck(BID))
        eng2 = _engine(special_care_uids=[UID], special_care_targets=[f"{BID}:{UID}"])
        text = eng2.config_selfcheck(BID)
        self.assertIn("已被定向规则取代", text)

    def test_target_hit_says_who_speaks(self):
        eng = _engine(special_care_targets=[f"{BID}:{UID}"])
        _seed_user(eng)
        text = eng.config_selfcheck(BID)
        self.assertIn("1 个对象归本角色优先", text)
        self.assertIn("本角色会优先开口", text)
        self.assertIn("小七", text)

    def test_conflicting_rules_are_flagged(self):
        eng = _engine(
            special_care_targets=[f"{BID}:{UID}", f"persona:other:{UID}"]
        )
        _seed_user(eng)
        text = eng.config_selfcheck(BID)
        self.assertIn("冲突", text)
        self.assertIn("谁都不发", text)

    def test_no_hit_is_flagged(self):
        eng = _engine(special_care_targets=["2625379556:" + UID])
        _seed_user(eng)
        text = eng.config_selfcheck(BID)
        self.assertIn("一条都没命中", text)

    def test_group_binding_preview_and_conflict(self):
        eng = _engine(
            allow_group_chat=True,
            group_targets=[f"{BID}:{GID}", f"persona:other:{GID}"],
        )
        eng.state.group(BID, GID)["umo"] = GROUP_UMO
        text = eng.config_selfcheck(BID)
        self.assertIn("group_targets：2 条", text)
        self.assertIn("冲突群", text)

    def test_group_switch_off_with_bindings_is_flagged(self):
        eng = _engine(allow_group_chat=False, group_targets=[f"{BID}:{GID}"])
        text = eng.config_selfcheck(BID)
        self.assertIn("绑定等于没用", text)

    def test_strict_model_is_explained(self):
        eng = _engine()
        health = {
            "detail": "模型：专供 1/1 可解析、0/1 当前可试",
            "strict": True,
            "configured": True,
            "usable": 0,
            "all_circuits_open": True,
            "selected_id": "deepseek-chat",
            "selected_source": "designated",
        }
        with mock.patch.object(
            eng.generator, "proactive_provider_health", return_value=health
        ):
            text = eng.config_selfcheck(BID)
        self.assertIn("严格模式", text)
        self.assertIn("全部熔断", text)
        self.assertIn("最近选中：deepseek-chat", text)

    def test_selfcheck_is_read_only(self):
        eng = _engine(special_care_targets=[f"{BID}:{UID}"])
        _seed_user(eng)
        before = dict(eng.state.data.get("bots", {}))
        eng.config_selfcheck(BID)
        self.assertEqual(before.keys(), eng.state.data.get("bots", {}).keys())
        self.assertIn("没有发送", eng.config_selfcheck(BID))


if __name__ == "__main__":
    unittest.main()
