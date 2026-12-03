"""ASO 3.0：门面和 JSON 都只读经确认的 Core 角色。"""

from __future__ import annotations

import logging
import sys
import types
import unittest
from unittest.mock import patch

# 定向跑本文件不依赖 AstrBot 安装；也不占用全套测试的宿主 stub。
if "astrbot" not in sys.modules:
    _api = types.ModuleType("astrbot.api")
    _api.logger = logging.getLogger("autonomous_social_v300_core_route_test")
    _bot = types.ModuleType("astrbot")
    _bot.api = _api
    sys.modules.update({"astrbot": _bot, "astrbot.api": _api})
    try:
        from social import core_facade
        from social.core_bridge import CoreBridge
    finally:
        sys.modules.pop("astrbot.api", None)
        sys.modules.pop("astrbot", None)
else:
    from social import core_facade
    from social.core_bridge import CoreBridge


_BID = "123456789"
_UID = "333333333"
_GROUP_UMO = "aiocqhttp:GroupMessage:444444444"
_PERSONA_A = "d0b93220-2ac8-4c72-8056-c8f225562ecf"
_PERSONA_B = "2bcdb4e8-50f0-4c2d-9712-382e60b53644"
_ROLE_A = f"persona-id:{_PERSONA_A}"
_ROLE_B = f"persona-id:{_PERSONA_B}"


class _OldAPI:
    def __init__(self, version=2):
        self.version = version
        self.calls = []

    def api_version(self):
        return self.version

    def clock(self, role_id):
        self.calls.append(role_id)
        return {"role_id": role_id}


class _BrokenVersionAPI(_OldAPI):
    @property
    def api_version(self):
        raise RuntimeError("version unavailable")


class _EnumeratedAPI(_OldAPI):
    def __init__(self, roles, *, version=3):
        super().__init__(version)
        self.roles = roles

    def role_ids(self):
        if isinstance(self.roles, Exception):
            raise self.roles
        return self.roles

    def capabilities(self):
        return ["clock", "brief", "user"]


def _role(energy: int, name: str) -> dict:
    return {"self": {"energy": energy}, "users": {_UID: {"nickname": name}}}


class TestFacadeRoleRoute(unittest.TestCase):
    def setUp(self):
        core_facade.reset()
        self.addCleanup(core_facade.reset)

    def test_modern_uses_explicit_canonical_key_only(self):
        api = _EnumeratedAPI([_ROLE_B, _BID, _ROLE_A])
        for persona_id in (_PERSONA_A, _ROLE_A):
            with self.subTest(persona_id=persona_id):
                route = core_facade.resolve_role(api, _BID, persona_id=persona_id)
                self.assertEqual(route.role_id, _ROLE_A)
                self.assertFalse(route.allow_legacy_bid)
                self.assertEqual(core_facade.clock(api, route.role_id), {"role_id": _ROLE_A})
        self.assertEqual(api.calls, [_ROLE_A, _ROLE_A])

    def test_modern_does_not_guess_from_unique_role_or_bot_alias(self):
        for roles in ([_ROLE_A], [_BID, _ROLE_A], [_ROLE_A, _ROLE_B]):
            with self.subTest(roles=roles):
                api = _EnumeratedAPI(roles)
                route = core_facade.resolve_role(api, _BID)
                self.assertIsNone(route.role_id)
                self.assertFalse(route.allow_legacy_bid)
                self.assertIn("别名", route.reason)
                self.assertEqual(core_facade.status()["route_reason"], route.reason)
                self.assertEqual(api.calls, [])

    def test_modern_missing_explicit_persona_does_not_retarget(self):
        api = _EnumeratedAPI([_ROLE_B, _BID])
        route = core_facade.resolve_role(api, _BID, persona_id=_PERSONA_A)
        self.assertIsNone(route.role_id)
        self.assertFalse(route.allow_legacy_bid)
        self.assertIn("显式人格", route.reason)
        self.assertEqual(api.calls, [])

    def test_unusable_modern_roster_may_try_only_explicit_canonical_key(self):
        apis = [_OldAPI(version=3), _OldAPI(version=None), _OldAPI(version=True), _BrokenVersionAPI()]
        apis += [_EnumeratedAPI(roles) for roles in ([], RuntimeError("roster"), {_BID: True})]
        for api in apis:
            with self.subTest(api=type(api).__name__, roles=getattr(api, "roles", None)):
                unknown = core_facade.resolve_role(api, _BID)
                self.assertIsNone(unknown.role_id)
                self.assertFalse(unknown.allow_legacy_bid)
                self.assertIn("角色列表", unknown.reason)
                explicit = core_facade.resolve_role(api, _BID, persona_id=_PERSONA_A)
                self.assertEqual(explicit.role_id, _ROLE_A)
                self.assertFalse(explicit.allow_legacy_bid)
                self.assertEqual(core_facade.clock(api, explicit.role_id)["role_id"], _ROLE_A)
                self.assertEqual(api.calls, [_ROLE_A])

    def test_legacy_exact_bot_is_compatible_with_or_without_roster(self):
        for api in (_OldAPI(), _EnumeratedAPI([], version=2), _EnumeratedAPI([_BID], version=3)):
            with self.subTest(api=type(api).__name__, version=api.version):
                route = core_facade.resolve_role(api, _BID, persona_id=_PERSONA_A)
                self.assertEqual(route.role_id, _BID)
                self.assertTrue(route.allow_legacy_bid)
                self.assertEqual(core_facade.clock(api, route.role_id)["role_id"], _BID)
                self.assertEqual(api.calls, [_BID])

    def test_legacy_does_not_guess_group_user_or_unprefixed_persona_keys(self):
        for roles in ([_GROUP_UMO], [_UID], [_PERSONA_A], ["other-bot", _GROUP_UMO, _UID]):
            with self.subTest(roles=roles):
                api = _EnumeratedAPI(roles, version=2)
                self.assertIsNone(core_facade.resolve_role(api, _BID, persona_id=_PERSONA_A).role_id)
                self.assertEqual(api.calls, [])


class TestJsonRoleRoute(unittest.TestCase):
    def setUp(self):
        self.bridge = CoreBridge("linked")
        warning = patch("social.core_bridge.logger.warning")
        self.warn = warning.start()
        self.addCleanup(warning.stop)

    def test_canonical_self_and_users_stay_separate_for_same_bot(self):
        root = {
            "_state_version": 6,
            "roles": {
                _BID: _role(11, "历史称呼"),
                _ROLE_A: _role(51, "旧人格内称呼"),
                _ROLE_B: _role(72, "旧人格内称呼乙"),
            },
            "persona_role_aliases": {_BID: [_ROLE_A, _ROLE_B]},
            "persona_relations": {
                _ROLE_A: {"users": {_UID: {"nickname": "甲的称呼"}}},
                _ROLE_B: {"users": {_UID: {"nickname": "乙的称呼"}}},
            },
        }
        view_a = self.bridge.bot_self_state(_BID, root, persona_id=_PERSONA_A)
        snap_b = self.bridge.load_snapshot(_BID, _UID, root, persona_id=_ROLE_B)
        snap_a = self.bridge.load_snapshot(_BID, _UID, root, persona_id=_ROLE_A)
        self.assertEqual(view_a["energy"], 51)
        self.assertEqual((snap_b["energy"], snap_b["nickname"]), (72, "乙的称呼"))
        self.assertEqual((snap_a["energy"], snap_a["nickname"]), (51, "甲的称呼"))

    def test_preloaded_roots_do_not_share_cached_self_view(self):
        old = {"roles": {_ROLE_A: _role(51, "甲的称呼")}}
        new = {"roles": {_ROLE_A: _role(61, "甲的称呼")}}
        self.assertEqual(self.bridge.bot_self_state(_BID, old, persona_id=_PERSONA_A)["energy"], 51)
        self.assertEqual(self.bridge.load_snapshot(_BID, _UID, new, persona_id=_PERSONA_A)["energy"], 61)

    def test_missing_user_in_persona_bucket_does_not_read_legacy_user(self):
        root = {
            "roles": {_ROLE_A: _role(51, "历史称呼"), _BID: _role(11, "BOT 称呼")},
            "persona_relations": {_ROLE_A: {"users": {}}},
        }
        view = self.bridge.load_snapshot(_BID, _UID, root, persona_id=_PERSONA_A)
        self.assertEqual((view["energy"], view["nickname"]), (51, ""))
        self.assertEqual(CoreBridge.role_users(root, _ROLE_A), {})

    def test_modern_json_never_follows_alias_or_arbitrary_role(self):
        for aliases in ([_ROLE_B], [_ROLE_A, _ROLE_B]):
            with self.subTest(aliases=aliases):
                root = {
                    "roles": {_BID: _role(11, "历史称呼"), _ROLE_B: _role(72, "另一个人格")},
                    "persona_role_aliases": {_BID: aliases},
                }
                self.assertIsNone(self.bridge.bot_self_state(_BID, root))
                self.assertIsNone(self.bridge.load_snapshot(_BID, _UID, root, persona_id=_PERSONA_A))
        self.assertEqual(self.warn.call_count, 2)  # 每种路由失败只警告一次。

    def test_modern_json_markers_block_legacy_even_without_canonical_role(self):
        for marker in (
            {"_state_version": 6},
            {"persona_role_aliases": {_BID: [_ROLE_B]}},
            {"persona_core_roles": {_ROLE_B: _ROLE_B}},
        ):
            with self.subTest(marker=marker):
                root = {"roles": {_BID: _role(11, "历史称呼")}, **marker}
                self.assertIsNone(self.bridge.bot_self_state(_BID, root))
                self.assertIsNone(self.bridge.load_snapshot(_BID, _UID, root, persona_id=_PERSONA_A))

    def test_legacy_json_requires_exact_bot_and_obeys_facade_policy(self):
        legacy = {"_state_version": 5, "roles": {_BID: _role(31, "旧 Core 称呼")}}
        self.assertEqual(self.bridge.bot_self_state(_BID, legacy)["energy"], 31)
        self.assertEqual(self.bridge.load_snapshot(_BID, _UID, legacy)["nickname"], "旧 Core 称呼")
        no_match = {"roles": {_GROUP_UMO: _role(31, "不是角色"), _UID: _role(25, "不是该 BOT")}}
        self.assertIsNone(self.bridge.load_snapshot(_BID, _UID, no_match))
        route = core_facade.resolve_role(_EnumeratedAPI([_ROLE_B]), _BID, persona_id=_PERSONA_A)
        self.assertFalse(route.allow_legacy_bid)
        self.assertIsNone(self.bridge.bot_self_state(
            _BID, legacy, persona_id=_PERSONA_A, allow_legacy_bid=route.allow_legacy_bid,
        ))
        self.assertIsNone(self.bridge.load_snapshot(
            _BID, _UID, legacy, persona_id=_PERSONA_A, allow_legacy_bid=route.allow_legacy_bid,
        ))
        canonical = {"roles": {_ROLE_A: _role(51, "甲的称呼")}}
        snap = self.bridge.load_snapshot(
            _BID, _UID, canonical, persona_id=_PERSONA_A, allow_legacy_bid=route.allow_legacy_bid,
        )
        self.assertEqual(snap["energy"], 51)

    def test_malformed_json_roles_fail_closed(self):
        for root in (
            {"roles": []},
            {"roles": {_ROLE_A: [], _BID: _role(11, "历史称呼")}},
            {"roles": {}, "persona_relations": {_ROLE_A: {"users": {_UID: {"nickname": "仅关系"}}}}},
        ):
            with self.subTest(root=root):
                self.assertIsNone(self.bridge.bot_self_state(_BID, root, persona_id=_PERSONA_A))
                self.assertIsNone(self.bridge.load_snapshot(_BID, _UID, root, persona_id=_PERSONA_A))


if __name__ == "__main__":
    unittest.main()
