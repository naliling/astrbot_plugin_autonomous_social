"""v3.0.1: 记忆联动状态的中文修复路径与 README 中文开关路径。

只验证本插件自己的文案与接线；不接触真实 Companion 存储、宿主或网络。
"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

_ROOT = Path(__file__).resolve().parent.parent
if not (_ROOT / "_conf_schema.json").is_file():
    _ROOT = _ROOT / "astrbot_plugin_autonomous_social"
if "astrbot.api" not in sys.modules:
    _astrbot = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    _api = types.ModuleType("astrbot.api")
    _api.logger = logging.getLogger(__name__)
    _event = types.ModuleType("astrbot.api.event")
    _event.MessageChain = object
    _api.event = _event
    _astrbot.api = _api
    sys.modules.update({"astrbot.api": _api, "astrbot.api.event": _event})
sys.path.insert(0, str(_ROOT))

from social import memory_bridge as mb  # noqa: E402

PANEL = "记忆插件协同"
BRIDGE_SWITCH = "启用桥接 API"


class Bridge:
    """最小对端替身：只有本文件用到的公开方法。"""

    def __init__(self, *, writable: bool = True):
        self.writable = writable

    def bridge_lifecycle_status(self):
        return {"active": True}

    async def search(self, query="", *, session_context=None, top_k=None):
        return []

    async def record_external_memory(
        self, *, bot_id, platform, session_id, user_id, scope, content, memory_type,
        source_plugin, idempotency_key, metadata, producer_capability,
    ):
        return {"ok": True, "state": "accepted", "memory_id": "m-1", "deduplicated": False}

    def register_private_companion(self, producer):
        return object() if self.writable else None


def host(bridge=None, *, enabled=True, accept=True, activated=True):
    star = SimpleNamespace(
        name=mb.MEMORY_PLUGIN_ID,
        activated=activated,
        star_cls=SimpleNamespace(memory_companion=bridge),
        config={"private_companion_bridge": {
            "enabled": enabled, "accept_external_records": accept,
        }},
        module=SimpleNamespace(get_memory_companion_bridge=lambda: bridge),
    )
    return SimpleNamespace(get_all_stars=lambda: [star])


class MemoryFixHintTest(unittest.TestCase):
    def setUp(self):
        mb.reset()

    def tearDown(self):
        mb.reset()

    def test_disabled_bridge_points_at_the_chinese_panel_switch(self):
        text = mb.memory_status_text(host(Bridge(), enabled=False))
        self.assertIn(PANEL, text)
        self.assertIn(BRIDGE_SWITCH, text)
        self.assertIn("怎么接上", text)
        # 英文键仍保留在括号里，排障时能对上配置
        self.assertIn("private_companion_bridge.enabled", text)

    def test_missing_plugin_says_install_and_enable(self):
        text = mb.memory_status_text(SimpleNamespace(get_all_stars=lambda: []))
        self.assertIn("安装并启用", text)

    def test_inactive_plugin_is_not_reported_as_missing(self):
        text = mb.memory_status_text(host(Bridge(), activated=False))
        self.assertIn("未激活", text)
        self.assertNotIn("安装并启用", text)

    def test_no_registry_is_a_host_issue_not_a_plugin_issue(self):
        text = mb.memory_status_text(None)
        self.assertIn("注册表接口", text)
        self.assertNotIn("未发现插件", text)
        self.assertNotIn("安装并启用", text)

    def test_connected_bridge_has_no_fix_hint(self):
        text = mb.memory_status_text(host(Bridge()))
        self.assertIn("Companion 桥：可用", text)
        self.assertNotIn("怎么接上", text)

    def test_write_switch_points_at_accept_external_records(self):
        text = mb.memory_status_text(host(Bridge(), accept=False))
        self.assertIn("接受外部记录", text)
        self.assertIn("private_companion_bridge.accept_external_records", text)

    def test_no_scoped_writer_never_promises_a_legacy_write(self):
        bridge = SimpleNamespace(  # 没有作用域写方法
            bridge_lifecycle_status=Bridge().bridge_lifecycle_status,
            search=Bridge().search,
            register_private_companion=Bridge().register_private_companion,
        )
        text = mb.memory_status_text(host(bridge))
        self.assertIn("scoped_write_unavailable", text)
        self.assertIn("不会退化成裸 UID 写入", text)

    def test_asc_side_switch_off_reports_only_the_switch(self):
        text = mb.memory_status_text(host(Bridge()), enabled=False)
        self.assertIn("memory_bridge_enabled：关", text)
        self.assertNotIn("怎么接上", text)


class ReadmePanelPathTest(unittest.TestCase):
    """用户操作说明必须以中文面板项为准，英文键只作排障备注。"""

    @classmethod
    def setUpClass(cls):
        cls.readme = (_ROOT / "README.md").read_text(encoding="utf-8")

    def test_memory_section_gives_the_chinese_panel_path(self):
        self.assertIn("我会牢牢记住你 → 配置 → 记忆插件协同 → 启用桥接 API", self.readme)

    def test_memory_section_mentions_the_write_switch(self):
        self.assertIn("接受外部记录", self.readme)
        self.assertIn("private_companion_bridge.accept_external_records", self.readme)

    def test_misconception_list_is_present(self):
        self.assertIn("四种常见误解", self.readme)
        for line in ("ASC 开了记忆联动 ≠ 对端桥已开", "装了插件 ≠ 已连接", "读得通 ≠ 写得进"):
            self.assertIn(line, self.readme)

    def test_upgrade_checklist_names_the_old_switches(self):
        for key in ("special_care_targets", "special_care_uids", "strict_proactive_provider"):
            self.assertIn(key, self.readme)
