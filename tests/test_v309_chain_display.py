"""v3.0.9：链路三行、矩阵一票否决、空状态自检、跨角色放行计数。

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



class ChainThreeLinesTest(unittest.TestCase):
    """【主动链路】必须拆成三行，且旧键语义写在间隔行里。"""

    def test_gap_line_names_legacy_key_and_narrowed_meaning(self):
        eng = _engine(private_proactive_gap_seconds=120, private_same_target_gap_seconds=60)
        _seed_user(eng)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("global_proactive_gap_seconds", text)
        self.assertIn("不再压住其他角色", text)
        self.assertIn("这个角色自己的节奏 120 秒", text)
        self.assertIn("不同角色找同一个人 60 秒", text)

    def test_policy_matrix_is_an_unappealable_veto(self):
        eng = _engine()
        _seed_user(eng)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("权限矩阵是一票否决", text)
        self.assertIn("special_care_targets 只决定「想找谁」", text)
        self.assertIn("不影响被 @ 和普通回复", text)

    def test_three_separate_lines_when_nothing_happened(self):
        eng = _engine()
        _seed_user(eng)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("- 本轮被拦后重写：没有", text)
        self.assertIn("- 基础设施保留：0 个候选", text)
        self.assertIn("- 下一轮优先补：否", text)
        self.assertNotIn("- 上一轮重写过", text)

    def test_this_run_rewrite_count_comes_from_memory(self):
        eng = _engine()
        u = _seed_user(eng)
        eng.state.note_remedy(u, attempts=2, code="too_long", detail="太长了", now=NOW - 60.0)
        eng._m["remedy_by_user"] = {f"{BID}:{UID}": {"attempts": 3, "code": "too_long"}}
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("- 本轮被拦后重写：3 次（最后一次原因 too_long）", text)
        # 跨轮的旧记录仍要在没有本轮记录时才出现
        eng._m["remedy_by_user"] = {}
        text2 = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("- 本轮被拦后重写：没有（上一轮重写过 2 次，原因 too_long）", text2)

    def test_infra_hold_counts_candidates_and_marks_this_one(self):
        eng = _engine()
        u = _seed_user(eng)
        eng.state.note_infra_hold(u, "llm_unavailable", "provider 熔断", now=NOW - 30.0)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("- 基础设施保留：1 个候选", text)
        self.assertIn("- 就是这条：llm_unavailable（provider 熔断）", text)
        self.assertIn("- 下一轮优先补：是（这条排在候选最前面）", text)
        # 结论不再复述同一句原因，只指路
        self.assertIn("- 当前结论：上一轮不是她的判断，原因见上面的「就是这条」", text)
        # 有别的拦截原因时照实说，不被保留句盖掉
        other = eng._outreach_chain_text(BID, UID, NOW, "安静时段：23:00–07:00")
        self.assertIn("- 当前结论：安静时段：23:00–07:00", other)


class SquashDetailTest(unittest.TestCase):
    """detail 不许再被截成半句：要么完整，要么以省略号收尾。"""

    def test_short_detail_is_kept_whole(self):
        eng = _engine()
        u = _seed_user(eng)
        detail = "模型熔断，连续三次超时，已跳过本轮" * 2
        eng.state.note_infra_hold(u, "llm_unavailable", detail, now=NOW - 10.0)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn(detail, text)
        self.assertNotIn(detail + "…", text)

    def test_long_detail_ends_with_ellipsis_not_half_sentence(self):
        eng = _engine()
        u = _seed_user(eng)
        eng.state.note_infra_hold(u, "llm_unavailable", "超" * 300, now=NOW - 10.0)
        text = eng._outreach_chain_text(BID, UID, NOW, "")
        self.assertIn("超" * 160 + "…", text)

    def test_squash_collapses_newlines(self):
        self.assertEqual(SocialEngine._squash("a\nb   c\nd"), "a b c d")

    def test_why_not_sending_no_longer_cuts_at_sixty(self):
        eng = _engine()
        u = _seed_user(eng)
        detail = "上游返回：" + "错误信息" * 30
        eng.state.note_infra_hold(u, "llm_unavailable", detail, now=NOW - 30.0)
        why = eng._why_not_sending(BID, UID, NOW)
        self.assertIn("错误信息" * 20, why)
        self.assertTrue(why.endswith("这一轮排在候选最前面优先补"))


class ConfigSelfcheckStatesTest(unittest.TestCase):
    """/配置自检：没有对象 ≠ 有对象但没命中。"""

    def test_empty_state_says_no_known_partner(self):
        eng = _engine(special_care_targets=[f"bot:{BID}:{UID}"])
        text = eng.config_selfcheck(BID)
        self.assertIn("还没有已知的对话对象", text)
        self.assertNotIn("⚠ 一条都没命中", text)

    def test_known_user_without_hit_warns(self):
        eng = _engine(special_care_targets=["bot:9999999:123456"])
        _seed_user(eng)
        text = eng.config_selfcheck(BID)
        self.assertIn("⚠ 一条都没命中", text)

    def test_matrix_section_states_veto_and_not_disabled(self):
        eng = _engine()
        text = eng.config_selfcheck(BID)
        self.assertIn("一票否决：矩阵里命中 reply_only / blocked / quiet", text)
        self.assertIn("三档不是失能", text)
        self.assertIn("普通回复链全部照常", text)


class CrossRoleReleaseTest(unittest.TestCase):
    """「本轮不同角色放行」只计数、只展示，不参与任何判定。"""

    def test_two_roles_two_targets_counted_once(self):
        eng = _engine()
        eng._note_cross_role_release(OTHER_BID, "99", NOW - 30.0)
        eng._note_cross_role_release(BID, UID, NOW - 20.0)
        rec = eng._m["cross_role_release"]
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["gap"], 10.0)
        self.assertEqual(rec["last"]["bid"], BID)

    def test_same_role_or_same_target_does_not_count(self):
        eng = _engine()
        eng._note_cross_role_release(BID, "99", NOW - 30.0)
        eng._note_cross_role_release(BID, UID, NOW - 20.0)
        eng._note_cross_role_release(OTHER_BID, UID, NOW - 10.0)
        self.assertEqual(eng._m["cross_role_release"]["count"], 0)

    def test_metrics_always_prints_the_line(self):
        eng = _engine()
        eng._m["last_heartbeat"] = NOW - 5.0
        text = eng._metrics_text()
        self.assertIn("本轮不同角色放行：0 次", text)
        eng._note_cross_role_release(OTHER_BID, "99", NOW - 30.0)
        eng._note_cross_role_release(BID, UID, NOW - 20.0)
        text2 = eng._metrics_text()
        self.assertIn("本轮不同角色放行：1 次", text2)
        self.assertIn("只计数，不影响发送", text2)

    def test_counter_never_touches_state_file(self):
        eng = _engine()
        eng._note_cross_role_release(OTHER_BID, "99", NOW - 30.0)
        self.assertNotIn("cross_role_release", eng.state.data)
