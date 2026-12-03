"""v3.0.8：角色联系权限矩阵的解析与命中判定。

这个文件钉住 social.identity 新增的 CARE_LEVELS / CareRule / CarePolicy /
parse_care_policy / care_policy_for / describe_care_policy_for：

- 语法 [bot:|persona:]<身份>[:<实例>]:<目标UID>=<级别>，级别支持英文与中文别名；
- persona id 本身可能含冒号，必须从右往左解析，不能按冒号位置硬切；
- 实例精确规则优先于未限定实例的规则；同一目标多级别并存时判冲突并拒绝；
- 空配置 / 未命中都返回空级别，交给旧行为；
- 旧的 special_care_targets 链路（parse_care_targets / care_route）行为不变。
"""

from __future__ import annotations

import logging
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
    api.logger = logging.getLogger("autonomous_social_v308_test")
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

from social import identity  # noqa: E402

BID = "3989477337"
OTHER_BID = "2625379556"
UID = "3881756548"
OTHER_UID = "3881756000"
PERSONA_ID = "persona-id:550e8400-e29b-41d4-a716-446655440000"


def _policy(raw, *, bid=BID, persona_id="", instance="qq-main", uid=UID):
    return identity.care_policy_for(
        raw, bid=bid, persona_id=persona_id, instance=instance, uid=uid
    )


def test_care_levels_constant_is_exact():
    assert identity.CARE_LEVELS == ("allowed", "preferred", "reply_only", "blocked", "quiet")
    assert identity.ANY_CARE_LEVEL == ""
    assert identity.ANY_CARE_LEVEL not in identity.CARE_LEVELS


def test_bare_bot_rule_hits_and_keeps_original_text():
    raw = BID + ":" + UID + "=preferred"
    rules = identity.parse_care_policy(raw)
    assert len(rules) == 1
    rule = rules[0]
    assert (rule.kind, rule.identity, rule.instance, rule.uid, rule.level) == (
        "bot",
        BID,
        "",
        UID,
        "preferred",
    )
    assert rule.text == raw
    policy = _policy(raw)
    assert policy.level == "preferred"
    assert policy.source == "rule"
    assert policy.rule_text == raw
    assert policy.conflict == ()


def test_explicit_bot_prefix_matches_bare_form():
    bare = _policy(BID + ":" + UID + "=reply_only")
    prefixed = _policy("bot:" + BID + ":" + UID + "=reply_only")
    assert bare.level == prefixed.level == "reply_only"
    assert identity.parse_care_policy("bot:" + BID + ":" + UID + "=reply_only")[0].instance == ""


def test_instance_qualified_rule_is_parsed_and_prioritised():
    raw = ["bot:" + BID + ":" + UID + "=allowed", "bot:" + BID + ":web:" + UID + "=quiet"]
    rules = identity.parse_care_policy(raw)
    assert [(r.instance, r.level) for r in rules] == [("", "allowed"), ("web", "quiet")]
    assert _policy(raw, instance="web").level == "quiet"
    assert _policy(raw, instance="qq-main").level == "allowed"


def test_persona_id_with_uuid_colon_is_one_identity():
    raw = "persona:" + PERSONA_ID + ":" + UID + "=blocked"
    rule = identity.parse_care_policy(raw)[0]
    assert rule.kind == "persona"
    assert rule.identity == PERSONA_ID
    assert rule.instance == ""
    assert _policy(raw, bid=OTHER_BID, persona_id=PERSONA_ID).level == "blocked"


def test_persona_id_with_angle_bracket_placeholder():
    raw = "persona:persona-id:<uuid>:" + UID + "=quiet"
    rule = identity.parse_care_policy(raw)[0]
    assert rule.identity == "persona-id:<uuid>"
    assert rule.instance == ""
    assert _policy(raw, persona_id="persona-id:<uuid>").level == "quiet"


def test_persona_with_explicit_instance_wins_over_generic():
    raw = [
        "persona:" + PERSONA_ID + ":" + UID + "=allowed",
        "persona:" + PERSONA_ID + ":web:" + UID + "=preferred",
    ]
    assert _policy(raw, persona_id=PERSONA_ID, instance="web").level == "preferred"
    assert _policy(raw, persona_id=PERSONA_ID, instance="qq-main").level == "allowed"


def test_chinese_level_aliases():
    cases = [("允许", "allowed"), ("优先", "preferred"), ("只回话", "reply_only"), ("禁止", "blocked"), ("静默", "quiet")]
    for alias, expected in cases:
        policy = _policy("bot:" + BID + ":" + UID + "=" + alias)
        assert policy.level == expected, alias
        assert policy.source == "rule"


def test_fullwidth_separators_are_accepted():
    policy = _policy(BID + "：" + UID + "＝优先")
    assert policy.level == "preferred"


def test_invalid_level_is_skipped_not_raised():
    assert identity.parse_care_policy("bot:" + BID + ":" + UID + "=maybe") == ()
    mixed = [BID + ":" + UID + "=preferred", BID + ":" + UID + "=maybe"]
    assert [r.level for r in identity.parse_care_policy(mixed)] == ["preferred"]


def test_junk_entries_are_skipped():
    raw = [
        None,
        123,
        "%None",
        "",
        "no equals sign",
        "bot::" + UID + "=allowed",
        ":=",
        "bot:" + BID + ":=",
    ]
    assert identity.parse_care_policy(raw) == ()
    assert identity.parse_care_policy(None) == ()
    assert identity.parse_care_policy([]) == ()
    assert identity.parse_care_policy(["%None"]) == ()


def test_comma_and_newline_split_into_separate_rules():
    raw = BID + ":" + UID + "=preferred\n" + OTHER_BID + ":" + OTHER_UID + "=quiet"
    assert len(identity.parse_care_policy(raw)) == 2
    raw2 = "bot:" + BID + ":" + UID + "=allowed，persona:" + PERSONA_ID + ":" + UID + "=blocked"
    assert len(identity.parse_care_policy(raw2)) == 2


def test_conflicting_levels_block_and_keep_raw_texts():
    first = "bot:" + BID + ":" + UID + "=preferred"
    second = "bot:" + BID + ":" + UID + "=quiet"
    policy = _policy([first, second])
    assert policy.level == ""
    assert policy.source == "conflict"
    assert policy.conflict == (first, second)
    assert policy.rule_text == ""


def test_same_level_rules_are_not_conflict_and_duplicates_collapse():
    raw = [BID + ":" + UID + "=preferred", BID + ":" + UID + "=preferred"]
    assert len(identity.parse_care_policy(raw)) == 1
    policy = _policy(raw)
    assert policy.level == "preferred"
    assert policy.conflict == ()


def test_uid_must_match_exactly():
    raw = "bot:" + BID + ":" + UID + "=blocked"
    assert _policy(raw, uid=OTHER_UID).level == ""
    assert _policy(raw, uid=OTHER_UID).source == "unmatched"
    assert _policy("bot:" + BID + ":" + UID + ":x=blocked").level == ""


def test_exact_instance_rule_for_another_bot_does_not_fall_back():
    raw = ["bot:" + OTHER_BID + ":web:" + UID + "=blocked", "bot:" + BID + ":" + UID + "=allowed"]
    policy = _policy(raw, instance="web")
    assert policy.level == ""
    assert policy.source == "unmatched"


def test_unusable_bot_id_never_matches():
    raw = "bot:" + BID + ":" + UID + "=allowed"
    for bad in ("", "default", "10000001", "unknown_selfid"):
        assert _policy(raw, bid=bad).level == ""


def test_empty_config_describe_and_policy():
    for empty in (None, [], ["%None"]):
        policy = identity.care_policy_for(empty, bid=BID, persona_id="", instance="web", uid=UID)
        assert policy.level == ""
        assert policy.source == "empty"
    assert identity.describe_care_policy_for(None, bid=BID, uid=UID) == (
        "未配置权限矩阵（全部按旧行为）",
    )


def test_unmatched_describe():
    raw = "bot:" + BID + ":" + OTHER_UID + "=blocked"
    assert identity.describe_care_policy_for(raw, bid=BID, uid=UID) == (
        "未命中任何矩阵规则（按旧行为：允许主动）",
    )


def test_hit_describe():
    raw = BID + ":" + UID + "=preferred"
    assert identity.describe_care_policy_for(raw, bid=BID, uid=UID, instance="web") == (
        "等级 preferred ← " + raw,
    )


def test_conflict_describe_starts_with_warning_and_lists_texts():
    first = "bot:" + BID + ":" + UID + "=preferred"
    second = "bot:" + BID + ":" + UID + "=blocked"
    lines = identity.describe_care_policy_for([first, second], bid=BID, uid=UID, instance="web")
    assert lines[0].startswith("⚠ 规则冲突：")
    assert any(first in line for line in lines)
    assert any(second in line for line in lines)


def test_old_care_targets_route_is_unchanged():
    raw = ["bot:" + BID + ":" + UID]
    targets = identity.parse_care_targets(raw)
    assert targets == (identity.CareTarget("bot", BID, "", UID),)
    assert identity.care_route(raw, bid=BID, persona_id="", instance="qq-main", uid=UID) == "owner"
    assert identity.care_route(raw, bid=OTHER_BID, persona_id="", instance="qq-main", uid=UID) == "other"
    # 旧链路不认识「=级别」：它会把这整段当成 uid，因此矩阵必须独立解析；
    # 对同一个真实 uid 查询时旧链路照旧返回 unbound，不会被矩阵语法带偏。
    legacy = identity.parse_care_targets([BID + ":" + UID + "=preferred"])
    assert legacy == (identity.CareTarget("bot", BID, "", UID + "=preferred"),)
    assert identity.care_route(
        [BID + ":" + UID + "=preferred"], bid=BID, persona_id="", instance="qq-main", uid=UID
    ) == "unbound"
