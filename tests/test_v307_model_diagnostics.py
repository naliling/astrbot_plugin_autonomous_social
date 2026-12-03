"""v3.0.7：模型失败原因要说准，背景卡与心流提示要收口。

用户真机上看到的实际情况是：上游因为内容安全过滤拒绝，ASC 却把这条错误
汇总成「超时/连接/5xx 这类瞬时故障」，于是排查方向从一开始就是错的。
这里钉住四件事：
1) 分类器认得内容过滤/网络/5xx，且旧分类不回归；
2) 每个 provider 的失败台账在成功之后仍然保留；
3) LLM 不可用与健康详情能点名 provider、说清次数与最近时刻；
4) 背景卡与心流提示的措辞边界。
"""

from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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
    api.logger = logging.getLogger("autonomous_social_v307_model_test")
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

from social import generator as gen  # noqa: E402
from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402

NOW = 1_800_000_000.0
SENTENCE = (
    "provider 返回错误（role=err）："
    "API 返回的 completion 由于内容安全过滤被拒绝(非 AstrBot)"
)


class _Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


def _generator(clock: _Clock) -> gen.MessageGenerator:
    return gen.MessageGenerator(context=None, config=None, time_source=clock)


def _health_generator(clock: _Clock, ids=("deepseek",)) -> gen.MessageGenerator:
    """列成一个只有一条指定路由的生成器，避免依赖真实 provider。"""

    g = _generator(clock)
    g._designated_ids = lambda: list(ids)
    provider = SimpleNamespace()
    g._health_provider = lambda pid: provider
    # 假装这个 provider 有可用的文本通道，否则快照会判 incompatible，
    # 熔断状态的断言就测不到了。
    g._llm_methods = lambda *a, **k: [("text_chat", None)]
    return g


def _engine(clock: _Clock) -> SocialEngine:
    tmp = tempfile.mkdtemp()
    return SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=str(Path(tmp) / "state.json"),
        data_dir=tmp,
        time_source=clock,
    )

class FailureCodeTest(unittest.TestCase):
    """分类器：真实报错要落到 content_filtered，旧判定不许回归。"""

    def test_real_sentence_is_content_filtered(self) -> None:
        self.assertEqual(gen._provider_failure_code(SENTENCE), "content_filtered")

    def test_english_markers_are_content_filtered(self) -> None:
        for text in (
            "upstream safety_rejected the completion",
            "request blocked by safety policy",
            "content_filter triggered",
            "the model output was flagged by moderation",
        ):
            with self.subTest(text=text):
                self.assertEqual(gen._provider_failure_code(text), "content_filtered")

    def test_connectivity_is_network_error(self) -> None:
        for text in (
            "Connection reset by peer",
            "getaddrinfo failed",
            "SSL: certificate verify failed",
            "网络不可达",
        ):
            with self.subTest(text=text):
                self.assertEqual(gen._provider_failure_code(text), "network_error")

    def test_http_5xx_is_its_own_code(self) -> None:
        for text in (
            "502 Bad Gateway",
            "HTTP 503 Service Unavailable",
            "upstream error: 504 Gateway Timeout",
        ):
            with self.subTest(text=text):
                self.assertEqual(gen._provider_failure_code(text), "http_5xx")

    def test_status_attribute_5xx_is_its_own_code(self) -> None:
        err = SimpleNamespace(status_code=503, text="boom")
        self.assertEqual(gen._provider_failure_code(err), "http_5xx")

    def test_legacy_codes_do_not_change(self) -> None:
        cases = {
            "请求超时（30s）": "timeout",
            "timed out after 30 seconds": "timeout",
            "429 Too Many Requests": "rate_limit",
            "401 Unauthorized": "auth",
            "403 Forbidden": "auth",
            "insufficient quota": "quota",
            "model not found": "incompatible",
            "something odd happened": "transient",
        }
        for text, code in cases.items():
            with self.subTest(text=text):
                self.assertEqual(gen._provider_failure_code(text), code)

    def test_every_code_has_a_chinese_label(self) -> None:
        # 这些码会直接出现在状态页与日志里，缺标签就是给用户看 key。
        for code in ("content_filtered", "network_error", "http_5xx", "timeout", "auth"):
            with self.subTest(code=code):
                label = gen._PROVIDER_ISSUES.get(code, "")
                self.assertIsInstance(label, str)
                self.assertTrue(label.strip())
        self.assertIn("内容安全过滤", gen._PROVIDER_ISSUES["content_filtered"])

    def test_humanize_age_is_readable(self) -> None:
        # 单位本身不带「前」，由引用处补（_failure_digest 拼「…前」）。
        self.assertEqual(gen._humanize_age(12), "12 秒")
        self.assertEqual(gen._humanize_age(180), "3 分钟")
        self.assertEqual(gen._humanize_age(7200), "2 小时")
        self.assertEqual(gen._humanize_age(3 * 86400), "3 天")


class FailureTallyTest(unittest.TestCase):
    """台账：成功只清熔断，不清「坏过几次、怎么坏的」。"""

    def setUp(self) -> None:
        self.clock = _Clock()
        self.g = _health_generator(self.clock)

    def test_tally_counts_and_survives_success(self) -> None:
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.g._note_llm_ok("deepseek")
        self.assertEqual(self.g._llm_failure_tally["deepseek"]["content_filtered"], 2)
        self.assertEqual(self.g._llm_failure_last["deepseek"]["code"], "content_filtered")
        # 熔断状态被撤了，这是对的（要能恢复）。
        self.assertNotIn("deepseek", self.g._last_llm_failure)

    def test_snapshot_exposes_tally(self) -> None:
        self.g._note_llm_failure("deepseek", SENTENCE)
        row = self.g._provider_snapshot("deepseek", SimpleNamespace())
        self.assertEqual(row["failure_last_code"], "content_filtered")
        self.assertEqual(row["failures"], {"content_filtered": 1})
        self.assertIsNotNone(row["failure_last_at"])

    def test_digest_names_provider_code_count_and_age(self) -> None:
        self.clock.now = NOW
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.clock.now = NOW + 180
        row = self.g._provider_snapshot("deepseek", SimpleNamespace())
        digest = self.g._failure_digest(row)
        self.assertIn("最近失败", digest)
        self.assertIn("内容安全过滤", digest)
        self.assertIn("×2", digest)
        self.assertIn("3 分钟前", digest)

    def test_digest_says_just_now_for_fresh_failures(self) -> None:
        self.g._note_llm_failure("deepseek", SENTENCE)
        row = self.g._provider_snapshot("deepseek", SimpleNamespace())
        self.assertIn("刚刚", self.g._failure_digest(row))

    def test_health_detail_does_not_repeat_the_reason(self) -> None:
        # 旧写法会输出「上次：X，最近失败：X ×3」，同一个原因念三遍。
        self.g._note_llm_failure("deepseek", SENTENCE)
        detail = self.g.proactive_provider_health()["detail"]
        self.assertEqual(detail.count("上游内容安全过滤拒绝"), 1)

    def test_health_detail_reports_each_provider(self) -> None:
        self.g._note_llm_failure("deepseek", "Connection reset by peer")
        health = self.g.proactive_provider_health()
        self.assertIn("deepseek", health["detail"])
        self.assertIn("连接失败", health["detail"])

    def test_failure_summary_is_empty_without_tally(self) -> None:
        self.assertEqual(self.g.proactive_failure_summary(), "")

    def test_failure_summary_lists_real_reasons(self) -> None:
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.g._note_llm_failure("deepseek", SENTENCE)
        self.g._note_llm_failure("deepseek", SENTENCE)
        summary = self.g.proactive_failure_summary()
        self.assertIn("deepseek", summary)
        self.assertIn("内容安全过滤", summary)
        self.assertIn("×3", summary)
        # 这句是旧文案，必须彻底不许再出现。
        self.assertNotIn("超时/连接/5xx", summary)


class CircuitBehaviourUnchangedTest(unittest.TestCase):
    """3.0.7 只改显示：内容过滤仍按瞬时故障累计，阈值与 kind 一个都不动。"""

    def test_content_filtered_still_opens_transient_circuit(self) -> None:
        clock = _Clock()
        g = _health_generator(clock)
        for _ in range(int(gen.LLM_FAIL_STREAK_BEFORE_BACKOFF)):
            g._note_llm_failure("deepseek", SENTENCE)
        state = g.llm_circuit_state()["deepseek"]
        self.assertEqual(state["kind"], "transient")
        self.assertGreater(state["backoff_left"], 0.0)

    def test_health_says_filter_circuit_when_filtered(self) -> None:
        clock = _Clock()
        g = _health_generator(clock)
        for _ in range(int(gen.LLM_FAIL_STREAK_BEFORE_BACKOFF)):
            g._note_llm_failure("deepseek", SENTENCE)
        detail = g.proactive_provider_health()["detail"]
        self.assertIn("因内容过滤熔断中", detail)


class UnavailableNoteTest(unittest.TestCase):
    """LLM 不可用那句要照实说，取不到台账才回退旧句。"""

    def setUp(self) -> None:
        self.clock = _Clock()
        self.eng = _engine(self.clock)
        self.eng.cfg.proactive_provider_ids = ["deepseek", "gemini"]

    def test_note_names_real_reason(self) -> None:
        self.eng.generator = SimpleNamespace(
            proactive_failure_summary=lambda: "deepseek 上游内容安全过滤拒绝 ×3",
            llm_backoff_remaining=lambda scope="": 0.0,
        )
        note = self.eng._llm_unavailable_note("bid")
        self.assertTrue(note.startswith("LLM 不可用（"), note)
        self.assertIn("deepseek", note)
        self.assertIn("内容安全过滤", note)
        self.assertNotIn("超时/连接/5xx", note)

    def test_backoff_branch_keeps_reason(self) -> None:
        self.eng.generator = SimpleNamespace(
            proactive_failure_summary=lambda: "deepseek 上游内容安全过滤拒绝 ×3",
            llm_backoff_remaining=lambda scope="": 240.0,
        )
        note = self.eng._llm_unavailable_note("bid")
        self.assertIn("退避", note)
        self.assertIn("最近失败", note)
        self.assertIn("内容安全过滤", note)

    def test_fallback_sentence_is_unchanged(self) -> None:
        self.eng.generator = SimpleNamespace()
        note = self.eng._llm_unavailable_note("bid")
        self.assertEqual(
            note,
            "LLM 不可用（2 条 provider 调用失败：超时/连接/5xx 这类瞬时故障），本轮未发送",
        )


class StartupSummaryTest(unittest.TestCase):
    """启动摘要只读配置：让用户知道「为什么她不说话」。"""

    def setUp(self) -> None:
        self.clock = _Clock()
        self.eng = _engine(self.clock)

    def _configure(self, **cfg) -> None:
        for key, value in cfg.items():
            setattr(self.eng.cfg, key, value)
        self.eng.generator = SimpleNamespace(
            proactive_provider_health=lambda: {
                "ids": ["a/star-flash", "b/gemini"],
                "strict": True,
            },
        )

    def test_summary_explains_missing_routes(self) -> None:
        self._configure(
            special_care_targets=[],
            special_care_uids=["3881756548"],
            group_targets=[],
            memory_bridge_enabled=True,
            memory_tools_enabled=False,
        )
        joined = "\n".join(self.eng.startup_summary())
        self.assertIn("只读提示", joined)
        self.assertIn("special_care_targets：未配置", joined)
        self.assertIn("旧 UID 名单 1 个", joined)
        self.assertIn("group_targets：未配置", joined)
        self.assertIn("strict_proactive_provider：true", joined)
        self.assertIn("a/star-flash", joined)
        self.assertIn("记忆桥：开启", joined)

    def test_summary_reports_configured_targets(self) -> None:
        self._configure(
            special_care_targets=["3989477337:3881756548"],
            special_care_uids=[],
            group_targets=["3989477337:123456789"],
            memory_bridge_enabled=False,
            memory_tools_enabled=False,
        )
        joined = "\n".join(self.eng.startup_summary())
        self.assertIn("special_care_targets：1 条", joined)
        self.assertIn("group_targets：1 条", joined)
        self.assertIn("记忆桥：关闭", joined)

    def test_summary_survives_broken_generator(self) -> None:
        self.eng.generator = SimpleNamespace(
            proactive_provider_health=lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        joined = "\n".join(self.eng.startup_summary())
        self.assertTrue(joined.strip())
        self.assertIn("读不出来", joined)


class BackgroundPromptTest(unittest.TestCase):
    """背景卡：不进证据链这一点不变，但提示词要把「别复述」写死。"""

    def test_background_lines_are_unlabeled_and_marked_old(self) -> None:
        cards = [
            {"background": True, "title": "雨伞", "detail": "那天没带伞"},
            {"background": True, "title": "猫", "detail": "楼下的猫生了"},
            {"background": True, "title": "加班", "detail": "连着加了三天"},
            {"background": True, "title": "饺子", "detail": "吃了饺子"},
        ]
        lines = gen._background_card_lines(cards)
        self.assertLessEqual(len(lines), 3)
        self.assertTrue(all("旧事，只当印象" in line for line in lines))
        self.assertNotIn("[1]", lines[0])

    def test_background_intro_forbids_repeating_details(self) -> None:
        for phrase in ("不要复述原句", "不要说「刚才」", "不要给具体时间", "我记得之前那事"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, gen._BACKGROUND_BLOCK_INTRO)


def _group_ctx() -> dict:
    return {
        "now": NOW,
        "clock_offset": 0,
        "emoji": "unknown",
        "members": ["阿岚", "小周"],
        "recent": [
            {"name": "小周", "text": "外面下雨了"},
            {"name": "阿岚", "text": "今天降温了，记得加衣服"},
        ],
        "last_flow_text": "",
        "latest": {"name": "阿岚", "text": "今天降温了，记得加衣服"},
        "context_note": "",
        "addressed": "",
        "reason": "",
        "reply_to": {"name": "阿岚", "text": "今天降温了，记得加衣服"},
    }


class FlowPromptTest(unittest.TestCase):
    """心流收紧只改表达：仍是「心里接住」，出口仍是「接不上就答 NO」。"""

    def _prompt(self, mode: str) -> str:
        fake = SimpleNamespace(cfg=SocialConfig())
        built = gen.MessageGenerator._compose_group(
            fake, mode, _group_ctx(), "你是一个普通人。", 300
        )
        self.assertIsNotNone(built)
        return built[0]

    def test_flow_prompt_says_catch_it_inward(self) -> None:
        prompt = self._prompt("flow")
        self.assertIn("你是在心里接住这个人刚才那一句", prompt)
        self.assertIn("不要称呼对方名字", prompt)
        self.assertIn("接不上就答 NO", prompt)

    def test_icebreak_prompt_is_untouched(self) -> None:
        prompt = self._prompt("icebreak")
        self.assertNotIn("你是在心里接住这个人刚才那一句", prompt)


if __name__ == "__main__":
    unittest.main()
