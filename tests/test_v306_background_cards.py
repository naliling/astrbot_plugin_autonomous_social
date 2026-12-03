"""v3.0.6：过期证据卡降级成「背景」，但绝不当证据。

以前卡一过期就整条丢：6 小时前的对话原话、昨天的生活素材全没了，她只能
假装第一次开口（或凭上下文编）。3.0.6 把「刚过期不久」的卡降级成背景——
能顺着话头说「上回你说的那事」，但发前闸、事实核对、plan 回填编号都不认它。

这个文件钉住：24 小时内过期 → background 标记、超过 24 小时仍丢弃、背景最多
3 张、老调用方不传 background 时行为不变、_collect_cards 背景不挤占 live 名额、
预览分两段报、发前闸只看未过期的卡。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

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
    api.logger = logging.getLogger("autonomous_social_v306_test")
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

from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
BID = "3989477337"
UID = "3881756548"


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


def _raw(title: str, *, expires_at: float, source: str = "生活素材") -> dict:
    return {
        "id": "card-" + title,
        "kind": "life",
        "title": title,
        "detail": title + "的细节",
        "source": source,
        "captured_at": expires_at - 6 * 3600.0,
        "expires_at": expires_at,
    }


def _live_card(at: float) -> dict:
    return {
        "id": "conv:%d:in" % int(at),
        "kind": "conversation",
        "title": "",
        "detail": "我今天把面包烤糊了",
        "source": "recent_dialogue",
        "direction": "in",
        "expires_at": at + 3600.0,
    }


class BackgroundCardTest(unittest.TestCase):
    def test_freshly_expired_card_becomes_background_not_dropped(self) -> None:
        dropped: list = []
        background: list = []
        out = SocialEngine._normalize_cards(
            [_raw("昨天买的面粉", expires_at=NOW - 3600.0)],
            at=NOW,
            dropped=dropped,
            background=background,
        )
        self.assertEqual(out, [])
        self.assertEqual(dropped, [])
        self.assertEqual(len(background), 1)
        card = background[0]
        self.assertTrue(card["background"])
        self.assertEqual(card["expired_at"], NOW - 3600.0)
        # 形状与 live 卡一致：生成侧照常读 title/detail。
        self.assertEqual(card["title"], "昨天买的面粉")
        self.assertIn("detail", card)

    def test_card_older_than_a_day_is_still_dropped(self) -> None:
        dropped: list = []
        background: list = []
        old = NOW - (SocialEngine.EVIDENCE_BACKGROUND_MAX_AGE + 60.0)
        out = SocialEngine._normalize_cards(
            [_raw("上周的旅行", expires_at=old)],
            at=NOW,
            dropped=dropped,
            background=background,
        )
        self.assertEqual(out, [])
        self.assertEqual(background, [])
        self.assertEqual(len(dropped), 1)
        self.assertEqual(dropped[0]["reason"], "expired")
        self.assertEqual(dropped[0]["title"], "上周的旅行")

    def test_background_is_capped_at_three_cards(self) -> None:
        dropped: list = []
        background: list = []
        raws = [_raw("旧事%d" % i, expires_at=NOW - 60.0 * (i + 1)) for i in range(5)]
        SocialEngine._normalize_cards(
            raws, at=NOW, dropped=dropped, background=background
        )
        self.assertEqual(len(background), SocialEngine.EVIDENCE_BACKGROUND_MAX_CARDS)
        self.assertEqual(len(dropped), 2)
        # 先来的先占名额，后面的仍按丢弃处理，预览里说得出来。
        self.assertEqual(
            [c["title"] for c in background], ["旧事0", "旧事1", "旧事2"]
        )

    def test_without_background_argument_old_behaviour_is_kept(self) -> None:
        dropped: list = []
        out = SocialEngine._normalize_cards(
            [_raw("刚过期", expires_at=NOW - 60.0)], at=NOW, dropped=dropped
        )
        self.assertEqual(out, [])
        self.assertEqual(len(dropped), 1)

    def test_live_card_is_untouched(self) -> None:
        background: list = []
        out = SocialEngine._normalize_cards(
            [_raw("明天要交的作业", expires_at=NOW + 3600.0)],
            at=NOW,
            background=background,
        )
        self.assertEqual(background, [])
        self.assertEqual(len(out), 1)
        self.assertNotIn("background", out[0])


def _patched_collect(live: list, at: float):
    """把三层取卡都换成固定结果，只测 _collect_cards 的拼装规则。"""
    return (
        mock.patch.object(SocialEngine, "_core_facade", lambda self: None),
        mock.patch.object(SocialEngine, "_read_core_root", lambda self: ""),
        mock.patch.object(
            SocialEngine,
            "_cards_from_conversation",
            lambda self, bid, uid, *, at, limit=5: list(live),
        ),
        mock.patch.object(
            SocialEngine,
            "_cards_from_anchors",
            lambda self, bid, uid, *, at, limit=5: [],
        ),
    )


class CollectCardsTest(unittest.TestCase):
    def test_background_is_appended_after_live_cards(self) -> None:
        eng = _engine()
        background = [dict(_raw("旧菜谱", expires_at=NOW - 120.0), background=True)]
        patches = _patched_collect([_live_card(NOW)], NOW)
        with patches[0], patches[1], patches[2], patches[3]:
            cards = SocialEngine._collect_cards(
                eng, BID, UID, at=NOW, limit=5, background=background
            )
        self.assertEqual(len(cards), 2)
        self.assertFalse(cards[0].get("background"))
        self.assertTrue(cards[-1].get("background"))
        self.assertEqual(cards[-1]["title"], "旧菜谱")

    def test_background_does_not_eat_the_live_limit(self) -> None:
        eng = _engine()
        background = [dict(_raw("旧菜谱", expires_at=NOW - 120.0), background=True)]
        patches = _patched_collect([_live_card(NOW)], NOW)
        with patches[0], patches[1], patches[2], patches[3]:
            cards = SocialEngine._collect_cards(
                eng, BID, UID, at=NOW, limit=1, background=background
            )
        # live 按 limit 截断，背景另加在后面：limit=1 也不会把 live 挤掉。
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["kind"], "conversation")

    def test_evidence_cards_bypass_cache_when_background_is_requested(self) -> None:
        eng = _engine()
        calls: list = []

        def fake_collect(self, bid, uid, *, at, limit=5, dropped=None, background=None):
            calls.append(background)
            if background is not None:
                background.append(
                    dict(_raw("旧事", expires_at=at - 60.0), background=True)
                )
            out = [dict(_live_card(at))]
            if background is not None:
                out.extend(background)
            return out

        with mock.patch.object(SocialEngine, "_collect_cards", fake_collect):
            first = asyncio.run(eng._evidence_cards("role-1", uid=UID, at=NOW))
            second = asyncio.run(eng._evidence_cards("role-1", uid=UID, at=NOW))
            self.assertEqual(len(calls), 1, "同 key 第二次应走缓存")
            self.assertEqual(len(first), 1)
            self.assertEqual(len(second), 1)
            bg: list = []
            third = asyncio.run(
                eng._evidence_cards("role-1", uid=UID, at=NOW, background=bg)
            )
        self.assertEqual(len(calls), 2, "要背景卡时不能复用只有 live 的缓存")
        self.assertEqual(len(bg), 1)
        self.assertTrue(any(c.get("background") for c in third))


def _fake_collect(self, bid, uid, *, at, limit=5, dropped=None, background=None):
    """只测预览渲染：绕过真实取卡，直接给一份 live + 一份背景 + 一份丢弃。"""
    if True:
        if background is not None:
            background.append(
                dict(_raw("上回说的那家店", expires_at=at - 3600.0), background=True)
            )
        if dropped is not None:
            dropped.append(
                {
                    "reason": "expired",
                    "source": "生活素材",
                    "title": "两个月前的照片",
                    "expires_at": at - 60 * 24 * 3600.0,
                }
            )
        return [
            _live_card(at),
            dict(_raw("上回说的那家店", expires_at=at - 3600.0), background=True),
        ]


class PreviewTextTest(unittest.TestCase):
    def test_preview_reports_background_and_dropped_separately(self) -> None:
        eng = _engine()
        # 预览是用 SocialEngine._collect_cards(...) 直接调的，子类覆盖会被绕过，
        # 必须打在类上。
        with mock.patch.object(SocialEngine, "_collect_cards", _fake_collect):
            text = eng._preview_cards_text(BID, UID, at=NOW)
        self.assertIn("【本次可用证据卡】", text)
        self.assertIn("上回说的那家店", text)
        self.assertIn("已过期但还能当背景 1 张", text)
        self.assertIn("过期太久已丢弃 1 张", text)
        self.assertIn("两个月前的照片", text)
        # live 段只算未过期的那一张原话，背景不算。
        self.assertIn("其中 1 张是你们最近说过的原话", text)


class GateUsesLiveCardsOnlyTest(unittest.TestCase):
    def test_send_gate_and_fact_check_filter_background(self) -> None:
        src = (PLUGIN_ROOT / "social" / "engine.py").read_text(encoding="utf-8")
        self.assertIn("_cards_live = [", src)
        self.assertIn("cards=_cards_live", src)
        self.assertIn("event_facts(_cards_live", src)
        # 背景卡不能进证据：整段过滤必须早于闸与核对。
        idx_filter = src.index("_cards_live = [")
        self.assertLess(idx_filter, src.index("cards=_cards_live"))
        self.assertLess(idx_filter, src.index("event_facts(_cards_live"))


if __name__ == "__main__":
    unittest.main()
