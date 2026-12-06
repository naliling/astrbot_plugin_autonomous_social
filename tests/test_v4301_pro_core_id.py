"""ASC 兼容 Humanoid Core Pro（astrbot_plugin_humanoid_pro）。

市场版与 Pro 版是同一份源码的两半：插件 ID 与数据目录都不同。ASC 必须两版都认——
门面发现认 ID / 显示名，文件兼容读认两个 plugin_data 目录。漏一个就会把 Pro 用户
判成「没装 Core」，联动整段消失。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import types
import unittest


def _install_stub() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v4301_pro_core_id")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()

from social import core_facade  # noqa: E402
from social.core_bridge import CoreBridge  # noqa: E402


class _FakeFacade:
    def api_version(self):
        return 3

    def capabilities(self):
        return ["brief", "clock"]

    def clock(self, role_id):
        return {}

    def brief(self, role_id, user_id="", **kw):
        return {}

    def state_fingerprint(self, role_id):
        return "fp"


class _ProCtx:
    """只把 Pro 的插件 ID 注册进宿主，确保走的是 ID 分支而不是 all_stars 兜底。"""

    def __init__(self, meta):
        self.meta = meta

    def get_registered_star(self, pid):
        return self.meta if pid == "astrbot_plugin_humanoid_pro" else None

    def get_all_stars(self):
        return [self.meta]


class ProDetectionTest(unittest.TestCase):
    def setUp(self):
        core_facade.reset()
        mod = types.ModuleType("fake_pro_core")
        mod.get_core_facade = lambda: _FakeFacade()
        sys.modules["fake_pro_core"] = mod
        cls = type("FakeProStar", (), {})
        cls.__module__ = "fake_pro_core"
        self.meta = types.SimpleNamespace(
            name="astrbot_plugin_humanoid_pro", activated=True, star_cls=cls
        )

    def tearDown(self):
        core_facade.reset()
        sys.modules.pop("fake_pro_core", None)

    def test_pro_id_is_known(self):
        self.assertIn("astrbot_plugin_humanoid_pro", core_facade.CORE_PLUGIN_NAMES)
        self.assertIn("humanoid_pro", core_facade.CORE_PLUGIN_NAMES)

    def test_pro_is_found_through_registered_pid(self):
        facade = core_facade.find_core_facade(_ProCtx(self.meta), force=True)
        self.assertIsNotNone(facade)
        self.assertEqual(core_facade.status()["api_version"], 3)

    def test_pro_data_dir_is_read(self):
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "plugin_data", "humanoid_pro", "state.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "roles": {
                        "b1": {
                            "self": {"energy": 66.0},
                            "users": {"u1": {"nickname": "阿莉娜"}},
                        }
                    }
                },
                f,
                ensure_ascii=False,
            )
        bridge = CoreBridge("auto", data_dir=tmp)
        snap = bridge.load_snapshot("b1", "u1")
        self.assertIsNotNone(snap)
        self.assertEqual(snap["nickname"], "阿莉娜")


if __name__ == "__main__":
    unittest.main()
