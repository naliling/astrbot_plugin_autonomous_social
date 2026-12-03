"""v3.0.4：群闸原因码三层对照表不得与源码漂移。

群侧拦截在源码里写内部码（group_binding），落账时归一成展示码
（group.binding），同一串又直接当计数 key。三处必须一致，否则用户拿状态页
看到的码回源码搜不到。这里锁死：调用点数量与集合、归一化结果、README 表格
覆盖，任何一处漂移都会让测试红。
"""
from __future__ import annotations

import logging
import re
import sys
import types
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
    api.logger = logging.getLogger("autonomous_social_v304_test")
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

from social.engine import _group_gate_block  # noqa: E402

ENGINE = PLUGIN_ROOT / "social" / "engine.py"
README = PLUGIN_ROOT / "README.md"

# 内部码（调用点写法） -> 展示码 / 计数 key
CODES = {
    # 心流接话 4 处
    "group_flow_binding": "group.flow_binding",
    "group_flow_isolated": "group.flow_isolated",
    "group_flow_cross_bot_gap": "group.flow_cross_bot_gap",
    "group_flow_quota": "group.flow_quota",
    # 破冰 / 起话头 12 处
    "group_chat_off": "group.chat_off",
    "send_breaker": "group.send_breaker",
    "group_cross_bot_gap": "group.cross_bot_gap",
    "group_binding": "group.binding",
    "group_proactive_gap": "group.proactive_gap",
    "no_material": "group.no_material",
    "generate_empty": "group.generate_empty",
    "plan_empty": "group.plan_empty",
    "segment_cap": "group.segment_cap",
    "verify_error": "group.verify_error",
    "verify_rejected": "group.verify_rejected",
    "dedup_rejected": "group.dedup_rejected",
}

CALL_RE = re.compile(r'_group_gate_block\(\s*self,\s*"([a-z_.]+)"')
# 只认原因码表：第一列无点（内部码），第二列必须是 group. 开头的展示码。
ROW_RE = re.compile(r"^\|\s*`([a-z_]+)`\s*\|\s*`(group\.[a-z_.]+)`\s*\|", re.M)


class _State:
    def __init__(self):
        self.calls = []
        self.groups = {}

    def note_group_block(self, bid, gid, code, text, *, mode="", now=0.0):
        self.calls.append((bid, gid, code, mode))
        rec = {"code": code, "text": text, "mode": mode, "at": now}
        slot = self.groups.setdefault((bid, gid), {})
        slot["last_block"] = rec
        if str(mode or "") == "flow":
            slot["last_flow_block"] = dict(rec)


class _Engine:
    def __init__(self):
        self.logs = []
        self.notes = []
        self.state = _State()

    def log(self, text):
        self.logs.append(text)

    def _note_blocked(self, code, text, **detail):
        self.notes.append(code)

    def _time(self):
        return 1700000000.0


def test_call_sites_and_codes_match_the_table():
    got = CALL_RE.findall(ENGINE.read_text(encoding="utf-8"))
    assert len(got) == 16, got
    assert sorted(got) == sorted(CODES), got
    assert len(set(got)) == 16


def test_internal_codes_normalize_to_display_codes():
    for internal, display in CODES.items():
        eng = _Engine()
        assert _group_gate_block(eng, internal, "x", bid="b", gid="g", mode="icebreak", now=1.0) is False
        assert eng.notes == [display], (internal, eng.notes)
        assert eng.state.groups[("b", "g")]["last_block"]["code"] == display
        assert "last_flow_block" not in eng.state.groups[("b", "g")]


def test_only_flow_mode_writes_the_flow_record():
    eng = _Engine()
    _group_gate_block(eng, "group_flow_quota", "x", bid="b", gid="g", mode="flow", now=2.0)
    slot = eng.state.groups[("b", "g")]
    assert slot["last_block"]["code"] == "group.flow_quota"
    assert slot["last_flow_block"]["code"] == "group.flow_quota"
    assert slot["last_flow_block"]["mode"] == "flow"


def test_readme_table_lists_every_code_once():
    rows = ROW_RE.findall(README.read_text(encoding="utf-8"))
    assert len(rows) == 16, rows
    assert dict(rows) == CODES
