"""v3.0.8：state 层新增的四个辅助方法（跨角色回看 / 心流回合 / 基础设施暂挂 / 重生成留痕）。

只钉状态层自己的契约：
  · `recent_private_proactive_to` 跨角色、按时间降序、platform 过滤、脏数据不抛；
  · `flow_round` 只读（不建群记录、不 mark_dirty）、活着/过期/没记录三态；
  · `note_infra_hold` / `infra_hold` / `clear_infra_hold` 写读清与截断；
  · `note_remedy` / `last_remedy` 写读与截断。
按仓库惯例自带最小 astrbot 桩（与 tests/test_v303_flow_gates.py 同款），
tests/ 在插件里或在工作区根两种摆法都能跑。
"""

from __future__ import annotations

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
    api.logger = logging.getLogger("autonomous_social_v308_test")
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

from social.state import FLOW_ROUND_ALIVE_SECONDS, SocialState  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
OTHER_BID = "2625379556"
UID = "42"
GID = "123456789"


class StateHelpers308Test(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "state.json"
        self.state = SocialState(str(self.path), time_source=lambda: NOW)

    # ── 小工具 ──────────────────────────────────────────

    def seed_log(self, bid: str, uid: str, *entries):
        """往某个 (bid,uid) 的 proactive_log 里塞条目，返回记录本身。"""
        u = self.state.user(bid, uid)
        log = u.setdefault("proactive_log", [])
        log.extend(entries)
        return u

    def reset_dirty(self):
        self.state._dirty = False
        return self.state._gen

    # ── recent_private_proactive_to ─────────────────────

    def test_cross_role_returns_both_sorted_desc(self):
        self.seed_log(BID, UID, {"ts": NOW - 10.0, "text": "甲"})
        self.seed_log(BID, UID, {"ts": NOW - 40.0, "text": "乙"})
        self.seed_log(OTHER_BID, UID, {"ts": NOW - 5.0, "text": "丙"})
        # 另一个人的日志不该被算进来
        self.seed_log(OTHER_BID, "99", {"ts": NOW - 1.0, "text": "别人的"})

        rows = self.state.recent_private_proactive_to(UID, now=NOW, window=60.0)

        self.assertEqual(
            rows,
            [
                (NOW - 5.0, OTHER_BID, "丙"),
                (NOW - 10.0, BID, "甲"),
                (NOW - 40.0, BID, "乙"),
            ],
        )

    def test_window_filters_by_age(self):
        self.seed_log(BID, UID, {"ts": NOW - 10.0, "text": "新的"})
        self.seed_log(BID, UID, {"ts": NOW - 61.0, "text": "旧的"})
        rows = self.state.recent_private_proactive_to(UID, now=NOW, window=60.0)
        self.assertEqual([r[2] for r in rows], ["新的"])

    def test_platform_filter_keeps_matching_and_missing(self):
        self.seed_log(
            BID,
            UID,
            {"ts": NOW - 10.0, "text": "qq", "platform": "qq"},
            {"ts": NOW - 20.0, "text": "tg", "platform": "telegram"},
            {"ts": NOW - 30.0, "text": "未标注"},
            {"ts": NOW - 40.0, "text": "空串", "platform": ""},
        )
        # platform 非空：只留相同 + 缺失/空（老记录没写 platform，不能当不匹配）
        rows = self.state.recent_private_proactive_to(
            UID, platform="qq", now=NOW, window=60.0
        )
        self.assertEqual([r[2] for r in rows], ["qq", "未标注", "空串"])
        # platform 空：不过滤
        all_rows = self.state.recent_private_proactive_to(UID, now=NOW, window=60.0)
        self.assertEqual(len(all_rows), 4)

    def test_dirty_entries_never_raise(self):
        self.seed_log(
            BID,
            UID,
            "不是 dict",
            None,
            {"ts": "abc", "text": "坏 ts"},
            {"ts": None, "text": "空 ts"},
            {"ts": NOW - 1.0, "text": ""},
            {"ts": NOW - 2.0, "text": "   "},
            {"text": "没有 ts"},
            {"ts": NOW - 3.0, "text": " 好的 "},
        )
        # proactive_log 本身被写成 dict / 字符串、bot 被写成字符串、users 被写成列表
        bad = self.state.user(BID, "bad-log")
        bad["proactive_log"] = {"ts": NOW, "text": "错结构"}
        self.state.data.setdefault("bots", {})["bot-junk"] = "不是 dict"
        self.state.data["bots"]["bot-list"] = {"users": [1, 2, 3]}
        self.state.data["bots"]["bot-none"] = {"users": {"42": None}}

        rows = self.state.recent_private_proactive_to(UID, now=NOW, window=60.0)
        self.assertEqual(rows, [(NOW - 3.0, BID, "好的")])

    def test_window_zero_or_negative_returns_empty(self):
        self.seed_log(BID, UID, {"ts": NOW - 1.0, "text": "刚说过"})
        self.assertEqual(
            self.state.recent_private_proactive_to(UID, now=NOW, window=0), []
        )
        self.assertEqual(
            self.state.recent_private_proactive_to(UID, now=NOW, window=-5.0), []
        )
        # 坏 window 同样只是空列表，不抛
        self.assertEqual(
            self.state.recent_private_proactive_to(UID, now=NOW, window="x"), []
        )

    def test_empty_uid_and_no_tables_return_empty(self):
        self.assertEqual(self.state.recent_private_proactive_to("", now=NOW), [])
        self.assertEqual(self.state.recent_private_proactive_to("nobody", now=NOW), [])

    # ── flow_round ──────────────────────────────────────

    def test_flow_round_alive(self):
        self.state.note_flow_reply(
            BID, GID, NOW - 100.0, "嗯嗯", store_text=False, reply_to="阿狸"
        )
        round_ = self.state.flow_round(BID, GID)
        self.assertEqual(round_["reply_to"], "阿狸")
        self.assertAlmostEqual(round_["reply_at"], NOW - 100.0)
        self.assertAlmostEqual(round_["age"], 100.0)
        self.assertTrue(round_["alive"])

    def test_flow_round_boundary_and_expired(self):
        self.state.note_flow_reply(
            BID, GID, NOW - FLOW_ROUND_ALIVE_SECONDS, "边界", store_text=False
        )
        self.assertTrue(self.state.flow_round(BID, GID)["alive"])

        self.state.note_flow_reply(
            BID, GID, NOW - FLOW_ROUND_ALIVE_SECONDS - 0.1, "过期", store_text=False
        )
        round_ = self.state.flow_round(BID, GID)
        self.assertFalse(round_["alive"])
        # 1.8e9 量级的时间戳减完只剩 ~1e-7 的精度，卡 delta 而不是 7 位小数
        self.assertAlmostEqual(
            round_["age"], FLOW_ROUND_ALIVE_SECONDS + 0.1, delta=1e-3
        )

    def test_flow_round_without_record_is_read_only(self):
        gen = self.reset_dirty()
        round_ = self.state.flow_round(BID, GID)
        # v3.1.0: extra keys utter / reply_participating; the four old fields
        # keep their exact values and the call is still read-only.
        self.assertEqual(
            {k: round_[k] for k in ("reply_to", "reply_at", "age", "alive")},
            {"reply_to": "", "reply_at": 0.0, "age": 0.0, "alive": False},
        )
        self.assertTrue(round_["utter"]["done"])
        self.assertFalse(round_["utter"]["known"])
        self.assertFalse(round_["reply_participating"])
        bots = self.state.data.get("bots") or {}
        self.assertNotIn(GID, (bots.get(BID) or {}).get("groups") or {})
        # 只读：不标脏、不推进变更代数
        self.assertFalse(self.state._dirty)
        self.assertEqual(self.state._gen, gen)

    def test_flow_round_does_not_touch_existing_group(self):
        self.state.group(BID, GID)["last_seen"] = NOW - 5.0
        self.state.save()
        before = dict(self.state.group(BID, GID))
        self.state.flow_round(BID, GID)
        self.assertEqual(dict(self.state.group(BID, GID)), before)

    # ── infra_hold ──────────────────────────────────────

    def test_infra_hold_write_read_clear(self):
        u = self.state.user(BID, UID)
        self.assertEqual(self.state.infra_hold(u), {})

        gen = self.reset_dirty()
        self.state.note_infra_hold(u, "model_timeout", "超时 30s", now=NOW + 1.0)
        self.assertTrue(self.state._dirty)
        self.assertEqual(self.state._gen, gen + 1)
        self.assertEqual(
            u["infra_hold"],
            {"code": "model_timeout", "detail": "超时 30s", "at": NOW + 1.0},
        )
        self.assertEqual(
            self.state.infra_hold(u),
            {"code": "model_timeout", "detail": "超时 30s", "at": NOW + 1.0},
        )

        self.state.clear_infra_hold(u)
        self.assertNotIn("infra_hold", u)
        self.assertEqual(self.state.infra_hold(u), {})

    def test_infra_hold_truncates_and_tolerates_bad_input(self):
        u = self.state.user(BID, UID)
        self.state.note_infra_hold(u, "c" * 100, "d" * 500)
        self.assertEqual(len(u["infra_hold"]["code"]), 40)
        self.assertEqual(len(u["infra_hold"]["detail"]), 160)
        # now 缺省取注入时钟
        self.assertAlmostEqual(u["infra_hold"]["at"], NOW)

        u["infra_hold"] = "坏值"
        self.assertEqual(self.state.infra_hold(u), {})
        # 非 mapping / None 不炸
        self.assertEqual(self.state.infra_hold(None), {})
        self.state.note_infra_hold(None, "x")
        self.state.clear_infra_hold(None)

    def test_clear_infra_hold_without_hold_does_not_dirty(self):
        u = self.state.user(BID, UID)
        gen = self.reset_dirty()
        self.state.clear_infra_hold(u)
        self.assertFalse(self.state._dirty)
        self.assertEqual(self.state._gen, gen)

    # ── last_remedy ─────────────────────────────────────

    def test_note_remedy_write_read(self):
        u = self.state.user(BID, UID)
        self.assertEqual(self.state.last_remedy(u), {})

        gen = self.reset_dirty()
        self.state.note_remedy(
            u, attempts=2, code="empty_generation", detail="生成为空", now=NOW + 2.0
        )
        self.assertTrue(self.state._dirty)
        self.assertEqual(self.state._gen, gen + 1)
        self.assertEqual(
            self.state.last_remedy(u),
            {
                "attempts": 2,
                "code": "empty_generation",
                "detail": "生成为空",
                "at": NOW + 2.0,
            },
        )

    def test_note_remedy_truncates_and_coerces(self):
        u = self.state.user(BID, UID)
        self.state.note_remedy(u, attempts="3", code="c" * 90, detail="d" * 300, now=NOW)
        self.assertEqual(u["last_remedy"]["attempts"], 3)
        self.assertEqual(len(u["last_remedy"]["code"]), 40)
        self.assertEqual(len(u["last_remedy"]["detail"]), 120)

        self.state.note_remedy(u, attempts="坏数字", code="x", now=NOW)
        self.assertEqual(self.state.last_remedy(u)["attempts"], 0)
        # 记录被写成字符串时读回空字典，而不是抛
        u["last_remedy"] = "坏值"
        self.assertEqual(self.state.last_remedy(u), {})


if __name__ == "__main__":
    unittest.main()
