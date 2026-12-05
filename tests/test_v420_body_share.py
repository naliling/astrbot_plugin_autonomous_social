"""v4.2.0：她自己的身体，也可以是一条主动开口的由头。

边界（与 Core 侧一致）：
* 只说**她自己的部位与感觉**，不写动作、不写对方在做什么、不问「要不要」；
* 余韵窗里优先，其次才是亲近欲确实高于她自己的基线；
* 生人档不给——把身体细节说给刚认识的人不是表达，是越界。

这些测试只钉规则，不搭 AstrBot 运行时。
"""
import logging
import sys
import types
from pathlib import Path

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
    api.logger = logging.getLogger("autonomous_social_v420_body_share_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

import unittest
from unittest import mock

from social import anchors, impulse, reasoning
from social.engine import SocialEngine

NOW = 1_700_000_000.0
HOUR = 3600.0

HER_PARTS = ("小腹", "下面", "外阴", "穴口", "肉穴", "小穴")
# 动作、对方、情节指令，一律不许出现在由头里。
SCRIPT_WORDS = ("你", "她", "进去", "插入", "摸", "亲", "抱", "坐上去", "要不要", "射", "高潮")


def _cfg(**kw):
    base = dict(
        impulse_enabled=True,
        impulse_daily_max=2,
        impulse_cooldown_minutes=180,
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


class _First:
    """确定性 chooser：永远取候选里的第一个。"""

    def choice(self, seq):
        return seq[0]


class BodyTextTest(unittest.TestCase):
    def test_only_her_own_parts_and_feelings(self):
        for text in impulse._BODY_TEXTS[impulse.KIND_BODY_SHARE]:
            self.assertTrue(
                any(part in text for part in HER_PARTS),
                f"没有身体部位：{text}",
            )
            for word in SCRIPT_WORDS:
                self.assertNotIn(word, text, f"写成了动作/对方/情节：{text}")

    def test_not_reusing_the_silly_lines(self):
        dead = set(anchors._LEGACY_SILENCE_ONLY_ABOUT)
        for text in impulse._BODY_TEXTS[impulse.KIND_BODY_SHARE]:
            self.assertNotIn(text, dead)


class BodyCandidateTest(unittest.TestCase):
    def _kinds(self, **kw):
        return impulse.candidates({}, NOW, tier=anchors.TIER_MID, hour=15, **kw)

    def test_aftercare_puts_it_first(self):
        kinds = self._kinds(aftercare_until=NOW + 1800)
        self.assertEqual(kinds[0], impulse.KIND_BODY_SHARE)

    def test_desire_above_her_own_baseline(self):
        kinds = self._kinds(libido=41.0, base_libido=34.0)
        self.assertEqual(kinds[0], impulse.KIND_BODY_SHARE)

    def test_small_rise_is_not_enough(self):
        kinds = self._kinds(libido=34.5, base_libido=34.0)
        self.assertNotIn(impulse.KIND_BODY_SHARE, kinds)

    def test_no_baseline_means_no_claim(self):
        kinds = self._kinds(libido=45.0)
        self.assertNotIn(impulse.KIND_BODY_SHARE, kinds)

    def test_low_tier_never_gets_it(self):
        kinds = impulse.candidates(
            {}, NOW, tier=anchors.TIER_LOW, hour=15,
            aftercare_until=NOW + 1800, libido=45.0, base_libido=30.0,
        )
        self.assertNotIn(impulse.KIND_BODY_SHARE, kinds)

    def test_expired_aftercare_is_not_a_reason(self):
        kinds = self._kinds(aftercare_until=NOW - 60)
        self.assertNotIn(impulse.KIND_BODY_SHARE, kinds)


class BodyPickTest(unittest.TestCase):
    def test_pick_uses_the_body_bucket(self):
        got = impulse.pick(
            _cfg(), {}, {}, NOW,
            tier=anchors.TIER_MID, hour=15,
            aftercare_until=NOW + 1800,
            rng=_First(),
        )
        self.assertEqual(got["kind"], impulse.KIND_BODY_SHARE)
        self.assertEqual(got["label"], "身体想说")
        self.assertIn(got["text"], impulse._BODY_TEXTS[impulse.KIND_BODY_SHARE])


class BodyMetaTest(unittest.TestCase):
    def test_meta_tells_the_model_whose_body(self):
        meta = reasoning.impulse_meta(impulse.KIND_BODY_SHARE, "身体想说")
        hint = meta["style_hint"]
        self.assertIn("身体", hint)
        self.assertIn("不要写动作", hint)
        self.assertIn("不要问要不要", hint)


class EnginePassesBodyStateTest(unittest.TestCase):
    def _engine(self, u):
        eng = object.__new__(SocialEngine)
        eng.cfg = _cfg()
        eng._gap_left = lambda *a, **k: 0.0
        eng._special_care_now = lambda *a, **k: False
        eng._moment_of = lambda bid, now: types.SimpleNamespace(hour=15)
        eng._clock_offset_for = lambda bid: None
        return eng

    def test_aftercare_and_libido_reach_the_pick(self):
        u = {"ccb_aftercare_until": NOW + 1800, "libido": 42.0, "base_libido": 34.0}
        eng = self._engine(u)
        with mock.patch.object(impulse, "pick", return_value=None) as picked:
            eng._impulse_pick("b1", "u1", u, NOW, tier=anchors.TIER_MID, affection=60.0)
        kwargs = picked.call_args.kwargs
        self.assertEqual(kwargs["aftercare_until"], NOW + 1800)
        self.assertEqual(kwargs["libido"], 42.0)
        self.assertEqual(kwargs["base_libido"], 34.0)

    def test_missing_values_come_from_the_core_snapshot(self):
        u = {}
        eng = self._engine(u)
        snap = {"libido": 43.0, "base_libido": 35.0}
        with mock.patch.object(SocialEngine, "_core_snapshot", return_value=snap):
            with mock.patch.object(impulse, "pick", return_value=None) as picked:
                eng._impulse_pick("b1", "u1", u, NOW, tier=anchors.TIER_MID)
        kwargs = picked.call_args.kwargs
        self.assertEqual(kwargs["libido"], 43.0)
        self.assertEqual(kwargs["base_libido"], 35.0)
        self.assertEqual(kwargs["aftercare_until"], 0.0)

    def test_scene_still_silences_the_impulse_layer(self):
        u = {"ccb_stage": 2, "ccb_last_at": NOW - 300}
        eng = self._engine(u)
        with mock.patch.object(impulse, "pick", return_value=None) as picked:
            got = eng._impulse_pick("b1", "u1", u, NOW, tier=anchors.TIER_MID)
        self.assertIsNone(got)
        picked.assert_not_called()


if __name__ == "__main__":
    unittest.main()
