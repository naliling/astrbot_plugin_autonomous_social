"""ASC 3.0 scope contract; offline mocks only, no Companion store/host access."""

from __future__ import annotations

import asyncio
import logging
import sys
import types
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
if not (_ROOT / "_conf_schema.json").is_file():
    _ROOT = _ROOT / "astrbot_plugin_autonomous_social"
if "astrbot.api" not in sys.modules:
    astrbot = sys.modules.setdefault("astrbot", types.ModuleType("astrbot"))
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger(__name__)
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot.api": api, "astrbot.api.event": event})
sys.path.insert(0, str(_ROOT))

from social import memory_bridge as mb  # noqa: E402


SCOPE = mb.MemoryScope("bot-7", "npc-adapter", "npc-adapter:FriendMessage:route:100", "100")


def row(identity=SCOPE, **changes):
    # 2.6.11 serialize_memory does not emit a separate platform column.
    return {
        "scope": "private", "session_id": identity.session_id, "group_id": "",
        "owner_bot_id": identity.bot_id, "subject": {"kind": "user", "id": identity.user_id},
        "object": {"kind": "bot", "id": identity.bot_id}, "visibility": "private_pair",
        "sayability": "direct", "lifecycle": "stable_memory", "review_status": "auto",
        "validity_status": "active", "mention_policy": "", "content": "跟进上次的面试",
        **changes,
    }


class Companion2611:
    """Double for the inspected 2.6.11 interface, not a running installation."""

    def __init__(self):
        self.active = True
        self.rows = []
        self.calls = []
        self.search_hook = None
        self.legacy_calls = []

    def bridge_lifecycle_status(self):
        return {"active": self.active}

    async def search(self, query, *, session_context=None, top_k=None, p5_attestation=None, p5_attestation_consumer=None):
        self.calls.append((query, session_context, top_k))
        if self.search_hook is not None:
            return await self.search_hook()
        return self.rows

    async def compose_context(self, *, query="", session_context=None, top_k=None, max_chars=None):
        self.legacy_calls.append("compose_context")
        return "旧版无明确作用域文本"

    def register_private_companion(self, producer):
        self.legacy_calls.append("register_private_companion")
        return None

    async def record_external_memory(
        self, *, user_id="", content="", summary="", payload=None, memory_type="external_memory",
        source_plugin="external", occurred_at="", idempotency_key="", memory_id="", importance=0.62,
        confidence=0.82, tags=None, metadata=None, long_term=True, producer_capability=None,
    ):
        self.legacy_calls.append("record_external_memory")
        return {"ok": True, "state": "stored", "memory_id": "legacy-mem", "deduplicated": False}

    async def record_event(self, **kwargs):
        self.legacy_calls.append("record_event")
        return "unguarded-memory-id"


class ScopedWriterDouble(Companion2611):
    """Hypothetical capability-compatible public surface, not a 2.6.12 claim."""

    def __init__(self):
        super().__init__()
        self.capability = object()
        self.enrollments = []
        self.writes = []
        self.receipt = {"ok": True, "state": "accepted", "memory_id": "scoped-mem", "deduplicated": False}
        self.write_hook = None

    def register_private_companion(self, producer):
        self.enrollments.append(producer)
        return self.capability

    async def record_external_memory(
        self, *, bot_id, platform, session_id, user_id, scope, content, memory_type, source_plugin,
        idempotency_key, metadata, producer_capability,
    ):
        self.writes.append({key: value for key, value in locals().items() if key != "self"})
        if self.write_hook is not None:
            return await self.write_hook()
        return self.receipt


class Registry:
    def __init__(self, bridge, *, with_module=True):
        self.producer = SimpleNamespace()
        self.asc = SimpleNamespace(name=mb.SOURCE_PLUGIN, activated=True, star_cls=self.producer)
        self.companion = SimpleNamespace(
            name=mb.MEMORY_PLUGIN_ID, activated=True, star_cls=SimpleNamespace(memory_companion=bridge),
            config={"private_companion_bridge": {"enabled": True}},
            module=SimpleNamespace(get_memory_companion_bridge=lambda: bridge) if with_module else None,
        )
        self.stars = [self.companion, self.asc]
        self.registry_calls = 0

    def get_all_stars(self):
        self.registry_calls += 1
        return self.stars

    def reload(self, bridge):
        self.companion.star_cls = SimpleNamespace(memory_companion=bridge)
        self.companion.module = SimpleNamespace(get_memory_companion_bridge=lambda: bridge)


class ScopedMemoryBridgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mb.reset()
        mb.memory_status_text(None)
        self.bridge = Companion2611()
        self.host = Registry(self.bridge)

    def tearDown(self):
        mb.reset()
        mb.memory_status_text(None)

    async def test_registry_missing_inactive_and_error_are_distinct(self):
        self.assertEqual((await mb.read_memory(None, SCOPE)).state, "no_registry")
        self.host.companion.activated = False
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "inactive")
        self.host.stars = []
        self.host.get_registered_star = lambda name: self.host.companion
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "missing")
        broken = SimpleNamespace(get_all_stars=lambda: 123)
        self.assertEqual((await mb.read_memory(broken, SCOPE)).state, "registry_error")
        self.assertEqual(self.bridge.calls, [])

    async def test_named_registry_lookup_matches_registered_module(self):
        context = SimpleNamespace(get_registered_star=lambda name: {
            mb.MEMORY_PLUGIN_ID: self.host.companion, "MemoryCompanion": self.host.companion,
        }.get(name))
        self.bridge.rows = [row()]
        self.assertEqual((await mb.read_memory(context, SCOPE)).state, "ok")
        self.assertEqual(len(self.bridge.calls), 1)

    async def test_no_guessing_with_multiple_candidates_or_old_factory(self):
        self.host.stars.append(Registry(Companion2611()).companion)
        found = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((found.state, found.detail), ("unavailable", "companion_registry_ambiguous"))
        self.host.stars.pop()
        self.host.companion.star_cls = SimpleNamespace(memory_companion=Companion2611())
        found = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((found.state, found.detail), ("unavailable", "companion_instance_changed"))
        self.assertEqual(self.bridge.calls, [])

    async def test_direct_member_requires_registry_activation_and_exposure(self):
        self.host = Registry(self.bridge, with_module=False)
        self.bridge.rows = [row()]
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "ok")
        self.host.companion.config = None
        result = await mb.read_memory(self.host, SCOPE)
        self.assertEqual(result.detail, "bridge_exposure_unverified")
        self.bridge.coordination_status = lambda: {"bridge_enabled": True}
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "ok")
        self.bridge.coordination_status = lambda: {"bridge_enabled": False}
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "disabled")
        self.assertEqual(len(self.bridge.calls), 2)

    async def test_factory_that_withholds_access_is_not_bypassed(self):
        self.host.companion.module.get_memory_companion_bridge = lambda: None
        result = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((result.state, result.detail), ("unavailable", "bridge_not_exposed"))
        self.host.companion.config["private_companion_bridge"]["enabled"] = False
        result = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((result.state, result.detail), ("disabled", "companion_bridge_disabled"))
        self.assertEqual(self.bridge.calls, [])

    async def test_switch_states_do_not_mask_no_registry(self):
        status = mb.memory_status_text(None, enabled=False, tools_enabled=True)
        self.assertIn("memory_bridge_enabled：关", status)
        self.assertIn("memory_tools_enabled：开", status)
        self.assertIn("no_registry", status)
        self.assertNotIn("未发现插件", status)
        self.assertEqual((await mb.read_memory(self.host, SCOPE, enabled=False)).state, "disabled")
        self.assertEqual((await mb.search_memory(self.host, SCOPE, enabled=False)).state, "disabled")
        self.assertEqual((await mb.write_memory(self.host, SCOPE, content="x", enabled=False)).state, "disabled")
        self.assertEqual(self.host.registry_calls, 0)

    async def test_p5_lock_and_read_switches_never_mint_credentials(self):
        config = self.host.companion.config
        self.bridge.rows = [row()]
        config["private_companion_bridge"]["enable_p5_b1_bridge_gate"] = True
        gated = await mb.search_memory(self.host, SCOPE)
        self.assertEqual((gated.state, gated.detail), ("rejected", "companion_read_capability_required"))
        config["private_companion_bridge"]["enable_p5_b1_bridge_gate"] = False
        config["scope_control"] = {"private_recall_enabled": False}
        self.assertEqual((await mb.search_memory(self.host, SCOPE)).detail, "companion_private_recall_disabled")
        self.assertEqual(self.bridge.calls, [])
        config["scope_control"]["private_recall_enabled"] = True
        config["memory_injection"] = {"enabled": False}
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).detail, "companion_memory_injection_disabled")
        self.assertEqual((await mb.search_memory(self.host, SCOPE)).state, "ok")
        self.assertEqual(self.bridge.legacy_calls, [])

    async def test_exact_scope_has_no_inferred_identity_or_legacy_fallback(self):
        for scope in (
            replace(SCOPE, bot_id=""), replace(SCOPE, bot_id="self"), replace(SCOPE, user_id=""),
            replace(SCOPE, user_id=" raw-id "), replace(SCOPE, user_id="1" * 121),
            replace(SCOPE, platform="different"), replace(SCOPE, session_id="core-session"),
            replace(SCOPE, session_id="npc-adapter:Unknown:100"), replace(SCOPE, scope="group"),
            replace(SCOPE, session_id="npc-adapter:GroupMessage:100"), replace(SCOPE, session_id="npc-adapter:FriendMessage:"),
        ):
            with self.subTest(scope=scope):
                self.assertEqual((await mb.read_memory(self.host, scope)).state, "invalid_scope")
                self.assertEqual((await mb.write_memory(self.host, scope, content="x")).state, "invalid_scope")
        self.assertEqual(self.host.registry_calls, 0)
        self.assertEqual(self.bridge.legacy_calls, [])

    async def test_read_passes_real_shape_and_returns_only_bounded_text(self):
        self.bridge.rows = [row(content=" first \n second   "), row(content="next")]
        result = await mb.read_memory(self.host, SCOPE, query="x" * 1500, top_k=12, max_chars=12)
        self.assertEqual((result.state, result.text), ("ok", "first second"))
        self.assertEqual(self.bridge.calls, [("x" * 1400, {
            "bot_id": SCOPE.bot_id, "platform": SCOPE.platform, "session_id": SCOPE.session_id,
            "user_id": SCOPE.user_id, "scope": "private", "strict_session_only": True,
        }, 8)])
        self.assertEqual(self.bridge.legacy_calls, [])
        self.assertIn("最近读：有可用记忆", mb.memory_status_text(self.host))
        self.bridge.rows = [row(content="different")]
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).text, "different")

    async def test_legacy_matching_user_or_umo_alone_never_proves_scope(self):
        controls = [
            {"session_id": "npc-adapter:FriendMessage:other"}, {"scope": "group"}, {"platform": "other-platform"},
            {"owner_bot_id": "wrong-bot"}, {"object": {"kind": "bot", "id": "other-bot"}},
            {"owner_bot_id": "self", "object": {"kind": "bot", "id": "self"}},
            {"subject": {"kind": "user", "id": "alias-100"}}, {"user_id": "another-user"},
            {"subject": {"kind": "person", "id": "person_100"}}, {"group_id": "group-id"},
            {"visibility": "shareable"}, {"sayability": "indirect"}, {"sayability": "internal_only"},
            {"review_status": "pending"}, {"validity_status": "expired"}, {"lifecycle": "archived"},
            {"lifecycle": "raw_event"}, {"mention_policy": "avoid_unless_asked"}, {"mention_policy": "tone_only"},
        ]
        self.bridge.rows = [row(content="hidden", **changes) for changes in controls]
        empty = await mb.search_memory(self.host, SCOPE)
        self.assertEqual((empty.state, empty.items, empty.detail), ("empty", (), "no_eligible_rows"))
        self.bridge.rows.extend([row(platform=SCOPE.platform), row(), row(content="explicit", platform=SCOPE.platform)])
        usable = await mb.search_memory(self.host, SCOPE)
        self.assertEqual((usable.state, usable.items), ("ok", ("跟进上次的面试", "explicit")))
        self.assertNotIn("hidden", str(usable))

    async def test_plain_empty_placeholder_and_malformed_response_differ(self):
        unpopulated = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((unpopulated.state, unpopulated.text, unpopulated.detail), ("empty", "", "no_available_rows"))
        self.bridge.rows = [row(content="  "), row(content="（记忆内容因预算不足未展开）")]
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).detail, "no_eligible_rows")
        self.bridge.rows = "opaque context that cannot be audited"
        failed = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((failed.state, failed.text, failed.detail), ("failed", "", "invalid_search_response"))
        self.assertNotIn("opaque", mb.memory_status_text(self.host))

    async def test_search_timeout_exception_and_cancellation_are_not_empty(self):
        async def never():
            await asyncio.Event().wait()

        async def broken():
            raise RuntimeError("do not print a private provider response")

        self.bridge.search_hook = never
        with patch.object(mb, "READ_TIMEOUT_SECONDS", 0.01):
            result = await mb.read_memory(self.host, SCOPE)
        self.assertEqual((result.state, result.text, result.detail), ("timeout", "", "search_timeout"))
        self.bridge.search_hook = broken
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).detail, "search_exception")
        self.assertNotIn("private provider response", mb.memory_status_text(self.host))
        self.bridge.search_hook = never
        task = asyncio.create_task(mb.read_memory(self.host, SCOPE))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_reloads_recover_immediately_and_discard_retired_reads(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def deferred():
            started.set()
            await release.wait()
            return [row(content="retired-result")]

        self.bridge.search_hook = deferred
        task = asyncio.create_task(mb.read_memory(self.host, SCOPE))
        await started.wait()
        self.bridge.active = False
        self.assertIn("bridge_not_active", mb.memory_status_text(self.host))
        replacement = Companion2611()
        replacement.rows = [row(content="current-result")]
        self.host.reload(replacement)
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).text, "current-result")
        release.set()
        old = await task
        self.assertEqual((old.state, old.text, old.detail), ("unavailable", "", "companion_instance_changed"))
        self.assertIn("最近读：有可用记忆", mb.memory_status_text(self.host))

    async def test_user_only_external_write_and_wildcard_writer_fail_closed(self):
        good_read = await mb.read_memory(self.host, SCOPE)
        self.assertEqual(good_read.state, "empty")
        result = await mb.write_memory(self.host, SCOPE, content="posted", producer=self.host.producer)
        self.assertEqual((result.state, result.error_code), ("incompatible", "scoped_write_unavailable"))
        self.assertIn("作用域写：能力不兼容", mb.memory_status_text(self.host))
        self.assertEqual(self.bridge.legacy_calls, [])
        self.bridge.record_external_memory = self.bridge.record_event
        self.assertEqual((await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)).state, "incompatible")
        self.assertEqual(self.bridge.legacy_calls, [])

    async def test_external_accept_flag_and_enrollment_are_distinct(self):
        bridge = ScopedWriterDouble()
        self.host.reload(bridge)
        flag = self.host.companion.config["private_companion_bridge"]
        flag["accept_external_records"] = False
        result = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
        self.assertEqual((result.state, result.error_code), ("disabled", "companion_external_records_disabled"))
        flag["accept_external_records"] = True
        result = await mb.write_memory(self.host, SCOPE, content="x", producer=SimpleNamespace())
        self.assertEqual((result.state, result.error_code), ("rejected", "asc_producer_not_registered"))
        self.assertEqual(bridge.enrollments, [])
        for denied in (None, False, True, {}, {"ok": False}, ""):
            with self.subTest(denied=denied):
                bridge.capability = denied
                result = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
                self.assertEqual((result.state, result.error_code), ("rejected", "producer_capability_denied"))
        self.assertEqual(bridge.writes, [])
        bridge.register_private_companion = None
        result = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
        self.assertEqual((result.state, result.error_code), ("incompatible", "producer_enrollment_unavailable"))

    async def test_authorized_writer_gets_exact_fields_scope_bound_key_and_real_grant(self):
        bridge = ScopedWriterDouble()
        self.host.reload(bridge)
        for scope in (SCOPE, SCOPE, replace(SCOPE, bot_id="bot-8"), replace(SCOPE, user_id="200"),
                      replace(SCOPE, session_id="npc-adapter:FriendMessage:second:100"),
                      replace(SCOPE, platform="other", session_id="other:FriendMessage:route:100")):
            with self.subTest(scope=scope):
                result = await mb.write_memory(
                    self.host, scope, content="x", producer=self.host.producer, idempotency_key="same-local-key",
                    metadata={"kind": "proactive", "bot_id": "pretend", "token": "pretend", "nested": {}},
                )
                self.assertEqual((result.state, result.memory_id, result.deduplicated), ("accepted", "scoped-mem", False))
                sent = bridge.writes[-1]
                for name in ("bot_id", "platform", "session_id", "user_id", "scope"):
                    self.assertEqual(sent[name], getattr(scope, name))
                self.assertEqual(sent["source_plugin"], mb.SOURCE_PLUGIN)
                self.assertIs(sent["producer_capability"], bridge.capability)
                self.assertEqual(sent["metadata"], {"kind": "proactive"})
                self.assertTrue(sent["idempotency_key"].startswith("asc:v3:"))
        keys = [call["idempotency_key"] for call in bridge.writes]
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(len(set(keys)), len(keys) - 1)
        self.assertTrue(all(p is self.host.producer for p in bridge.enrollments))

    async def test_receipts_must_be_explicit_and_status_keeps_last_confirmed_acceptance(self):
        bridge = ScopedWriterDouble()
        self.host.reload(bridge)

        async def submit():
            return await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)

        for ambiguous in (None, "ok", {"ok": True}, {"state": "accepted", "memory_id": "mem"},
                          {"ok": 1, "state": "stored", "memory_id": "mem"},
                          {"ok": True, "state": "accepted", "memory_id": ""},
                          {"ok": True, "state": "deduplicated", "memory_id": "mem", "deduplicated": False}):
            with self.subTest(ambiguous=ambiguous):
                bridge.receipt = ambiguous
                result = await submit()
                self.assertEqual((result.state, result.error_code, result.memory_id), ("failed", "invalid_write_receipt", ""))
        self.assertIn("最近确认写入：无", mb.memory_status_text(self.host))
        bridge.receipt = {"ok": True, "state": "stored", "memory_id": "mem", "deduplicated": False}
        self.assertEqual((await submit()).state, "accepted")
        bridge.receipt = {"ok": True, "state": "deduplicated", "memory_id": "mem", "deduplicated": True}
        self.assertTrue((await submit()).deduplicated)
        bridge.receipt = {"ok": False, "state": "forbidden", "error_code": "producer_not_enrolled", "memory_id": "fake"}
        result = await submit()
        self.assertEqual((result.state, result.error_code, result.memory_id), ("rejected", "producer_not_enrolled", ""))
        status = mb.memory_status_text(self.host)
        self.assertIn("最近写：已拒绝", status)
        self.assertIn("最近确认写入：accepted", status)
        self.host.reload(ScopedWriterDouble())
        self.assertIn("最近确认写入：无", mb.memory_status_text(self.host))

    async def test_write_timeout_is_uncertain_effect_and_is_not_retried(self):
        bridge = ScopedWriterDouble()
        self.host.reload(bridge)

        async def times_out():
            # 不靠真实墙钟：注册阶段也在同一个 deadline 里，机器一忙 10ms 的预算
            # 会先在注册上超时（producer_enrollment_timeout），这条用例就会随负载
            # 变红。让写方法自己抛 TimeoutError，走的是同一个 except 分支。
            raise asyncio.TimeoutError

        bridge.write_hook = times_out
        result = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
        self.assertEqual((result.state, result.error_code), ("timeout", "write_timeout_effect_unknown"))
        self.assertEqual(len(bridge.writes), 1)
        self.assertIn("最近确认写入：无", mb.memory_status_text(self.host))

    async def test_reload_between_enrollment_and_write_does_not_reuse_old_token(self):
        bridge = ScopedWriterDouble()
        replacement = ScopedWriterDouble()
        self.host.reload(bridge)

        async def register(producer):
            self.host.reload(replacement)
            return bridge.capability

        bridge.register_private_companion = register
        stale = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
        self.assertEqual((stale.state, stale.error_code), ("unavailable", "companion_instance_changed"))
        self.assertEqual(bridge.writes + replacement.writes, [])
        good = await mb.write_memory(self.host, SCOPE, content="x", producer=self.host.producer)
        self.assertEqual(good.state, "accepted")
        self.assertIs(replacement.writes[0]["producer_capability"], replacement.capability)

    async def test_legacy_fault_does_not_drive_scoped_status_or_vice_versa(self):
        await mb.fetch_memory_text(object(), SCOPE.session_id, SCOPE.user_id)
        legacy_error = mb.last_error()
        self.assertTrue(legacy_error)
        self.bridge.rows = [row()]
        self.assertEqual((await mb.read_memory(self.host, SCOPE)).state, "ok")
        self.assertEqual(mb.last_error(), legacy_error)
        self.assertIn("最近读：有可用记忆", mb.memory_status_text(self.host))
        self.assertNotIn(legacy_error, mb.memory_status_text(self.host))


if __name__ == "__main__":
    unittest.main()
