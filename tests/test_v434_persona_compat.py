"""4.34：人格解析对 AstrBot 4.28+ 改为两参 keyword-only 的兼容。

AstrBot 4.30 起 PersonaManager.resolve_selected_persona 只剩 (umo, platform_name)，
会话人格由它自己从 conversation_manager 读。插件原来固定传四个 kwarg，在 4.30 上抛
TypeError 被外层 except 吞掉，于是会话级人格静默退回全局默认——本文件锁住「不静默
降级」这条边界：三种签名都要真正调用到 resolver，而不是落进 fallback。
"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock


def _install_stub():
    """最小 astrbot stub（同 tests/test_v1281_logger_source.py）。

    单独跑本文件时也要拿得到 `astrbot.api.logger`；同进程里先跑的测试可能只造了空壳。
    """
    astrbot = sys.modules.get("astrbot")
    if astrbot is None:
        astrbot = types.ModuleType("astrbot")
        sys.modules["astrbot"] = astrbot
    api = getattr(astrbot, "api", None)
    if not isinstance(api, types.ModuleType):
        api = types.ModuleType("astrbot.api")
        astrbot.api = api
        sys.modules["astrbot.api"] = api
    if not hasattr(api, "logger"):
        api.logger = logging.getLogger("astrbot")


_install_stub()

from social.persona import NO_PERSONA_MARKER, resolve_persona, resolve_persona_id  # noqa: E402


def _ctx(persona_mgr, conversation_persona_id=None):
    conv_mgr = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="conversation"),
        get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id=conversation_persona_id)),
    )
    return SimpleNamespace(persona_manager=persona_mgr, conversation_manager=conv_mgr)


def _persona(pid: str, name: str) -> dict:
    return {"persona_id": pid, "name": name, "prompt": name + "的设定原文"}


class OldStyleManager:
    """4.30 之前：四个参数，最后一个带默认值。"""

    def __init__(self, resolution):
        self.resolution = resolution
        self.calls = []
        self.get_default_persona_v3 = AsyncMock(return_value=_persona("default", "默认人格"))

    async def resolve_selected_persona(
        self, umo, conversation_persona_id, platform_name, provider_settings=None
    ):
        self.calls.append(
            {
                "umo": umo,
                "conversation_persona_id": conversation_persona_id,
                "platform_name": platform_name,
                "provider_settings": provider_settings,
            }
        )
        return self.resolution


class New430Manager:
    """4.30 起：keyword-only 两参，第三个位置是 use_webchat_special_default。"""

    def __init__(self, resolution):
        self.resolution = resolution
        self.calls = []
        self.get_default_persona_v3 = AsyncMock(return_value=_persona("default", "默认人格"))

    async def resolve_selected_persona(self, *, umo, platform_name):
        self.calls.append({"umo": umo, "platform_name": platform_name})
        return self.resolution


class PermissiveManager:
    """签名写成 **kwargs 的实现（部分整合包/魔改版会这么做）。"""

    def __init__(self, resolution):
        self.resolution = resolution
        self.calls = []
        self.get_default_persona_v3 = AsyncMock(return_value=_persona("default", "默认人格"))

    async def resolve_selected_persona(self, **kwargs):
        self.calls.append(kwargs)
        return self.resolution


class ResolverSignatureCompatTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_three_signatures_are_actually_called(self):
        for label, factory in (
            ("old", OldStyleManager),
            ("4.30", New430Manager),
            ("kwargs", PermissiveManager),
        ):
            with self.subTest(manager=label):
                mgr = factory(("P", _persona("P", "会话人格"), None, False))
                name, prompt = await resolve_persona(_ctx(mgr, "P"), "qq:FriendMessage:42")
                self.assertEqual(len(mgr.calls), 1, "%s: resolver 没被调用（被 except 吞了）" % label)
                self.assertEqual(name, "会话人格")
                self.assertIn("设定原文", prompt)
                mgr.get_default_persona_v3.assert_not_awaited()

    async def test_new_signature_never_receives_removed_kwargs(self):
        mgr = New430Manager(("P", _persona("P", "会话人格"), False))
        await resolve_persona(_ctx(mgr, "P"), "qq:FriendMessage:42")
        self.assertEqual(set(mgr.calls[0]), {"umo", "platform_name"})

    async def test_old_signature_still_gets_conversation_persona_id(self):
        mgr = OldStyleManager(("P", _persona("P", "会话人格"), "P", False))
        await resolve_persona(_ctx(mgr, "P"), "qq:FriendMessage:42")
        self.assertEqual(mgr.calls[0]["conversation_persona_id"], "P")
        self.assertEqual(mgr.calls[0]["platform_name"], "")

    async def test_sentinel_still_means_no_persona(self):
        for label, factory in (
            ("old", lambda: OldStyleManager((NO_PERSONA_MARKER, None, NO_PERSONA_MARKER, False))),
            ("4.30", lambda: New430Manager((NO_PERSONA_MARKER, None, False))),
        ):
            with self.subTest(manager=label):
                mgr = factory()
                self.assertEqual(await resolve_persona(_ctx(mgr, None), "qq:FriendMessage:42"), ("", ""))
                mgr.get_default_persona_v3.assert_not_awaited()


class PersonaIdSlotThreeTest(unittest.IsolatedAsyncioTestCase):
    """4.30 把第 3 位从「强制人格 id」换成了 bool，不能当 id 用。"""

    async def test_bool_slot_is_not_treated_as_forced_id(self):
        mgr = New430Manager(("P", _persona("P", "名"), True))
        pid = await resolve_persona_id(_ctx(mgr, None), "qq:FriendMessage:42")
        self.assertEqual(pid, "")

    async def test_bound_conversation_still_shares_state(self):
        mgr = New430Manager(("P", _persona("P", "名"), True))
        pid = await resolve_persona_id(_ctx(mgr, "P"), "qq:FriendMessage:42")
        self.assertEqual(pid, "P")

    async def test_old_forced_id_semantics_unchanged(self):
        mgr = OldStyleManager(("P", _persona("P", "名"), "P", False))
        self.assertEqual(await resolve_persona_id(_ctx(mgr, None), "umo"), "P")


if __name__ == "__main__":
    unittest.main()
