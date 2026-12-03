"""ASC 3.0.0: explicit persona identity and platform-local state."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

# Reuse the existing state test's installation of the minimal AstrBot stub.
from test_v217_state import SocialState
from social.persona import NO_PERSONA_MARKER, resolve_persona_id


class ScopedPersonaStateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.state = SocialState(str(self.path), time_source=lambda: 200_000.0)

    def restart(self):
        self.state.save()
        self.state = SocialState(str(self.path), time_source=lambda: 200_000.0)

    def test_explicit_empty_and_omitted_persona_differ(self):
        s = self.state
        s.user("a", "42", "", platform="qq")["name"] = "local"
        s.user("a", "42", "P", platform="qq")["name"] = "persona-p"
        self.assertEqual(s.user("a", "42", platform="qq")["name"], "persona-p")
        self.assertEqual(s.find_user("a", "42", persona_id="", platform="qq")["name"], "local")
        self.assertEqual(s.user("a", "42", NO_PERSONA_MARKER, platform="qq")["name"], "local")
        self.assertEqual(s.user("a", "42", platform="qq")["name"], "local")
        self.assertEqual(s.user("a", "42", "Q", platform="qq")["name"], "")
        self.assertEqual(s.user("a", "42", "P", platform="qq")["name"], "persona-p")
        self.assertEqual(s.user("a", "42", None, platform="qq")["name"], "local")
        self.restart()
        self.assertEqual(self.state.user("a", "42", platform="qq")["name"], "local")
        self.assertEqual(self.state.user("a", "42", "P", platform="qq")["name"], "persona-p")

    def test_cross_account_sharing_exact_platform_and_local_umo(self):
        s = self.state
        a = s.user("a", "42", "P", platform="qq")
        a.update({"name": "a", "umo": "qq:FriendMessage:a-route"})
        self.assertIsNone(s.find_user("b", "42", platform="qq", persona_id="P"))
        b = s.user("b", "42", "P", platform="qq")
        self.assertEqual(b["name"], "a")
        self.assertEqual(b.get("umo"), "")
        b.update({"name": "shared", "umo": "qq:FriendMessage:b-route"})
        self.assertEqual(a["name"], "shared")
        self.assertEqual(a["umo"], "qq:FriendMessage:a-route")
        self.assertEqual(a["__platform"], "qq")
        self.assertEqual(a["__persona_id"], "P")
        self.assertEqual(deepcopy(a), dict(a))
        self.assertEqual(dict(a)["umo"], "qq:FriendMessage:a-route")
        for other in ("telegram", "QQ", "another-qq-instance"):
            self.assertEqual(s.user("a", "42", "P", platform=other)["name"], "")
        self.assertEqual(s.user("a", "42", "Q", platform="qq")["name"], "")
        self.assertEqual(s.user("b", "42", "", platform="qq")["name"], "")
        s.user("a", "42", "P", platform="qq")
        s.user("b", "42", "P", platform="qq")
        self.restart()
        self.assertEqual(self.state.find_user("a", "42", platform="qq")["umo"], "qq:FriendMessage:a-route")
        self.assertEqual(self.state.find_user("b", "42", platform="qq")["umo"], "qq:FriendMessage:b-route")
        self.assertEqual(self.state.find_user("b", "42", platform="qq")["name"], "shared")

    def test_scope_routes_bid_uid_methods_and_bot_iteration(self):
        s = self.state
        with s.user_scope("a", "qq", uid="42", persona_id="P"):
            s.record_incoming("a", "42", "qq chat")
            s.user("a", "other")["name"] = "other local"
            self.assertEqual(s.current_platform("a"), "qq")
            self.assertEqual(s.persona_id_for_user("a", "42"), "P")
            self.assertEqual(s.persona_id_for_user("a", "other"), "")
            self.assertEqual(set(s.bot("a")["users"]), {"42", "other"})
            with s.user_scope("a", "telegram", uid="42", persona_id=""):
                s.record_incoming("a", "42", "telegram chat")
                self.assertEqual(set(s.bot("a")["users"]), {"42"})
                self.assertEqual(s.user("a", "42")["last_message"], "telegram chat")
            self.assertEqual(s.user("a", "42")["last_message"], "qq chat")
        self.assertEqual(s.current_platform("a"), "")
        self.assertEqual(s.bot("a")["users"], {})
        self.assertEqual(set(s.iter_account_scopes()), {("a", "qq"), ("a", "telegram")})
        self.assertEqual({(bid, platform, uid) for bid, platform, uid, _ in s.iter_users()}, {
            ("a", "qq", "42"), ("a", "qq", "other"), ("a", "telegram", "42"),
        })
        self.assertEqual(list(s.iter_users("a", "")), [])

    def test_local_state_is_per_account_and_platform(self):
        s = self.state
        for bid, platform, label in (("a", "qq", "one"), ("b", "qq", "two"), ("a", "tg", "three")):
            s.user(bid, "42", "", platform=platform)["name"] = label
        self.restart()
        for bid, platform, label in (("a", "qq", "one"), ("b", "qq", "two"), ("a", "tg", "three")):
            self.assertEqual(self.state.find_user(bid, "42", platform=platform)["name"], label)
        self.assertIsNone(self.state.find_user("b", "42", platform="tg"))
        self.assertIsNone(self.state.find_user("a", "42"))

    def test_legacy_persona_aliases_are_preserved_but_never_imported(self):
        legacy_a = {"message_count": 9, "umo": "qq:FriendMessage:42"}
        legacy_b = {"message_count": 9, "umo": "tg:FriendMessage:42"}
        old = {
            "bots": {"a": {"users": {"42": legacy_a}}, "b": {"users": {"42": legacy_b}}},
            "_persona_users": {"P": {"42": legacy_b}},
            "_persona_user_accounts": {"a": {"42": "P"}, "b": {"42": "P"}},
            "_persona_user_migrations": {"P": {"a": {"42": True}, "b": {"42": True}}},
        }
        self.path.write_text(json.dumps(old), encoding="utf-8")
        s = SocialState(str(self.path))
        self.assertEqual(list(s.iter_users()), [])
        for bid, platform in (("a", "qq"), ("b", "tg"), ("a", "tg"), ("a", "")):
            self.assertEqual(s.user(bid, "42", "P", platform=platform)["message_count"], 0)
            self.assertEqual(s.user(bid, "42", "", platform=platform)["message_count"], 0)
        s.save()
        disk = json.loads(self.path.read_text(encoding="utf-8"))
        for table in ("_persona_users", "_persona_user_accounts", "_persona_user_migrations"):
            self.assertEqual(disk[table], old[table])
        self.assertEqual(disk["_legacy_persona_account_users"], {"a": {"42": legacy_a}, "b": {"42": legacy_b}})
        self.assertEqual(SocialState(str(self.path)).find_user("a", "42", platform="qq")["message_count"], 0)

    def test_legacy_local_claimed_once_only_by_its_exact_direct_route(self):
        old_users = {"42": {"umo": "QQ-Custom:FriendMessage:42", "name": "old"}, "orphan": {"name": "unknown"}}
        self.path.write_text(json.dumps({"bots": {"a": {"users": old_users}}}), encoding="utf-8")
        s = self.state = SocialState(str(self.path))
        self.assertEqual(s.user("a", "42", "", platform="qq-custom")["name"], "")
        self.assertEqual(s.user("a", "42", "P", platform="QQ-Custom")["name"], "")
        self.assertEqual(s.user("a", "42", "", platform="QQ-Custom")["name"], "old")
        self.assertIsNone(s.find_user("a", "42", platform=""))
        self.assertEqual(s.user("b", "42", "", platform="QQ-Custom")["name"], "")
        self.assertEqual(s.user("a", "orphan", "", platform="QQ-Custom")["name"], "")
        self.assertEqual(s.find_user("a", "orphan", platform="")["name"], "unknown")
        self.restart()
        self.assertEqual(self.state.find_user("a", "42", platform="QQ-Custom")["name"], "old")
        self.assertEqual(self.state.find_user("a", "orphan", platform="")["name"], "unknown")

    def test_shared_contact_detach_and_prune_do_not_remove_other_account(self):
        s = self.state
        a = s.user("a", "42", "P", platform="qq")
        a.update(last_seen=1.0, last_message="expired")
        s.user("b", "42", "P", platform="qq")["umo"] = "qq:FriendMessage:42"
        with s.user_scope("a", "qq"):
            users = s.bot("a")["users"]
            self.assertEqual(users.pop("42")["last_message"], "expired")
            self.assertNotIn("42", users)
        self.assertEqual(s.find_user("b", "42", platform="qq")["last_message"], "expired")
        self.assertEqual(s.prune_expired(1), 1)
        self.assertEqual(s.find_user("b", "42", platform="qq")["last_message"], "")
        self.restart()
        self.assertIsNone(self.state.find_user("a", "42", platform="qq"))
        self.assertEqual(self.state.find_user("b", "42", platform="qq")["umo"], "qq:FriendMessage:42")

    def test_task_local_platform_does_not_leak_across_await(self):
        async def run():
            ready = asyncio.Event()
            other_done = asyncio.Event()

            async def qq():
                with self.state.user_scope("a", "qq", uid="42", persona_id="P"):
                    self.state.user("a", "42")["name"] = "qq"
                    ready.set()
                    await other_done.wait()
                    self.assertEqual(self.state.current_platform("a"), "qq")
                    self.assertEqual(self.state.user("a", "42")["name"], "qq")

            async def tg():
                await ready.wait()
                with self.state.user_scope("a", "tg", uid="42", persona_id="P"):
                    self.assertEqual(self.state.current_platform("a"), "tg")
                    self.state.user("a", "42")["name"] = "tg"
                other_done.set()

            await asyncio.gather(qq(), tg())
            self.assertEqual(self.state.current_platform("a"), "")

        asyncio.run(run())


class ExplicitPersonaResolverTest(unittest.IsolatedAsyncioTestCase):
    def context(self, conversation, resolution):
        conv_mgr = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value="conversation"),
            get_conversation=AsyncMock(return_value=SimpleNamespace(persona_id=conversation)),
        )
        mgr = SimpleNamespace(selected_default_persona_v3={"persona_id": "default"})
        if resolution is not None:
            mgr.resolve_selected_persona = AsyncMock(return_value=resolution)
        return SimpleNamespace(persona_manager=mgr, conversation_manager=conv_mgr)

    async def test_only_explicit_selection_shares(self):
        for conversation, resolution, expected in (
            (None, ("default", {"name": "Default"}, None, False), ""),
            ("P", ("P", {"name": "P"}, None, False), "P"),
            (None, ("P", {"name": "P"}, "P", False), "P"),
            ("P", ("Q", {"name": "Q"}, "Q", False), "Q"),
            ("P", (NO_PERSONA_MARKER, None, NO_PERSONA_MARKER, False), ""),
            (NO_PERSONA_MARKER, None, ""),
            (None, None, ""),
            ("Legacy", None, "Legacy"),
        ):
            with self.subTest(conversation=conversation, resolution=resolution):
                self.assertEqual(await resolve_persona_id(self.context(conversation, resolution), "qq:FriendMessage:42"), expected)
