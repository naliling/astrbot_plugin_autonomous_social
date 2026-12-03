"""v3.0.2：群聊主动按角色绑定、错峰独立成面、拦截可解释。

背景（线上 2.2.61 的两个真实现象）：

* 群聊主动入口只有 self.log，没有一条进 _gate_counts / _gate_trace，于是状态页
  「今天被拦 353 次」全是私聊口径；群里一整天没动静时，分不清是绑错角色、
  被跨 bot 间隔挡住、还是生成失败。
* 群主动借用了私聊面的 global_proactive_gap_seconds：刚跟人私聊过，群里的话
  也会被压下去，而这层压制在面板上完全不可见。

这个文件钉住：group_targets 的解析与归属（空表 = 老行为、精确实例优先、冲突
两侧都不发）、group_proactive_gap_seconds 只管群聊、群侧拦截单独记账、
/群社交状态 能念出绑定/错峰/上次没发出去、/触发群发言 走真实链路且不放过闸门。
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
    api.logger = logging.getLogger("autonomous_social_v302_test")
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
UMO = f"qq-main:GroupMessage:{GID}"


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _engine(clock: _Clock | None = None, **cfg) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    clock = clock or _Clock()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=clock,
    )
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _run(coro):
    return asyncio.run(coro)


class GroupRouteTest(unittest.TestCase):
    """group_targets 的解析与归属：任何一条判错都会「绑了 A 却让 B 开口」。"""

    def _route(self, raw, *, bid=BID, persona_id="", instance="qq-main", gid=GID):
        return identity.group_route(
            raw, bid=bid, persona_id=persona_id, instance=instance, gid=gid
        )

    def test_empty_list_keeps_every_group_open(self):
        """升级后 group_targets 是空表，群聊必须和以前一模一样，谁都能主动。"""
        self.assertEqual(self._route([]), "open")
        self.assertEqual(self._route(None), "open")
        self.assertEqual(self._route(["   "]), "open")

    def test_plain_bot_binding_only_lets_that_bot_open(self):
        raw = [f"{BID}:{GID}"]
        self.assertEqual(self._route(raw), "owner")
        self.assertEqual(self._route(raw, bid=OTHER_BID), "other")

    def test_persona_binding_follows_persona_not_bot(self):
        raw = [f"persona:evening:{GID}"]
        self.assertEqual(self._route(raw, persona_id="evening"), "owner")
        self.assertEqual(self._route(raw, persona_id="morning"), "other")

    def test_group_without_any_rule_is_unbound(self):
        """配了绑定但没提这个群：不能因为「表非空」就当成允许。"""
        self.assertEqual(self._route([f"{BID}:999"], gid=GID), "unbound")

    def test_two_roles_claiming_one_group_conflict(self):
        raw = [f"{BID}:{GID}", f"{OTHER_BID}:{GID}"]
        # 冲突对**双方**都是 conflict：谁都不能把「有别人也绑了」判成自己的。
        self.assertEqual(self._route(raw), "conflict")
        self.assertEqual(self._route(raw, bid=OTHER_BID), "conflict")

    def test_duplicate_lines_are_deduped_not_conflict(self):
        raw = [f"{BID}:{GID}", f"{BID}:{GID}"]
        self.assertEqual(self._route(raw), "owner")

    def test_exact_instance_beats_generic_rule(self):
        raw = [f"bot:{BID}:qq-main:{GID}", f"bot:{OTHER_BID}:{GID}"]
        self.assertEqual(self._route(raw), "owner")
        # 换个实例就落到通用条目上：这时归属是另一个角色。
        self.assertEqual(self._route(raw, instance="napcat"), "other")

    def test_instance_specific_rule_does_not_leak_to_other_instances(self):
        raw = [f"bot:{OTHER_BID}:qq-main:{GID}"]
        self.assertEqual(self._route(raw, instance="napcat"), "unbound")

    def test_placeholder_accounts_are_ignored(self):
        """default / 10000001 / unknown_selfid 是占位账号，不能当作绑定。"""
        for placeholder in ("default", "10000001", "unknown_selfid"):
            self.assertEqual(self._route([f"bot:{placeholder}:{GID}"]), "open")


class GroupGapTest(unittest.TestCase):
    """群聊错峰必须是群聊自己的口径，默认 0 不限制。"""

    def test_default_gap_does_not_block(self):
        eng = _engine()
        self.assertEqual(eng.cfg.group_proactive_gap_seconds, 0)
        eng.state.note_group_send(BID, NOW, "2027-01-15")
        self.assertEqual(eng._group_proactive_gap_block(NOW + 5, BID), "")

    def test_gap_blocks_within_window_and_releases_after(self):
        eng = _engine(group_proactive_gap_seconds=600)
        eng.state.note_group_send(BID, NOW, "2027-01-15")
        self.assertEqual(eng.state.last_group_proactive(BID), NOW)
        why = eng._group_proactive_gap_block(NOW + 60, BID)
        self.assertIn("group_proactive_gap_seconds=600", why)
        self.assertIn("60 秒前", why)
        self.assertEqual(eng._group_proactive_gap_block(NOW + 601, BID), "")

    def test_gap_is_per_role(self):
        eng = _engine(group_proactive_gap_seconds=600)
        eng.state.note_group_send(BID, NOW, "2027-01-15")
        self.assertEqual(eng._group_proactive_gap_block(NOW + 60, OTHER_BID), "")


class GroupBindingBlockTest(unittest.TestCase):
    """_group_binding_block 把归属结论翻成人话，供状态页和手动触发回显。"""

    def _engine_with_group(self, **cfg) -> SocialEngine:
        eng = _engine(**cfg)
        eng.context = object()
        eng.state.group(BID, GID)["umo"] = UMO
        return eng

    def _bind(self, eng, bid=BID, gid=GID) -> str:
        async def _persona(*_a, **_k):
            return "evening"

        with mock.patch("social.engine.resolve_persona_id", _persona):
            return _run(eng._group_binding_block(bid, gid))

    def test_no_config_never_blocks(self):
        eng = self._engine_with_group()
        self.assertEqual(self._bind(eng), "")

    def test_owner_and_other_and_unbound(self):
        eng = self._engine_with_group(group_targets=[f"bot:{BID}:{GID}"])
        self.assertEqual(self._bind(eng), "")
        self.assertIn("绑定给了别的角色", self._bind(eng, bid=OTHER_BID))
        self.assertIn("不在 group_targets 里", self._bind(eng, gid="987654321"))

    def test_conflict_explains_itself(self):
        eng = self._engine_with_group(
            group_targets=[f"bot:{BID}:{GID}", f"bot:{OTHER_BID}:{GID}"]
        )
        self.assertIn("冲突", self._bind(eng))


class GroupGateRecordingTest(unittest.TestCase):
    """群侧拦截要单独记账：私聊面板不能被群聊的拦截数污染，反之亦然。"""

    def test_group_gate_block_returns_false_and_remembers_reason(self):
        eng = _engine()
        eng.state.group(BID, GID)
        ok = _group_gate_block(
            eng, "group_binding", "群 123 绑定给了别的角色",
            bid=BID, gid=GID, mode="icebreak",
        )
        self.assertFalse(ok, "群闸门记账不能改变返回值")
        self.assertEqual(eng._gate_counts.get("group.binding"), 1)
        row = eng.state.last_group_block(BID, GID)
        self.assertEqual(row.get("code"), "group.binding")
        self.assertEqual(row.get("mode"), "icebreak")
        self.assertEqual(row.get("at"), NOW)
        self.assertIn("绑定给了别的角色", row.get("text"))

    def test_group_counts_are_separate_from_private_counts(self):
        eng = _engine()
        eng.state.group(BID, GID)
        eng._record_gate("quiet_hours", "安静时段")
        _group_gate_block(eng, "group_proactive_gap", "刚说过", bid=BID, gid=GID)
        rep = eng.gate_report()
        self.assertEqual(rep["total_today"], 2)
        self.assertEqual(rep["total_today_group"], 1)
        self.assertEqual(rep["counts_today_group"], {"group.proactive_gap": 1})
        self.assertEqual([code for code, _n in rep["top_group"]], ["group.proactive_gap"])

    def test_recording_failure_never_raises(self):
        """记账是观测，不能把「本来该安静」变成异常。"""
        broken = SimpleNamespace(state=None, _time=None)
        self.assertFalse(_group_gate_block(broken, "group_binding", "原因"))


class GroupStatusTextTest(unittest.TestCase):
    """状态页要能回答「为什么这个群一直没动静」。"""

    def test_default_view_says_binding_unset_and_gap_unlimited(self):
        eng = _engine()
        eng.state.group(BID, GID)["umo"] = UMO
        text = eng.group_status_text()
        self.assertIn("角色绑定：未配置", text)
        self.assertIn("group_targets", text)
        self.assertIn("错峰：本角色跨群 不限", text)
        self.assertIn("global_proactive_gap_seconds", text)
        self.assertIn("今天群主动 0（不限）", text)
        self.assertIn("还没开过口", text)
        self.assertIn("今天群聊侧还没有被拦下过", text)

    def test_configured_view_and_block_trace(self):
        eng = _engine(group_proactive_gap_seconds=900, group_daily_total_cap=3)
        eng.state.group(BID, GID)["umo"] = UMO
        eng.cfg.group_targets = [f"bot:{BID}:{GID}"]
        eng.state.note_group_send(BID, NOW, eng._moment_of(BID, NOW).strftime("%Y-%m-%d"))
        _group_gate_block(
            eng, "group_binding", "群 123 绑定给了别的角色",
            bid=BID, gid=GID, mode="icebreak", now=NOW,
        )
        text = eng.group_status_text()
        self.assertIn("角色绑定：已配置 1 条", text)
        self.assertIn("错峰：本角色跨群 900 秒", text)
        self.assertIn("今天群主动 1/3", text)
        self.assertIn("本角色上次在群里开口", text)
        self.assertIn("上次没发出去", text)
        self.assertIn("今天群聊侧被拦 1 次", text)
        # 排行保留完整原因码，用户要能直接拿去对照日志。
        self.assertIn("（group.binding×1）", text)


class TriggerGroupOnceTest(unittest.TestCase):
    """/触发群发言 只绕过「时机」，不绕过任何闸门，也不伪造用户消息。"""

    def _engine_with_group(self, **cfg) -> SocialEngine:
        eng = _engine(**cfg)
        eng.state.group(BID, GID)["umo"] = UMO
        return eng

    def test_group_chat_off_reports_switch(self):
        eng = self._engine_with_group(allow_group_chat=False)
        self.assertIn("群聊主动总开关关着", _run(eng.trigger_group_once(BID, GID)))

    def test_unknown_group_is_not_created_out_of_thin_air(self):
        eng = _engine()
        out = _run(eng.trigger_group_once(BID, "555555"))
        self.assertIn("还没在群 555555 见过有人说话", out)
        self.assertEqual(eng.state.group(BID, "555555").get("umo", ""), "")

    def test_icebreak_success_is_reported_as_real_path(self):
        eng = self._engine_with_group()

        async def _ok(*_a, **_k):
            return True

        eng._icebreak = _ok
        out = _run(eng.trigger_group_once(BID, GID))
        self.assertIn("已在本群按真实主动链路发出", out)

    def test_failure_reports_recorded_reason_and_code(self):
        eng = self._engine_with_group()

        async def _fail(bid, gid, g, now, *, mode="icebreak"):
            _group_gate_block(
                eng, "group_binding", "群 123 绑定给了别的角色",
                bid=bid, gid=gid, mode=mode, now=now,
            )
            return False

        eng._icebreak = _fail
        out = _run(eng.trigger_group_once(BID, GID))
        self.assertIn("没发出去", out)
        self.assertIn("绑定给了别的角色", out)
        self.assertIn("group.binding", out)

    def test_daily_cap_is_still_enforced(self):
        eng = self._engine_with_group(group_daily_total_cap=1)
        day = eng._moment_of(BID, NOW).strftime("%Y-%m-%d")
        eng.state.note_group_send(BID, NOW, day)
        out = _run(eng.trigger_group_once(BID, GID))
        self.assertIn("group_daily_total_cap=1", out)

    def test_blocked_group_is_still_enforced(self):
        eng = self._engine_with_group()
        eng.state.block_group(BID, GID, NOW + 600, "发送失败退避")
        out = _run(eng.trigger_group_once(BID, GID))
        self.assertIn("这个群还在冷却", out)
        self.assertIn("发送失败退避", out)


class PreviewFailureTextTest(unittest.TestCase):
    """预览空结果时必须说出卡在哪，不能只留一个空冒号。"""

    def test_part_too_long_detail_is_surfaced(self):
        eng = _engine()
        eng.generator = SimpleNamespace(
            generation_issue=lambda: {
                "stage": "output",
                "code": "part_too_long",
                "detail": "第 1 段有 61 个字符，超过长度上限 50",
            }
        )
        text = eng._preview_failure_text()
        self.assertIn("第 1 段有 61 个字符", text)
        self.assertIn("输出被本地规则拒掉", text)
        self.assertIn("part_too_long", text)

    def test_provider_stage_is_surfaced(self):
        eng = _engine()
        eng.generator = SimpleNamespace(
            generation_issue=lambda: {
                "stage": "provider",
                "code": "all_circuits_open",
                "detail": "strict 指定的模型都在熔断中",
            }
        )
        text = eng._preview_failure_text()
        self.assertIn("模型通道", text)
        self.assertIn("all_circuits_open", text)

    def test_without_issue_gives_honest_fallback(self):
        eng = _engine()
        eng.generator = SimpleNamespace(generation_issue=lambda: None)
        text = eng._preview_failure_text()
        self.assertIn("没有留下失败码", text)

    def test_broken_generator_does_not_raise(self):
        eng = _engine()

        def _boom():
            raise RuntimeError("生成器坏了")

        eng.generator = SimpleNamespace(generation_issue=_boom)
        self.assertIn("没有留下失败码", eng._preview_failure_text())


if __name__ == "__main__":
    unittest.main()
