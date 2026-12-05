"""v4.0.0：她的「今天在干什么」重新能当开口理由，但要过证据门槛。

v2.2.48 把这一类整类关掉了（用户原话：「发言很严重 这是谁造成的？要么删掉要么
成背景别影响到所有角色！」「发言看起来很傻！」）。线上 5 天分布
{derived: 839, miss: 250, greet: 109, weather: 1}，839 条全是「刚费力把碗洗好」
「整理着衣柜」这种日程播报。

整类关掉的代价是另一个方向：她主动开口里再没有自己的事，只剩梦/天气/节日/追问，
读起来像一个只会关心你的客服。v4.0.0 的结论是——问题不在「说不说自己的事」，
而在「说的是不是一件事」。所以这次不是原样打开，而是加两道门：

1. 证据门槛（_self_narration_ok）：太短的空话不要；纯家务流水除非带结果/体感
   不要；长的具体事情放行；
2. 关系档：还在「其实没怎么说过话」那一档（TIER_LOW）时不说自己的琐事。

另外 purge_self_narration_anchors 在开关打开时必须是空操作，否则启动时会把刚派生
出来的正当由头删掉（见该函数的说明）。
"""
import unittest

from social import anchors

NOW = 1_700_000_000.0

# 「她今天在干什么」的五个来源，全塞进一个 body。
SELF_LIFE_BODY = {
    "day": {
        "doing": "写完那封信",
        "done": ["配了一段和弦"],
        "next": ["去楼下取快递"],
        "wants": ["吃火锅"],
    },
    "ongoing": ["练一首新曲子"],
}


class SwitchIsOnTest(unittest.TestCase):
    def test_the_switch_is_on(self):
        self.assertTrue(anchors.SELF_NARRATION_ENABLED)


class FiveSourcesProduceTest(unittest.TestCase):
    """doing / done / next / wants / ongoing 五类都必须真的产出。"""

    def test_all_five_sources_produce(self):
        kinds = {}
        texts = anchors._derive_from_state(SELF_LIFE_BODY, {}, NOW, set(), kinds=kinds)
        self.assertGreaterEqual(len(texts), 5, f"五类来源没全产出：{texts}")
        joined = "".join(texts)
        for needle in ("写完那封信", "配了一段和弦", "取快递", "火锅", "练一首新曲子"):
            self.assertIn(needle, joined)
        self.assertTrue(any(k == anchors.KIND_DERIVED for k in kinds.values()), kinds)

    def test_doing_is_still_templated(self):
        """doing 走「正在{...}」模板，不是裸文本——裸文本读起来像日志行。"""
        texts = anchors._derive_from_state({"day": {"doing": "写完那封信"}}, {}, NOW, set())
        self.assertTrue(any(t.startswith("正在") for t in texts), texts)

    def test_next_is_marked_as_plan(self):
        kinds = {}
        anchors._derive_from_state({"day": {"next": ["去楼下取快递"]}}, {}, NOW, set(), kinds=kinds)
        self.assertIn(anchors.KIND_PLAN, kinds.values())

    def test_self_life_alone_can_open_a_round(self):
        """只剩「她自己的日子」也能进队——这正是 v4.0.0 要的。"""
        picks = anchors.prepare_round_anchors({}, SELF_LIFE_BODY, NOW, limit=3)
        self.assertTrue(picks, "她自己的日子已经能当开口理由了")


class EvidenceGateTest(unittest.TestCase):
    """门槛是「短的纯家务流水」——不是「必须带数字」。"""

    def _texts(self, body, **kw):
        return anchors._derive_from_state(body, {}, NOW, set(), **kw)

    def test_too_short_is_rejected(self):
        self.assertEqual(self._texts({"day": {"done": ["洗碗"]}}), [])

    def test_short_chore_flow_is_rejected(self):
        """「正在整理衣柜」= 当初 839 条傻由头的原型，必须挡掉。"""
        self.assertEqual(self._texts({"day": {"doing": "整理衣柜"}}), [])

    def test_chore_with_an_outcome_is_allowed(self):
        """「终于把衣柜整理完了」是人话：有结果、有体感。"""
        texts = self._texts({"day": {"done": ["终于把衣柜整理完了"]}})
        self.assertTrue(any("终于" in t for t in texts), texts)

    def test_long_chore_is_allowed(self):
        """够长就是「一件事」而不是「流水」：具体到能听懂她在忙什么。"""
        texts = self._texts({"day": {"done": ["整理二〇二四年度的个人档案和报销单据"]}})
        self.assertTrue(texts, "长家务带细节，不该被挡")

    def test_plain_task_is_allowed(self):
        """没有家务词的普通任务一律放行——门槛只拦流水，不拦生活。"""
        texts = self._texts({"day": {"doing": "写完那封信"}})
        self.assertTrue(texts)

    def test_stranger_tier_speaks_less_not_never(self):
        """关系还在「没怎么说过话」那一档：说，但明显少说。

        v4.0.0 的做法是一票否决（TIER_LOW 一句自己的事都不许说）。v4.1.0 改成
        35% 的确定性抽样：生人也会偶尔说一句「我在整理个案笔记」，但不该跟熟人
        一样频繁。理由见 anchors._low_tier_share：硬门把关系档做成了准入门槛，
        而报告要求的是「正向反馈推进、负向冷却」，不是沉默。
        """
        low = self._texts(SELF_LIFE_BODY, tier=anchors.TIER_LOW)
        mid = self._texts(SELF_LIFE_BODY, tier=anchors.TIER_MID)
        self.assertTrue(mid, "中档必须照常产出，否则比较没有意义")
        self.assertLessEqual(len(low), len(mid))
        # 同一份 body 至少有一类要么过抽样、要么被抽样挡掉——不能两边一模一样。
        self.assertNotEqual(low, mid)

    def test_mid_tier_is_allowed(self):
        self.assertTrue(self._texts(SELF_LIFE_BODY, tier=anchors.TIER_MID))

    def test_missing_tier_is_treated_as_mid(self):
        """状态里没有 tier 字段时按 MID 放行：别因为缺字段把整类静默掉。"""
        self.assertTrue(self._texts(SELF_LIFE_BODY))


class OtherSourcesSurviveTest(unittest.TestCase):
    """别的来源是「她真有话说」的凭据，一条都不能跟着掉。"""

    def test_dreams_still_produce(self):
        body = {"day": {"dreams": ["海边捡到一只玻璃瓶"]}}
        texts = anchors._derive_from_state(body, {}, NOW, set())
        self.assertTrue(any(t.startswith("梦到") for t in texts), texts)

    def test_event_still_produces(self):
        body = {"event": {"phrase": "被人夸了一句"}}
        self.assertIn("被人夸了一句", anchors._derive_from_state(body, {}, NOW, set()))

    def test_wake_still_produces(self):
        body = {"day": {"wake": {"asleep": False, "wake_at": NOW - 600,
                                 "last_sleep_hours": 7.5}}}
        texts = anchors._derive_from_state(body, {}, NOW, set())
        self.assertTrue(texts, "刚醒是一条正当的开口理由")

    def test_body_cue_still_produces(self):
        body = {"hunger": 88, "sleep_pressure": 90}
        kinds = {}
        texts = anchors._derive_from_state(body, {}, NOW, set(), kinds=kinds)
        self.assertTrue(texts, texts)
        self.assertTrue(any(k == anchors.KIND_BODY for k in kinds.values()), kinds)

    def test_weather_still_produces(self):
        body = {"weather": {"env": "外面下着大雨"}}
        extras = anchors.derive_extras({}, body, NOW, set())
        self.assertTrue(any(text == "外面下着大雨" for _kind, text in extras), extras)

    def test_holiday_still_produces(self):
        extras = anchors.derive_extras({}, {"holiday": "中秋"}, NOW, set())
        self.assertIn(("holiday", "今天是中秋"), extras)

    def test_silence_tier_still_produces(self):
        u = {"last_seen": NOW - 8 * 86400}
        texts = anchors._derive_from_state({}, u, NOW, set(), last_talk=NOW - 8 * 86400)
        self.assertIn("很久没见了", texts)

    def test_self_life_plus_a_dream_still_opens(self):
        body = dict(SELF_LIFE_BODY)
        body["day"] = dict(SELF_LIFE_BODY["day"], dreams=["梦见下雪"])
        picks = anchors.prepare_round_anchors({}, body, NOW, limit=3)
        self.assertTrue(picks, "有梦就该开口")


class PurgeIsNoOpTest(unittest.TestCase):
    """开关打开时清存量 = 删掉刚派生出来的正当由头，必须变空操作。"""

    def _bot_state(self):
        return {
            "users": {
                "u1": {"anchors": [
                    {"kind": "derived", "about": "正在整理衣柜"},
                    {"kind": "plan", "about": "接下来是要睡了"},
                    {"kind": "dream", "about": "梦到海边"},
                ]},
            }
        }

    def test_nothing_is_purged_while_the_switch_is_on(self):
        bot = self._bot_state()
        self.assertEqual(anchors.purge_self_narration_anchors(bot), 0)
        self.assertEqual(len(bot["users"]["u1"]["anchors"]), 3)
        self.assertNotIn(anchors.SELF_NARRATION_PURGE_KEY, bot)

    def test_purge_still_works_when_someone_turns_it_off(self):
        """机制没删：真把开关关掉的人，启动时仍然要能清掉存量。"""
        was = anchors.SELF_NARRATION_ENABLED
        anchors.SELF_NARRATION_ENABLED = False
        try:
            bot = self._bot_state()
            self.assertEqual(anchors.purge_self_narration_anchors(bot), 2)
            self.assertEqual(
                [a["about"] for a in bot["users"]["u1"]["anchors"]], ["梦到海边"]
            )
            self.assertEqual(anchors.purge_self_narration_anchors(bot), 0)
            for bad in ({}, {"users": {"x": "bad"}}, {"users": {"x": {"anchors": "no"}}}):
                self.assertEqual(anchors.purge_self_narration_anchors(bad), 0)
        finally:
            anchors.SELF_NARRATION_ENABLED = was


class SwitchCanBeTurnedOffTest(unittest.TestCase):
    """开关可逆：改回 False，整类自述立刻消失（代码没被删成不可恢复）。"""

    def setUp(self):
        self._was = anchors.SELF_NARRATION_ENABLED
        anchors.SELF_NARRATION_ENABLED = False

    def tearDown(self):
        anchors.SELF_NARRATION_ENABLED = self._was

    def test_nothing_produced_when_off(self):
        self.assertEqual(anchors._derive_from_state(SELF_LIFE_BODY, {}, NOW, set()), [])


if __name__ == "__main__":
    unittest.main()
