"""v4.1.0：内部冲动层、日程报备、生人档软化、场景降频。

报告（ASC×Core_v4.0.1功能问题与强制优化报告）里三条功能缺口：

1. 没有内部冲动：所有主动消息都必须挂一件具体的事，日程平淡的人永远不开口。
   现在有 sudden_share / miss_you / boredom / want_attention 四类，每天 1~2 次配额、
   两次之间 180 分钟冷却；配额用完或冷却中就不产。
2. 关系只做准入：TIER_LOW 原来直接一票否决（自述整类不产）。现在改成
   35% 的确定性抽样——生人也会偶尔说一句自己的事，但不是每次都说。
3. 她在场景里还在发闲聊：Core 早就把 in_scene 算好了，这边从没读过。
   现在按 user 条目上的 ccb 字段本地判定，场景里闲聊降权、冲动层闭嘴，
   但报备/承诺/问候照发（只降权，不是闸门）。

这些测试只钉住"规则本身"，不依赖 AstrBot 运行时。
"""
import logging
import sys
import types
from pathlib import Path

# ─── 路径与最小 astrbot 桩（与其它测试同款，幂等） ───
_HERE = Path(__file__).resolve().parent
if (_HERE.parent / "_conf_schema.json").is_file():
    PLUGIN_ROOT = _HERE.parent
else:
    PLUGIN_ROOT = _HERE.parent / "astrbot_plugin_autonomous_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v410_impulse_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

import types
import unittest

from social import anchors, impulse, reasoning
from social.engine import SocialEngine

NOW = 1_700_000_000.0
HOUR = 3600.0


def _cfg(**kw):
    base = dict(
        impulse_enabled=True,
        impulse_daily_max=2,
        impulse_cooldown_minutes=180,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


class ImpulseQuotaTest(unittest.TestCase):
    def test_fresh_user_has_full_quota(self):
        self.assertEqual(impulse.quota_left(_cfg(), {}, NOW), 2)

    def test_used_today_is_counted(self):
        u = {"impulse_day": impulse._day_key(NOW), "impulse_used": 1}
        self.assertEqual(impulse.quota_left(_cfg(), u, NOW), 1)

    def test_quota_resets_next_day(self):
        u = {"impulse_day": "2000-01-01", "impulse_used": 2}
        self.assertEqual(impulse.quota_left(_cfg(), u, NOW), 2)

    def test_disabled_means_zero(self):
        self.assertEqual(impulse.quota_left(_cfg(impulse_enabled=False), {}, NOW), 0)

    def test_zero_max_means_zero(self):
        self.assertEqual(impulse.quota_left(_cfg(impulse_daily_max=0), {}, NOW), 0)

    def test_note_used_marks_day_and_time(self):
        u = {}
        impulse.note_used(u, NOW)
        self.assertEqual(u["impulse_used"], 1)
        self.assertEqual(u["impulse_day"], impulse._day_key(NOW))
        self.assertEqual(u["impulse_last_at"], NOW)

    def test_note_used_resets_across_days(self):
        u = {"impulse_day": "2000-01-01", "impulse_used": 2}
        impulse.note_used(u, NOW)
        self.assertEqual(u["impulse_used"], 1)


class ImpulseCooldownTest(unittest.TestCase):
    def test_right_after_use_is_blocked(self):
        u = {"impulse_last_at": NOW - 60.0}
        self.assertGreater(impulse.cooldown_left(_cfg(), u, NOW), 0)

    def test_after_window_is_free(self):
        u = {"impulse_last_at": NOW - 181 * 60.0}
        self.assertEqual(impulse.cooldown_left(_cfg(), u, NOW), 0)

    def test_pick_returns_none_during_cooldown(self):
        quota = {"impulse_last_at": NOW - 30.0}
        self.assertIsNone(
            impulse.pick(_cfg(), quota, {}, NOW, tier=anchors.TIER_MID, hour=15)
        )

    def test_pick_returns_none_when_quota_spent(self):
        quota = {"impulse_day": impulse._day_key(NOW), "impulse_used": 2}
        self.assertIsNone(
            impulse.pick(_cfg(), quota, {}, NOW, tier=anchors.TIER_MID, hour=15)
        )

    def test_one_person_spending_the_day_blocks_another(self):
        """额度是她的，不是某个 TA 的：一个人用掉两次，别人也没了。"""
        quota = {}
        impulse.note_used(quota, NOW)
        impulse.note_used(quota, NOW)
        self.assertEqual(impulse.quota_left(_cfg(), quota, NOW), 0)
        self.assertIsNone(
            impulse.pick(
                _cfg(), quota, {"no_reply_streak": 3}, NOW,
                tier=anchors.TIER_MID, hour=15,
            )
        )

    def test_day_boundary_uses_her_timezone_not_the_host(self):
        """同一份 now，UTC+8 已经是第二天、UTC-5 还是前一天：日界跟着她走。"""
        self.assertEqual(impulse._day_key(NOW, 480), "2023-11-15")
        self.assertEqual(impulse._day_key(NOW, -300), "2023-11-14")
        spent_yesterday_for_her = {"impulse_day": "2023-11-14", "impulse_used": 2}
        self.assertEqual(
            impulse.quota_left(_cfg(), spent_yesterday_for_her, NOW, 480), 2
        )
        self.assertEqual(
            impulse.quota_left(_cfg(), spent_yesterday_for_her, NOW, -300), 0
        )


class ImpulseKindGateTest(unittest.TestCase):
    def _kinds(self, u, **kw):
        return set(impulse.candidates(u, NOW, **kw))

    def test_sudden_share_is_always_available(self):
        self.assertIn(impulse.KIND_SUDDEN, self._kinds({}, tier=anchors.TIER_HIGH))

    def test_low_tier_gets_no_miss_or_attention(self):
        kinds = self._kinds(
            {"no_reply_streak": 5}, tier=anchors.TIER_LOW, affection=90.0, hour=15
        )
        self.assertNotIn(impulse.KIND_MISS, kinds)
        self.assertNotIn(impulse.KIND_ATTENTION, kinds)
        self.assertIn(impulse.KIND_SUDDEN, kinds)

    def test_miss_needs_affection_and_silence(self):
        cold = self._kinds(
            {"last_seen": NOW - 2 * HOUR}, tier=anchors.TIER_MID, affection=10.0, hour=15
        )
        self.assertNotIn(impulse.KIND_MISS, cold)
        warm = self._kinds(
            {"last_seen": NOW - 7 * HOUR, "silent_sent": 1},
            tier=anchors.TIER_MID, affection=60.0, hour=15,
        )
        self.assertIn(impulse.KIND_MISS, warm)

    def test_attention_needs_a_cold_shoulder(self):
        fresh = self._kinds({"no_reply_streak": 0}, tier=anchors.TIER_MID, hour=15)
        self.assertNotIn(impulse.KIND_ATTENTION, fresh)
        ignored = self._kinds({"no_reply_streak": 3}, tier=anchors.TIER_MID, hour=15)
        self.assertIn(impulse.KIND_ATTENTION, ignored)

    def test_boredom_is_daytime_only(self):
        night = self._kinds({}, tier=anchors.TIER_MID, hour=3)
        self.assertNotIn(impulse.KIND_BORED, night)
        day = self._kinds({}, tier=anchors.TIER_MID, hour=15)
        self.assertIn(impulse.KIND_BORED, day)


class ImpulseTextTest(unittest.TestCase):
    def test_no_text_reuses_the_four_dead_lines(self):
        """anchors 里那四句是被过滤掉的旧例句，冲动层不能原样复用。"""
        dead = set(anchors._LEGACY_SILENCE_ONLY_ABOUT)
        for texts in impulse._TEXTS.values():
            for line in texts:
                self.assertNotIn(line, dead)

    def test_picked_text_comes_from_its_own_bucket(self):
        for _ in range(20):
            got = impulse.pick(_cfg(), {}, {}, NOW, tier=anchors.TIER_MID, hour=15)
            self.assertIsNotNone(got)
            self.assertIn(got["text"], impulse._TEXTS[got["kind"]])
            self.assertEqual(got["label"], impulse.KIND_LABELS[got["kind"]])

    def test_meta_is_a_share_not_a_question(self):
        meta = reasoning.impulse_meta(impulse.KIND_SUDDEN, "忽然想说")
        self.assertEqual(meta["category"], "impulse")
        self.assertEqual(meta["intent"], "impulse")
        self.assertEqual(meta["reason_code"], "internal_impulse")
        self.assertTrue(meta["style_hint"])


class ReportMetaTest(unittest.TestCase):
    def test_report_meta_is_its_own_intent(self):
        meta = reasoning.report_meta("正在去取快递")
        self.assertEqual(meta["category"], "report")
        self.assertEqual(meta["intent"], "report")
        self.assertIn("多久", meta["style_hint"])


class ReportFromAnchorTest(unittest.TestCase):
    def _engine(self):
        return object.__new__(SocialEngine)

    def test_only_doing_texts_become_reports(self):
        eng = self._engine()
        self.assertEqual(
            eng._report_from_anchor("b", "u", {}, {"about": "刚配完和弦"}, NOW), ""
        )

    def test_doing_text_is_reported_once(self):
        eng = self._engine()
        u = {"report_activity": "正在做饭"}
        self.assertEqual(eng._report_from_anchor("b", "u", u, {"about": "正在做饭"}, NOW), "")
        self.assertEqual(
            eng._report_from_anchor("b", "u", u, {"about": "正在去取快递"}, NOW),
            "正在去取快递",
        )

    def test_dirty_anchor_does_not_raise(self):
        eng = self._engine()
        self.assertEqual(eng._report_from_anchor("b", "u", {}, {"about": None}, NOW), "")


class LowTierShareTest(unittest.TestCase):
    def test_share_is_deterministic(self):
        for text in ("正在整理个案笔记", "刚配了一段和弦", "明天想去爬山"):
            self.assertEqual(
                anchors._low_tier_share(text), anchors._low_tier_share(text)
            )

    def test_share_is_a_minority_but_not_zero(self):
        texts = ["正在整理第%d份个案笔记" % i for i in range(200)]
        hits = sum(1 for t in texts if anchors._low_tier_share(t))
        self.assertGreater(hits, 0, "生人档一句都不说，等于又变回一票否决")
        self.assertLess(hits, len(texts), "生人档每句都说，等于关系档不存在")
        self.assertGreaterEqual(hits / len(texts), 0.15)
        self.assertLessEqual(hits / len(texts), 0.55)

    def test_low_tier_still_produces_something(self):
        body = {
            "day": {
                "doing": "整理个案笔记",
                "done": ["配了一段和弦"],
                "next": ["去楼下取快递"],
                "wants": ["吃火锅"],
            },
            "ongoing": ["练一首新曲子"],
        }
        texts = anchors._derive_from_state(body, {}, NOW, set(), tier=anchors.TIER_LOW)
        mids = anchors._derive_from_state(body, {}, NOW, set(), tier=anchors.TIER_MID)
        self.assertTrue(mids, "中档必须照常产出，否则这个测试没意义")
        self.assertLessEqual(len(texts), len(mids))


class IntimacySceneTest(unittest.TestCase):
    def _engine(self):
        return object.__new__(SocialEngine)

    def _state(self, **fields):
        return SocialEngine._intimacy_scene_state(self._engine(), fields, NOW)

    def test_no_ccb_fields_means_unknown(self):
        self.assertEqual(self._state(), (False, False))

    def test_stage_without_timestamp_is_not_a_scene(self):
        """缺时间戳（老数据）不能当成"正在场景里"，否则这个人会被静音。"""
        self.assertEqual(self._state(ccb_stage=2), (False, False))

    def test_recent_stage_is_a_scene(self):
        self.assertEqual(self._state(ccb_stage=2, ccb_last_at=NOW - 600), (True, False))

    def test_stale_stage_is_over(self):
        self.assertEqual(
            self._state(ccb_stage=2, ccb_last_at=NOW - 7 * HOUR), (False, False)
        )

    def test_activity_at_wins_over_last_at(self):
        got = self._state(
            ccb_stage=2, ccb_last_at=NOW - 9 * HOUR, ccb_activity_at=NOW - 300,
        )
        self.assertEqual(got, (True, False))

    def test_aftercare_window_is_reported(self):
        self.assertEqual(
            self._state(ccb_stage=0, ccb_aftercare_until=NOW + 1800), (False, True)
        )

    def test_dirty_values_do_not_raise(self):
        self.assertEqual(
            SocialEngine._intimacy_scene_state(
                self._engine(), {"ccb_stage": "abc", "ccb_last_at": None}, NOW
            ),
            (False, False),
        )


class GreetFallbackWiringTest(unittest.TestCase):
    """问候不能因为"没由头"就整条消失（v4.1.0）。"""

    def test_greet_is_built_without_anchor(self):
        import inspect

        src = inspect.getsource(SocialEngine.try_once)
        self.assertIn("跟TA打个招呼", src)
        self.assertIn("greet_no_anchor", src)
        self.assertNotIn("if not picks or not pre_take(bid)", src)


class ImpulseWiringTest(unittest.TestCase):
    def test_impulse_hook_is_in_try_once(self):
        import inspect

        src = inspect.getsource(SocialEngine.try_once)
        self.assertIn("_impulse_pick", src)
        self.assertIn("impulses", src)
        self.assertIn("not impulses", src)

    def test_report_hook_is_in_try_once(self):
        import inspect

        src = inspect.getsource(SocialEngine.try_once)
        self.assertIn("_report_from_anchor", src)
        self.assertIn("report_activity", src)


if __name__ == "__main__":
    unittest.main()
