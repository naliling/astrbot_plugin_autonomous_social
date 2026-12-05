"""v4.0.0：新联系人不再被排在「4 小时一次」，也不再被冷落系数越推越远。

旧行为有两处叠在一起：

* LOW 档在档位表里是 720 分钟，按 min_gap_minutes（默认 20）与中档 60 的比例
  缩放后是 240 分钟——新装上的人 24 小时里排得进两三条就算多；
* 再乘「被冷落拉远」min(3.0, 1 + 0.4 × streak)：连着三条没回，间隔到 720 分钟，
  体感上等于一天一条。

v4.0.0 的三处改动（对应整改方案 M0 第 5 项）：

1. TIER_MIN_GAP_MINUTES[LOW] 720 → 270，默认下 240 分钟 → 90 分钟；
2. 冷落乘数上限 3 倍 → 2 倍；
3. 「新联系人」判据落地：首次见面未满 3 天，或上次开口已超过 7 天的人按中档起步
   （旧代码把 first_met 传进 relation_tier 却从未使用）。

本文件盯：档位表数值、90 分钟这个实际间隔、2 倍封顶、新联系人判据的每个边界
（含脏数据与时钟回拨），以及「只提一档、不动已经很热的档」这条反向边界。
"""
from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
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
    api.logger = logging.getLogger("autonomous_social_v400_new_contact_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social import anchors  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
DAY = 86400.0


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
    # 抖动关掉：本文件断言的是确定性的倍数关系。
    eng.cfg.gap_jitter_low = 0.0
    eng.cfg.gap_jitter_high = 0.0
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _user(eng: SocialEngine, bid: str = "b1", uid: str = "u1", **fields):
    user = eng.state.user(bid, uid)
    user["umo"] = "aiocqhttp:private:u1"
    user["__uid"] = uid
    user.update(fields)
    return user


def _low_gap_minutes(eng: SocialEngine, **fields) -> float:
    """LOW 档这一轮的最小间隔（分钟），按配置算，不写死数字。"""
    u = _user(eng, **fields)
    seconds = eng._gap_left(u, anchors.TIER_LOW, NOW)
    base = float(eng.cfg.min_gap_minutes)
    scale = anchors.TIER_MIN_GAP_MINUTES[anchors.TIER_LOW] / float(
        anchors.TIER_MIN_GAP_MINUTES[anchors.TIER_MID]
    )
    elapsed = 0.0
    if fields.get("last_sent"):
        elapsed = NOW - float(fields["last_sent"])
    return (seconds + elapsed) / 60.0, base * scale


# ─── 1. 档位表与实际间隔 ──────────────────────────────────────────


class LowTierTableTest(unittest.TestCase):
    def test_low_tier_is_270_minutes(self):
        self.assertEqual(anchors.TIER_MIN_GAP_MINUTES[anchors.TIER_LOW], 270)

    def test_high_and_mid_unchanged(self):
        self.assertEqual(anchors.TIER_MIN_GAP_MINUTES[anchors.TIER_HIGH], 20)
        self.assertEqual(anchors.TIER_MIN_GAP_MINUTES[anchors.TIER_MID], 60)

    def test_default_gap_is_90_minutes(self):
        """默认配置（min_gap_minutes=20）下 LOW 档实际 90 分钟。"""
        eng = _engine()
        got, expected = _low_gap_minutes(eng, last_sent=NOW - 60)
        self.assertAlmostEqual(got, expected, places=3)
        self.assertAlmostEqual(expected, 90.0, places=3)


# ─── 2. 冷落乘数封顶 2 倍 ─────────────────────────────────────────


class StreakCapTest(unittest.TestCase):
    def _gap(self, streak: int) -> float:
        eng = _engine()
        got, _ = _low_gap_minutes(eng, last_sent=NOW - 60, no_reply_streak=streak)
        return got

    def test_six_ignores_cap_at_two_times(self):
        self.assertAlmostEqual(self._gap(0) * 2.0, self._gap(6), places=3)

    def test_streak_still_stretches_a_little(self):
        self.assertGreater(self._gap(1), self._gap(0))

    def test_old_three_times_would_have_been_540_minutes(self):
        """3 倍乘在 90 分钟上是 270 分钟；上限改成 2 倍后是 180 分钟。"""
        self.assertAlmostEqual(self._gap(20), 180.0, places=3)


# ─── 3. 新联系人判据 ─────────────────────────────────────────────


class IsNewContactTest(unittest.TestCase):
    def test_first_meeting_within_warmup(self):
        self.assertTrue(anchors.is_new_contact({}, first_met=NOW - 1 * DAY, now=NOW))

    def test_first_meeting_beyond_warmup(self):
        self.assertFalse(anchors.is_new_contact({}, first_met=NOW - 5 * DAY, now=NOW))

    def test_missing_first_met_falls_back_to_oldest_record(self):
        u = {"conversation": [{"dir": "in", "text": "你好", "ts": NOW - 2 * DAY},
                              {"dir": "out", "text": "嗯", "ts": NOW - 1 * DAY}]}
        self.assertTrue(anchors.is_new_contact(u, now=NOW))

    def test_no_evidence_is_not_new(self):
        self.assertFalse(anchors.is_new_contact({}, now=NOW))

    def test_new_contact_cooldown(self):
        """冷却超过 7 天算「刚回来」：走得久的人不该被当成被冷落。"""
        self.assertTrue(anchors.is_new_contact({"last_seen": NOW - 8 * DAY}, now=NOW))
        self.assertFalse(anchors.is_new_contact({"last_seen": NOW - 6 * DAY}, now=NOW))

    def test_long_known_regular_is_not_new(self):
        """聊了一个月、刚刚还在说话的人不是新联系人——判据是「见面时间」或「冷却」。"""
        u = {"last_seen": NOW - 60, "conversation": [{"dir": "in", "text": "在", "ts": NOW - 60}]}
        self.assertFalse(anchors.is_new_contact(u, first_met=NOW - 30 * DAY, now=NOW))

    def test_first_record_minutes_ago_is_new(self):
        """账本里最早一条是一小时前 → 就是刚认识，first_met 缺失也不影响判断。"""
        u = {"last_seen": NOW - 60, "conversation": [{"dir": "in", "text": "在", "ts": NOW - 3600}]}
        self.assertTrue(anchors.is_new_contact(u, now=NOW))

    def test_now_zero_is_never_new(self):
        self.assertFalse(anchors.is_new_contact({}, first_met=NOW, now=0.0))

    def test_future_stamp_is_not_trusted(self):
        """时钟被回拨到 first_met 之前时，age 为负——不能据此认定新联系人。"""
        self.assertFalse(anchors.is_new_contact({}, first_met=NOW + DAY, now=NOW))

    def test_dirty_values_do_not_raise(self):
        for bad in ("abc", None, "", [], {}):
            anchors.is_new_contact({"last_seen": bad}, first_met=bad, now=NOW)


# ─── 4. 档位提升：只提生人档，不动更热的档 ────────────────────────


class TierPromotionTest(unittest.TestCase):
    def test_newcomer_low_becomes_mid(self):
        tier = anchors.relation_tier({}, affection=10.0, base_affection=10.0,
                                     first_met=NOW - 1 * DAY, now=NOW)
        self.assertEqual(tier, anchors.TIER_MID)

    def test_old_stranger_stays_low(self):
        u = {"last_seen": NOW - 60, "conversation": [{"dir": "in", "text": "在", "ts": NOW - 60}]}
        tier = anchors.relation_tier(u, affection=10.0, base_affection=10.0,
                                     first_met=NOW - 30 * DAY, now=NOW)
        self.assertEqual(tier, anchors.TIER_LOW)

    def test_returning_person_gets_mid(self):
        tier = anchors.relation_tier({"last_seen": NOW - 9 * DAY}, affection=10.0,
                                     base_affection=10.0, first_met=NOW - 60 * DAY, now=NOW)
        self.assertEqual(tier, anchors.TIER_MID)

    def test_hot_relation_is_never_downgraded(self):
        tier = anchors.relation_tier({}, affection=90.0, base_affection=60.0,
                                     first_met=NOW - 1 * DAY, now=NOW)
        self.assertEqual(tier, anchors.TIER_HIGH)

    def test_mid_stays_mid(self):
        tier = anchors.relation_tier({}, affection=45.0, base_affection=40.0,
                                     first_met=NOW - 1 * DAY, now=NOW)
        self.assertEqual(tier, anchors.TIER_MID)


if __name__ == "__main__":
    unittest.main()
