# -*- coding: utf-8 -*-
"""v4.3.7 五项修复的回归测试。

覆盖三件在真机上出过事、且能脱离 AstrBot 运行时验证的事：

1. `quiet_clock=local` 必须按**本机墙上时间**判，不能被面板的 `timezone_offset`
   平移（线上 UTC+2 让 23–7 变成本机 05:00–13:00，凌晨照发、13 点补发 29 条）。
2. LLM 退避只在**所有** provider 都退避时才整轮跳过（一个 provider 报 fatal
   把别的模型一起锁死 6 小时）。
3. 生成提示词里不再把「没有话头就答 NO」当唯一出路，而是允许她自己生活里的小事。
"""
from __future__ import annotations

import logging
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = _HERE.parent if (_HERE.parent / "_conf_schema.json").is_file() else _HERE.parent / "astrbot_plugin_autonomous_social"


def _install_stub():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_v437")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object
    api.event = event
    astrbot.api = api
    sys.modules.update({"astrbot": astrbot, "astrbot.api": api, "astrbot.api.event": event})


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.clock import QUIET_CLOCK_LOCAL  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402


def _engine(**cfg) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    eng = SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
    )
    eng.cfg.quiet_start = 0
    eng.cfg.quiet_end = 0
    eng.cfg.quiet_clock = QUIET_CLOCK_LOCAL
    eng.cfg.quiet_use_core_night = False
    eng.cfg.use_core_clock = False
    eng._night_windows = {}
    eng._city_offset = {}
    for key, value in cfg.items():
        setattr(eng.cfg, key, value)
    return eng


def _local_epoch(hour: int, minute: int = 0) -> float:
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))


class QuietUsesMachineClockTest(unittest.TestCase):
    """quiet_clock=local 的时钟口径。"""

    def test_local_mode_ignores_timezone_offset(self):
        """本机 03:00、面板时区 UTC+2、窗口 23–7：这必须是安静时段。

        旧实现按 timezone_offset 取小时 → 03:00 被当成 UTC+2 的 21:00 →
        「不安静」→ 凌晨照发。线上 0–4 点共 35 条就是这么出去的。
        """
        eng = _engine(
            quiet_start=23, quiet_end=7,
            timezone_offset="UTC+2", quiet_clock=QUIET_CLOCK_LOCAL,
        )
        quiet, why = eng._quiet_state("b1", _local_epoch(3))
        self.assertTrue(quiet, f"本机 03:00 应算安静时段，实际: {why!r}")

    def test_local_mode_still_admits_daytime(self):
        eng = _engine(
            quiet_start=23, quiet_end=7,
            timezone_offset="UTC+2", quiet_clock=QUIET_CLOCK_LOCAL,
        )
        quiet, _why = eng._quiet_state("b1", _local_epoch(13, 30))
        self.assertFalse(quiet, "本机 13:30 不该被当成安静时段")

    def test_quiet_end_boundary_opens_at_seven(self):
        eng = _engine(quiet_start=23, quiet_end=7)
        self.assertTrue(eng._quiet_state("b1", _local_epoch(6, 59))[0])
        self.assertFalse(eng._quiet_state("b1", _local_epoch(7, 0))[0])


class _FakeGen:
    def __init__(self, lefts):
        self.lefts = dict(lefts)

    def llm_backoff_remaining(self, scope: str = "") -> float:
        if scope:
            return float(self.lefts.get(scope, 0.0))
        return max(self.lefts.values()) if self.lefts else 0.0


class ProvidersAllBackoffTest(unittest.TestCase):
    """一个 provider 坏掉不该让别的陪着停。"""

    def _eng(self, lefts, ids):
        eng = _engine()
        eng.generator = _FakeGen(lefts)
        eng.cfg.proactive_provider_ids = list(ids)
        return eng

    def test_one_bad_provider_does_not_block_the_round(self):
        eng = self._eng(
            {"a/model": 12000.0, "b/model": 0.0},
            ["a/model", "b/model"],
        )
        self.assertEqual(eng._providers_all_backoff(), 0.0)

    def test_all_bad_providers_block_and_report_the_earliest_recovery(self):
        eng = self._eng(
            {"a/model": 12000.0, "b/model": 300.0},
            ["a/model", "b/model"],
        )
        self.assertEqual(eng._providers_all_backoff(), 300.0)

    def test_unconfigured_ids_fall_back_to_global_probe(self):
        eng = self._eng({"x": 500.0}, [])
        self.assertEqual(eng._providers_all_backoff(), 500.0)

    def test_missing_generator_is_safe(self):
        eng = _engine()
        eng.generator = None
        self.assertEqual(eng._providers_all_backoff(), 0.0)


class PromptWordingTest(unittest.TestCase):
    """提示词取向：从「没有话头就答 NO」改成「有具体的事就说」。"""

    def _src(self) -> str:
        return (PLUGIN_ROOT / "social" / "generator.py").read_text(encoding="utf-8")

    def test_no_longer_pushes_answer_no_as_the_only_exit(self):
        src = self._src()
        self.assertNotIn("没有具体话头就答 NO", src)

    def test_allows_her_own_small_events(self):
        src = self._src()
        self.assertIn("你自己生活里的一件小事", src)

    def test_keeps_the_empty_question_ban(self):
        src = self._src()
        self.assertIn("不要问在吗、在干嘛、最近怎么样这类空问题", src)


if __name__ == "__main__":
    unittest.main()
