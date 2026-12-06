"""v4.3.3（M1）：主动消息「说什么」由意图层裁决。

根因：4.3.2 及以前，主动消息的类型是 9 个 `MESSAGE_TYPES` 按权重**随机抽**出来的，
权重只受好感、身体、多久没聊影响，没有任何"此刻这条成不成立"的判断。于是出现三类
自相矛盾的话：对方刚说「我先睡了」还能抽到 `check_in` 去关心；手里没有任何可核实
的来话还能抽到 `continue_topic` 去"接着刚才的话题"；凌晨三点照抽 `share_daily`。

本文件盯五件事：
1. 意图目录完整（16 条、key 唯一、needs 都在信号表里、category 只用引擎既有词汇）；
2. 证据不足的类型被否决（没由头就没有 cue_followup、没有来话就没有 continue_topic）；
3. 五道硬约束真的生效（睡意 / 在忙 / 上一条没回 / 连续重复 / 深夜 + 关系太冷）；
4. 一个都不剩时退到 warm_small 并标记 fallback，不是"随便挑一个"；
5. 开关：`intent_layer=False` 与 4.3.2 行为一致（默认关，老调用点零影响），
   而 `generate_reason` 的两种实现返回的 meta 键完全一致（下游不用改）。
"""
from __future__ import annotations

import logging
import random
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
if (_HERE.parent / "_conf_schema.json").is_file():
    PLUGIN_ROOT = _HERE.parent
else:
    PLUGIN_ROOT = _HERE.parent / "astrbot_plugin_autonomous_social"


def _install_stub() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v433_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import arbiter, intents, reasoning  # noqa: E402

NOW = 1_800_000_000.0
HOUR = 15  # 下午三点：不受深夜约束影响


def _user(**over) -> dict:
    """一个"什么都没有"的用户：没有由头、没有来话、没有日程、没有身体数据。"""
    base = {
        "last_seen": NOW - 600,
        "message_count": 40,
        "_affection": 50.0,
        "recent_msg_types": [],
        "conversation": [{"dir": "in", "text": "今天在改一个 bug", "ts": NOW - 600}],
    }
    base.update(over)
    return base


def _verdict(user: dict, hour: int = HOUR, recent=None, seed: int = 7) -> arbiter.Verdict:
    return arbiter.arbitrate(
        user, NOW, hour=hour, recent_types=recent or [], rng=random.Random(seed)
    )


def _vetoed(verdict: arbiter.Verdict) -> dict:
    return dict(verdict.vetoes)


class TestCatalog(unittest.TestCase):
    def test_sixteen_intents(self):
        self.assertEqual(len(intents.INTENTS), 16)
        self.assertEqual(len(set(intents.INTENTS)), 16)

    def test_keys_match_catalog_entries(self):
        for key, it in intents.INTENTS.items():
            self.assertEqual(key, it.key)
            self.assertTrue(it.label and it.desc and it.style_hint)
            self.assertGreater(it.weight, 0)

    def test_needs_are_known_signals(self):
        for it in intents.INTENTS.values():
            for need in it.needs:
                self.assertIn(need, intents.SIGNAL_NAMES, msg=f"{it.key} 要了不认识的信号 {need}")

    def test_category_uses_existing_vocabulary(self):
        # 闸门按 category 判 THREADS / THIN_EXEMPT，新造一个词会让它失效。
        allowed = {"cue", "continuity", "absence", "time"}
        for it in intents.INTENTS.values():
            self.assertIn(it.category, allowed, msg=it.key)

    def test_channel_intents_do_not_participate(self):
        # 问候/报备/回访/兑现/收场/亲密另有通道，不能混进"另起话题"的候选。
        for key in intents.CHANNEL_INTENTS:
            self.assertNotIn(key, intents.INTENTS)
            self.assertNotIn(key, intents.SELF_INTENTS)
        self.assertEqual(len(intents.SELF_INTENTS), len(intents.INTENTS))

    def test_fallback_is_a_real_intent(self):
        self.assertIn(intents.FALLBACK_INTENT, intents.INTENTS)

    def test_meta_shape_matches_legacy(self):
        meta = intents.INTENTS["share_thought"].as_meta()
        for key in ("category", "msg_type", "msg_type_desc", "style_hint"):
            self.assertIn(key, meta)
        self.assertEqual(meta["msg_type"], "share_thought")


class TestEvidenceVeto(unittest.TestCase):
    def test_no_cue_no_cue_followup(self):
        v = _verdict(_user())
        self.assertEqual(_vetoed(v).get("cue_followup"), "need_cue")

    def test_live_cue_keeps_cue_followup(self):
        user = _user()
        user["_brief"] = {"day": {"doing": ["在整理房间"]}}
        with mock.patch.object(reasoning, "live_cue", return_value={"topic": "面试"}):
            v = _verdict(user)
        self.assertNotIn("cue_followup", _vetoed(v))

    def test_no_conversation_no_continue_topic(self):
        v = _verdict(_user(conversation=[]))
        self.assertEqual(_vetoed(v).get("continue_topic"), "need_continuity")

    def test_schedule_needed_for_share_plan(self):
        v = _verdict(_user())
        self.assertEqual(_vetoed(v).get("share_plan"), "need_schedule")
        user = _user(_brief={"day": {"doing": ["在收拾书桌"]}})
        self.assertNotIn("share_plan", _vetoed(_verdict(user)))

    def test_body_needed_for_report_body(self):
        v = _verdict(_user())
        self.assertEqual(_vetoed(v).get("report_body"), "need_body")
        user = _user(_body={"energy": 20, "hunger": 30, "discomfort": 10})
        self.assertNotIn("report_body", _vetoed(_verdict(user)))

    def test_history_needed_for_share_memory(self):
        v = _verdict(_user())
        self.assertEqual(_vetoed(v).get("share_memory"), "need_history")

    def test_unanswered_needed_for_probe_silence(self):
        v = _verdict(_user())
        self.assertEqual(_vetoed(v).get("probe_silence"), "need_unanswered")


class TestHardConstraints(unittest.TestCase):
    def test_sleep_blocks_replying_intents(self):
        user = _user(conversation=[{"dir": "in", "text": "我先睡了", "ts": NOW - 300}])
        codes = _vetoed(_verdict(user))
        self.assertEqual(codes.get("check_in"), "asleep")
        self.assertEqual(codes.get("ask_advice"), "asleep")
        # 分享类不受影响：对方要睡了，她自己说一句不算打扰
        self.assertNotEqual(codes.get("share_thought"), "asleep")

    def test_busy_blocks_replying_intents(self):
        user = _user(conversation=[{"dir": "in", "text": "现在在忙，回头说", "ts": NOW - 300}])
        codes = _vetoed(_verdict(user))
        self.assertEqual(codes.get("ask_advice"), "busy")

    def test_unanswered_blocks_asking_again_but_not_probe(self):
        user = _user(_proactive_unanswered=True, _proactive_unanswered_hours=5.0)
        codes = _vetoed(_verdict(user))
        # 上一条还悬着，再问一遍就是催
        self.assertEqual(codes.get("check_in"), "unanswered")
        self.assertEqual(codes.get("ask_advice"), "unanswered")
        # 但"轻轻试探一下"正是为这个场景准备的
        self.assertNotEqual(codes.get("probe_silence"), "unanswered")

    def test_unanswered_window_is_bounded(self):
        # 一百小时太久了，不属于"试探一下"，属于"很久没联系"。
        user = _user(_proactive_unanswered=True, _proactive_unanswered_hours=100.0)
        self.assertEqual(_vetoed(_verdict(user)).get("probe_silence"), "need_unanswered")

    def test_consecutive_repeat_blocked(self):
        v = _verdict(_user(), recent=["share_daily", "share_thought"])
        self.assertEqual(_vetoed(v).get("share_thought"), "repeated")

    def test_deep_night_blocks_decision_intents(self):
        codes = _vetoed(_verdict(_user(_brief={"day": {"doing": ["在收拾书桌"]}}), hour=3))
        self.assertEqual(codes.get("ask_advice"), "deep_night")
        self.assertEqual(codes.get("check_in"), "deep_night")
        self.assertEqual(codes.get("share_plan"), "deep_night")

    def test_miss_you_needs_affection(self):
        cold = _user(_affection=20.0, last_seen=NOW - 86400 * 1.5)
        self.assertEqual(_vetoed(_verdict(cold)).get("miss_you"), "need_affinity")
        warm = _user(_affection=80.0, last_seen=NOW - 86400 * 1.5)
        self.assertNotIn("miss_you", _vetoed(_verdict(warm)))


class TestScoring(unittest.TestCase):
    def test_recent_appearance_depresses_score(self):
        plain = arbiter._score(
            intents.INTENTS["share_daily"], user=_user(), now=NOW,
            sig=arbiter.signals(_user(), NOW), recent_types=[],
        )
        repeated = arbiter._score(
            intents.INTENTS["share_daily"], user=_user(), now=NOW,
            sig=arbiter.signals(_user(), NOW), recent_types=["share_daily"],
        )
        self.assertAlmostEqual(repeated, plain / arbiter.ANTI_REPEAT_DIVISOR, places=4)

    def test_pick_is_always_a_catalogue_key(self):
        for seed in range(30):
            v = _verdict(_user(_brief={"day": {"doing": ["在收拾书桌"]}}), seed=seed)
            self.assertIn(v.key, intents.INTENTS)
            self.assertEqual(v.fallback, False)

    def test_deterministic_with_seed(self):
        a = _verdict(_user(), seed=1234).key
        b = _verdict(_user(), seed=1234).key
        self.assertEqual(a, b)

    def test_no_survivor_falls_back(self):
        with mock.patch.object(arbiter, "_score", return_value=0.0):
            v = _verdict(_user())
        self.assertTrue(v.fallback)
        self.assertEqual(v.key, intents.FALLBACK_INTENT)
        self.assertTrue(v.as_meta().get("intent_fallback"))

    def test_meta_records_vetoes(self):
        meta = _verdict(_user()).as_meta()
        self.assertIn("intent_veto", meta)
        self.assertTrue(any(str(x).startswith("cue_followup:") for x in meta["intent_veto"]))


class TestGenerateReasonSwitch(unittest.TestCase):
    def test_default_is_legacy_path(self):
        reason, meta = reasoning.generate_reason(_user(), NOW, HOUR)
        self.assertEqual(reason, "")
        self.assertIn(meta["msg_type"], reasoning.MESSAGE_TYPES)

    def test_intent_path_uses_catalogue(self):
        reason, meta = reasoning.generate_reason(_user(), NOW, HOUR, intent_layer=True)
        self.assertEqual(reason, "")
        self.assertIn(meta["msg_type"], intents.INTENTS)
        self.assertIn(meta["category"], {"cue", "continuity", "absence", "time"})

    def test_both_paths_share_meta_keys(self):
        _, legacy = reasoning.generate_reason(_user(), NOW, HOUR)
        _, modern = reasoning.generate_reason(_user(), NOW, HOUR, intent_layer=True)
        # 下游（闸门 / prompt / 记录）只认这几个键，两条实现必须一致
        for key in ("category", "msg_type", "msg_type_desc", "style_hint"):
            self.assertIn(key, legacy)
            self.assertIn(key, modern)

    def test_cue_carried_out_when_chosen(self):
        fake = arbiter.Verdict(
            key="cue_followup", intent=intents.INTENTS["cue_followup"]
        )
        with mock.patch.object(arbiter, "arbitrate", return_value=fake):
            with mock.patch.object(
                reasoning, "live_cue", return_value={"topic": "面试"}
            ):
                _, meta = reasoning.generate_reason(_user(), NOW, HOUR, intent_layer=True)
        self.assertEqual(meta["msg_type"], "cue_followup")
        self.assertEqual(meta["cue"], {"topic": "面试"})


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
