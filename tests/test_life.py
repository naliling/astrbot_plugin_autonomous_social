"""v4.3.6 生活线（social/life.py）的边界测试。"""
import random
import time

import pytest

from social import life


@pytest.fixture(autouse=True)
def _enable_life(monkeypatch):
    """本文件测的就是生活线本身：把 conftest 的默认关闭覆盖回来。"""
    monkeypatch.setattr(life, "LIFE_ENABLED", True)


def _at(y, m, d, hh, mm=0):
    return time.mktime((y, m, d, hh, mm, 0, 0, 0, -1))


def test_silent_at_deep_night():
    u = {}
    assert life.life_cues(u, _at(2026, 12, 10, 3, 0)) == []
    assert u.get("_life_log") in (None, [])


def test_produces_one_cue_in_daytime():
    u = {}
    cues = life.life_cues(u, _at(2026, 12, 10, 10, 0))
    assert len(cues) == 1
    assert cues[0]
    assert len(u["_life_log"]) == 1


def test_daily_cap_is_two():
    u = {}
    t = _at(2026, 12, 10, 8, 0)
    got = 0
    for hh in (8, 11, 13, 15, 17, 19, 21):
        got += len(life.life_cues(u, _at(2026, 12, 10, hh, 0)))
    assert got == life.LIFE_DAILY_MAX


def test_min_gap_between_cues():
    u = {}
    assert life.life_cues(u, _at(2026, 12, 10, 9, 0))
    # 一小时后仍在冷却窗口内
    assert life.life_cues(u, _at(2026, 12, 10, 10, 0)) == []


def test_no_repeat_within_a_week():
    u = {}
    rng = random.Random(7)
    seen = []
    for day in range(1, 6):
        for hh in (8, 13, 19):
            cues = life.life_cues(u, _at(2026, 12, day, hh, 0), rng=rng)
            seen.extend(cues)
    # 同一句在一周窗口内不应重复出现
    assert len(seen) == len(set(seen)), seen


def test_non_dict_user_is_safe():
    assert life.life_cues(None, _at(2026, 12, 10, 10, 0)) == []
    assert life.life_cues("x", _at(2026, 12, 10, 10, 0)) == []


def test_log_is_bounded():
    u = {}
    for day in range(1, 60):
        life.life_cues(u, _at(2026, 11, 1 + (day % 28), 9, 0))
    assert len(u["_life_log"]) <= 40
