"""v3.0.8：私聊面的间隔拆分、字符联系权限矩阵、主动链路文本。

钉的是这一版新增的判定契约（群聊面一律不在此列）：
  · 同一角色自己的节奏沿用 private_proactive_gap_seconds；
  · 不同角色找同一个人默认 60 秒，只挡撞车、不挡不同目标；
  · 权限矩阵五档 + 冲突原文 + 精确实例优先；
  · 矩阵优先于间隔（blocked 先于「刚说过」报出来）；
  · 【主动链路】把角色/目标/规则/重写/保留/结论串起来；
  · _call_decider 老生成器（不认 repair）也能被调用。
按仓库惯例自带最小 astrbot 桩（与 tests/test_v308_state_helpers.py 同款）。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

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
    api.logger = logging.getLogger("autonomous_social_v308_private_test")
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
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
OTHER_BID = "2625379556"
PLACEHOLDER = "default"
UID = "3881756548"
UMO = f"qq-main:FriendMessage:{UID}"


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


def _seed_user(eng: SocialEngine, bid: str = BID, uid: str = UID, umo: str = UMO) -> dict:
    row = eng.state.user(bid, uid)
    row["umo"] = umo
    row["name"] = "小七"
    return row


def _seed_sent(eng: SocialEngine, bid: str, uid: str, ts: float, text: str = "在忙吗") -> None:
    row = _seed_user(eng, bid, uid)
    row.setdefault("proactive_log", []).append({"ts": ts, "text": text})


class PrivateGapSplitTest(unittest.TestCase):
    """私聊面按「目标 + 角色」拆开：别人发过不该让另一个目标一起闭嘴。"""

    def test_same_role_gap_still_applies_within_window(self):
        eng = _engine(private_proactive_gap_seconds=120)
        eng.state.bot(BID)["last_global_send"] = NOW - 30.0
        code, text = eng._private_proactive_gate(NOW, bid=BID, uid=UID)
        self.assertEqual(code, "private_same_role_gap")
        self.assertIn("私聊角色最小间隔 120 秒", text)

    def test_same_role_gap_zero_disables(self):
        eng = _engine(private_proactive_gap_seconds=0, private_same_target_gap_seconds=0)
        eng.state.bot(BID)["last_global_send"] = NOW - 1.0
        self.assertEqual(eng._private_proactive_gate(NOW, bid=BID, uid=UID), ("", ""))

    def test_other_role_same_target_within_sixty_seconds_blocks(self):
        eng = _engine(private_proactive_gap_seconds=0, private_same_target_gap_seconds=60)
        _seed_sent(eng, OTHER_BID, UID, NOW - 10.0)
        code, text = eng._private_proactive_gate(NOW, bid=BID, uid=UID)
        self.assertEqual(code, "private_same_target_gap")
        self.assertIn("不同角色找同一个人最小间隔 60 秒", text)

    def test_other_role_same_target_after_window_passes(self):
        eng = _engine(private_proactive_gap_seconds=0, private_same_target_gap_seconds=60)
        _seed_sent(eng, OTHER_BID, UID, NOW - 61.0)
        self.assertEqual(eng._private_proactive_gate(NOW, bid=BID, uid=UID), ("", ""))

    def test_other_role_other_target_never_blocks(self):
        eng = _engine(private_proactive_gap_seconds=120, private_same_target_gap_seconds=60)
        _seed_sent(eng, OTHER_BID, "99", NOW - 5.0)
        self.assertEqual(eng._private_proactive_gate(NOW, bid=BID, uid=UID), ("", ""))

    def test_placeholder_account_is_not_a_role(self):
        eng = _engine(private_proactive_gap_seconds=0, private_same_target_gap_seconds=60)
        _seed_sent(eng, PLACEHOLDER, UID, NOW - 5.0)
        self.assertEqual(eng._private_proactive_gate(NOW, bid=BID, uid=UID), ("", ""))

    def test_own_role_log_is_not_cross_role(self):
        eng = _engine(private_proactive_gap_seconds=0, private_same_target_gap_seconds=60)
        _seed_sent(eng, BID, UID, NOW - 5.0)
        self.assertEqual(eng._private_proactive_gate(NOW, bid=BID, uid=UID), ("", ""))

    def test_legacy_wrapper_keeps_returning_text(self):
        eng = _engine(private_proactive_gap_seconds=120)
        eng.state.bot(BID)["last_global_send"] = NOW - 5.0
        self.assertIn("私聊角色最小间隔", eng._global_proactive_block(NOW, bid=BID, uid=UID))


class CarePolicyGateTest(unittest.TestCase):
    """allowed / preferred / reply_only / blocked / quiet + 冲突 + 精确实例优先。"""

    def _gate(self, rules, *, umo: str = UMO, bid: str = BID, uid: str = UID, persona: str = ""):
        eng = _engine(care_policy=list(rules))
        u = _seed_user(eng, bid, uid, umo)
        if persona:
            u["__persona_id"] = persona
        return eng._care_policy_gate(bid, uid, u)

    def test_empty_policy_passes(self):
        self.assertEqual(self._gate([]), ("", ""))

    def test_allowed_and_preferred_pass(self):
        self.assertEqual(self._gate([f"bot:{BID}:{UID}=allowed"]), ("", ""))
        self.assertEqual(self._gate([f"bot:{BID}:{UID}=preferred"]), ("", ""))

    def test_reply_only_blocks_proactive_with_rule_text(self):
        code, text = self._gate([f"persona:nali:{UID}=reply_only"], persona="nali")
        self.assertEqual(code, "care_policy_reply_only")
        self.assertIn("只回话、不主动", text)
        self.assertIn(f"persona:nali:{UID}=reply_only", text)

    def test_blocked_and_quiet_have_distinct_codes(self):
        self.assertEqual(self._gate([f"{BID}:{UID}=blocked"])[0], "care_policy_blocked")
        self.assertEqual(self._gate([f"{BID}:{UID}=quiet"])[0], "care_policy_quiet")

    def test_conflict_reports_both_rules(self):
        code, text = self._gate([f"bot:{BID}:{UID}=allowed", f"bot:{BID}:{UID}=blocked"])
        self.assertEqual(code, "care_policy_conflict")
        self.assertIn(f"bot:{BID}:{UID}=allowed", text)
        self.assertIn(f"bot:{BID}:{UID}=blocked", text)

    def test_exact_instance_beats_generic_account_rule(self):
        rules = [f"bot:{BID}:{UID}=blocked", f"bot:{BID}:qq-main:{UID}=preferred"]
        self.assertEqual(self._gate(rules, umo="qq-main:FriendMessage:" + UID), ("", ""))
        # 另一个实例没有精确规则，落回通用账号规则
        self.assertEqual(
            self._gate(rules, umo="qq-b:FriendMessage:" + UID)[0], "care_policy_blocked"
        )

    def test_policy_precedes_gap_in_private_gate(self):
        eng = _engine(private_proactive_gap_seconds=120, care_policy=[f"{BID}:{UID}=blocked"])
        u = _seed_user(eng)
        eng.state.bot(BID)["last_global_send"] = NOW - 5.0
        code, _text = eng._private_proactive_gate(NOW, bid=BID, uid=UID, u=u)
        self.assertEqual(code, "care_policy_blocked")


class OutreachChainTextTest(unittest.TestCase):
    """状态页/预览里那段【主动链路】必须能看出「谁找谁、按哪条规矩、为什么没发」。"""

    def test_chain_lists_role_target_policy_and_gaps(self):
        eng = _engine(
            private_proactive_gap_seconds=120,
            private_same_target_gap_seconds=60,
            care_policy=[f"bot:{BID}:{UID}=reply_only"],
        )
        u = _seed_user(eng)
        eng.state.note_remedy(u, attempts=2, code="verify_rejected", detail="后续段验收不过", now=NOW - 5.0)
        text = eng._outreach_chain_text(BID, UID, NOW, "权限矩阵：只回话、不主动")
        self.assertIn("【主动链路】", text)
        self.assertIn(f"- 目标：{UID}", text)
        self.assertIn("权限矩阵：", text)
        self.assertIn("reply_only", text)
        self.assertIn("这个角色自己的节奏 120 秒", text)
        self.assertIn("不同角色找同一个人 60 秒", text)
        self.assertIn("本轮被拦后重写：没有（上一轮重写过 2 次", text)
        self.assertIn("verify_rejected", text)
        self.assertIn("基础设施保留：0 个候选", text)
        self.assertIn("权限矩阵：只回话、不主动", text)

    def test_chain_reports_infra_hold_as_priority_refill(self):
        eng = _engine()
        u = _seed_user(eng)
        eng.state.note_infra_hold(u, "llm_unavailable", "LLM 不可用（2 条 provider 调用失败）", now=NOW - 30.0)
        text = eng._outreach_chain_text(BID, UID, NOW, "没有已知拦截原因")
        self.assertIn("就是这条：llm_unavailable", text)
        self.assertIn("下一轮优先补", text)

    def test_why_not_sending_speaks_infra_hold_first(self):
        eng = _engine()
        u = _seed_user(eng)
        eng.state.note_infra_hold(u, "llm_unavailable", "provider 熔断", now=NOW - 30.0)
        why = eng._why_not_sending(BID, UID, NOW)
        self.assertIn("上一轮不是她的判断：llm_unavailable", why)
        self.assertIn("这一轮排在候选最前面优先补", why)

    def test_why_not_sending_is_quiet_without_hold(self):
        eng = _engine()
        _seed_user(eng)
        why = eng._why_not_sending(BID, UID, NOW)
        self.assertNotIn("上一轮不是她的判断", why)


class GateReasonPrecedenceTest(unittest.TestCase):
    """gate_reason 先把权限矩阵说清，再谈特别关心/作息那套放宽。"""

    def test_care_policy_answer_wins_over_rhythm_reasons(self):
        eng = _engine(care_policy=[f"{BID}:{UID}=blocked"])
        u = _seed_user(eng)
        why = eng.gate_reason(BID, UID, u, NOW)
        self.assertIn("权限矩阵", why)
        self.assertIn("不许主动", why)


class DeciderRepairTest(unittest.TestCase):
    """_call_decider：老生成器不认 repair 时也照常工作，新生成器拿到 repair。"""

    def test_old_decider_without_repair_kwarg_still_called(self):
        eng = _engine()
        seen = {}

        async def decider(a, b):  # 老签名：不接受 repair
            seen["args"] = (a, b)
            return "ok"

        out = asyncio.run(eng._call_decider(decider, 1, 2, repair={"code": "too_long"}))
        self.assertEqual(out, "ok")
        self.assertEqual(seen["args"], (1, 2))

    def test_new_decider_receives_repair(self):
        eng = _engine()
        seen = {}

        async def decider(*args, repair=None, **kwargs):
            seen["repair"] = repair
            return "ok"

        asyncio.run(eng._call_decider(decider, 1, repair={"code": "evidence_missing"}))
        self.assertEqual(seen["repair"], {"code": "evidence_missing"})

    def test_no_repair_means_plain_call(self):
        eng = _engine()
        seen = {}

        async def decider(*args, **kwargs):
            seen["kwargs"] = kwargs
            return "ok"

        asyncio.run(eng._call_decider(decider, 1, foo="bar"))
        self.assertEqual(seen["kwargs"], {"foo": "bar"})


if __name__ == "__main__":
    unittest.main()

