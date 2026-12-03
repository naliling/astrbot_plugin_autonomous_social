"""Private proactive routing: rules are explicit and never infer a role from a UID."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Tuple


_PLACEHOLDERS = frozenset({"", "default", "10000001", "unknown_selfid"})


def usable_account(bot_id: Any) -> bool:
    """Old placeholder buckets can be inspected, but must not send."""
    return str(bot_id or "").strip().lower() not in _PLACEHOLDERS


def session_instance(umo: Any) -> str:
    """The exact AstrBot instance prefix, not a platform type or a display-name alias."""
    value = str(umo or "").strip()
    head, sep, tail = value.partition(":")
    if not sep:
        head, sep, tail = value.partition("!")
    return head.strip() if sep and tail else ""


@dataclass(frozen=True)
class CareTarget:
    kind: str
    identity: str
    instance: str
    uid: str


def parse_care_targets(raw: Any) -> tuple[CareTarget, ...]:
    """Read bot_id:uid, bot:id[:instance]:uid or persona:id[:instance]:uid."""
    lines = [raw] if isinstance(raw, str) else raw if isinstance(raw, (list, tuple)) else []
    targets = {}
    for line in lines:
        if not isinstance(line, str):
            continue
        for item in line.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",").split(","):
            parts = [x.strip() for x in item.replace("：", ":").split(":")]
            if not all(parts):
                continue
            if len(parts) == 2 and parts[0] not in {"bot", "persona"}:
                kind, who, instance, uid = "bot", parts[0], "", parts[1]
            elif len(parts) in (3, 4) and parts[0] in {"bot", "persona"}:
                kind, who, uid = parts[0], parts[1], parts[-1]
                instance = parts[2] if len(parts) == 4 else ""
            else:
                continue
            if kind == "bot" and not usable_account(who):
                continue
            target = CareTarget(kind, who, instance, uid)
            targets[target] = None
    return tuple(targets)


def care_route(raw: Any, *, bid: str, persona_id: str, instance: str, uid: str) -> str:
    """Return owner, other, conflict, or unbound. Instance-specific rules win."""
    entries = [row for row in parse_care_targets(raw) if row.uid == uid]
    exact = [row for row in entries if row.instance and row.instance == instance]
    matches = exact or [row for row in entries if not row.instance]
    if not matches:
        # An undetermined instance could be a pinned address, so do not guess.
        return "other" if entries and not instance else "unbound"
    if len(matches) != 1:
        return "conflict"
    row = matches[0]
    current = bid if row.kind == "bot" else persona_id
    return "owner" if usable_account(bid) and row.identity == current else "other"



@dataclass(frozen=True)
class GroupTarget:
    kind: str
    identity: str
    instance: str
    gid: str


def parse_group_targets(raw: Any) -> tuple[GroupTarget, ...]:
    """Read bot_id:gid, bot:id[:instance]:gid or persona:id[:instance]:gid.

    Same syntax family as parse_care_targets, but the last field is a group id
    instead of a private uid. An empty list means "no group binding at all"
    (every role may open in every group), which is what upgrades see.
    """
    lines = [raw] if isinstance(raw, str) else raw if isinstance(raw, (list, tuple)) else []
    targets = {}
    for line in lines:
        if not isinstance(line, str):
            continue
        for item in line.replace("，", ",").replace("；", ",").replace(";", ",").replace("\n", ",").split(","):
            parts = [x.strip() for x in item.replace("：", ":").split(":")]
            if not all(parts):
                continue
            if len(parts) == 2 and parts[0] not in {"bot", "persona"}:
                kind, who, instance, gid = "bot", parts[0], "", parts[1]
            elif len(parts) in (3, 4) and parts[0] in {"bot", "persona"}:
                kind, who, gid = parts[0], parts[1], parts[-1]
                instance = parts[2] if len(parts) == 4 else ""
            else:
                continue
            if kind == "bot" and not usable_account(who):
                continue
            target = GroupTarget(kind, who, instance, gid)
            targets[target] = None
    return tuple(targets)


def describe_group_targets(raw: Any) -> tuple[str, ...]:
    """v3.0.3：把 group_targets 每条规则说成人话，给「群社交状态」用。

    状态页原来只写「已配置 2 条」，等于没说：不知道哪条管哪个群、有没有写实例。
    这里只解析不执行，persona 规则不解析（那要 await），直接标明「运行期解析」。
    """
    out = []
    for t in parse_group_targets(raw):
        who = ("账号 " + t.identity) if t.kind == "bot" else ("角色 " + t.identity + "（运行期解析）")
        inst = ("，实例 " + t.instance) if t.instance else "，任意实例"
        out.append(f"{who}{inst} → 群 {t.gid}")
    return tuple(out)


def describe_care_targets(raw: Any) -> tuple[str, ...]:
    """v3.0.5：把 special_care_targets 每条规则说成人话，给「/配置自检」用。

    只解析不执行：persona 规则要运行期才能解析成具体账号，这里如实标出来，
    不假装已经知道是谁在发。
    """
    out = []
    for t in parse_care_targets(raw):
        who = ("账号 " + t.identity) if t.kind == "bot" else ("角色 " + t.identity + "（运行期解析）")
        inst = ("，实例 " + t.instance) if t.instance else "，任意实例"
        out.append(f"{who}{inst} → 私聊 {t.uid}")
    return tuple(out)


def describe_group_targets_for(raw: Any, gid: str) -> tuple[str, ...]:
    """只挑指向这一个群的规则，给「/群闸自检」说清「凭什么放行 / 凭什么拦下」。

    不带群号：调用方已经说了在查哪个群；带群号反而把一行挤成两行。
    """
    want = str(gid or "")
    out = []
    for t in parse_group_targets(raw):
        if t.gid != want:
            continue
        who = ("账号 " + t.identity) if t.kind == "bot" else ("角色 " + t.identity + "（运行期解析）")
        inst = ("，实例 " + t.instance) if t.instance else "，任意实例"
        out.append(f"{who}{inst}")
    return tuple(out)


def group_route_preview(raw: Any, *, bid: str, gid: str) -> str:
    """v3.0.3：不解析 persona 的**粗判**，给只能同步执行的状态页用。

    返回 open / conflict / owner_bot / persona_rule / other：
    - open：没配 group_targets，任何角色都能主动；
    - conflict：同一个群被两条以上不同规则指向，运行时谁都不发；
    - owner_bot：本角色账号 ID 精确命中（不用 persona 就能确定放行）；
    - persona_rule：命中的是角色规则，运行时还要解析 persona 才能定；
    - other：这个群绑给了别的账号/角色。

    只是预览：真正放行与否由 engine._group_binding_block 运行期判定，
    实例优先、persona 归属这些细节以它为准。
    """
    targets = [t for t in parse_group_targets(raw) if t.gid == str(gid or "")]
    if not targets:
        return "open"
    ids = {(t.kind, t.identity) for t in targets}
    if len(ids) > 1:
        return "conflict"
    kind, who = next(iter(ids))
    if kind == "bot":
        return "owner_bot" if who == str(bid or "") else "other"
    return "persona_rule"


def group_route(
    raw: Any, *, bid: str, persona_id: str, instance: str, gid: str
) -> str:
    """Return open, owner, other, conflict, or unbound for one group.

    open     -- group_targets is empty: no binding configured, keep old behaviour.
    owner    -- this role is the one bound to the group.
    other    -- another known role is bound; this one must stay quiet.
    conflict -- more than one role claims the group: refuse instead of guessing.
    unbound  -- bindings exist, but none mentions this group.
    """
    rows = parse_group_targets(raw)
    if not rows:
        return "open"

    entries = [row for row in rows if row.gid == gid]
    if not entries:
        return "unbound"
    exact = [row for row in entries if row.instance and row.instance == instance]
    matches = exact or [row for row in entries if not row.instance]
    if not matches:
        return "other" if entries and not instance else "unbound"
    if len(matches) != 1:
        return "conflict"
    row = matches[0]
    current = bid if row.kind == "bot" else persona_id
    return "owner" if usable_account(bid) and row.identity == current else "other"


# ---------------------------------------------------------------------------
# v3.0.8：角色联系权限矩阵（只管「能不能主动联系」，不管普通回复）
# ---------------------------------------------------------------------------

CARE_LEVELS: Tuple[str, ...] = ("allowed", "preferred", "reply_only", "blocked", "quiet")

# 未命中用空串，不用 None：None 在配置里另有「显式空」的含义，混用会分不清。
ANY_CARE_LEVEL = ""

_CARE_LEVEL_ALIASES = {
    "allowed": "allowed",
    "allow": "allowed",
    "允许": "allowed",
    "preferred": "preferred",
    "prefer": "preferred",
    "优先": "preferred",
    "reply_only": "reply_only",
    "replyonly": "reply_only",
    "只回话": "reply_only",
    "blocked": "blocked",
    "block": "blocked",
    "禁止": "blocked",
    "quiet": "quiet",
    "静默": "quiet",
}

# 实例名是 AstrBot 的短标识（web / qq-main 之类），而 persona id 里可能带
# UUID；UUID 形如 8-4-4-4-12 的十六进制，必须排除，否则会被误当成实例名。
_UUID_SHAPE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_INSTANCE_SHAPE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,31}$")

_CARE_LIST_SEPARATORS = ("，", ",", "；", ";", "\n", "\r")


def _care_level(value: Any) -> str:
    key = str(value or "").strip().lower().replace("-", "_").replace(" ", "")
    return _CARE_LEVEL_ALIASES.get(key, "")


def _looks_like_instance(part: str) -> bool:
    return bool(_INSTANCE_SHAPE.match(part)) and not _UUID_SHAPE.match(part)


@dataclass(frozen=True)
class CareRule:
    kind: str  # "bot" | "persona"
    identity: str
    instance: str  # "" 表示未限定实例
    uid: str
    level: str
    text: str  # 规则原文，状态页显示冲突时要照抄


def _care_items(raw: Any):
    """把 raw 摊平成单条规则字符串；None / %None / 非字符串一律跳过。"""
    if isinstance(raw, str):
        lines = [raw]
    elif isinstance(raw, (list, tuple)):
        lines = list(raw)
    else:
        lines = []
    for line in lines:
        if not isinstance(line, str):
            continue
        if line.strip().lower() == "%none":
            continue
        normalized = line
        for sep in _CARE_LIST_SEPARATORS:
            normalized = normalized.replace(sep, ",")
        for item in normalized.split(","):
            yield item


def _parse_care_rule(item: str) -> "CareRule | None":
    """从右往左：=级别 → 目标 UID → (实例) → 身份，persona id 可以带冒号。"""
    text = item.strip()
    if not text:
        return None
    if "=" not in text and "＝" not in text:
        return None
    head, _, level_raw = text.replace("＝", "=").rpartition("=")
    level = _care_level(level_raw)
    if not level:
        return None
    parts = [p.strip() for p in head.replace("：", ":").split(":")]
    if len(parts) < 2 or not all(parts):
        return None
    uid = parts[-1]
    rest = parts[:-1]
    kind = "bot"
    if rest[0].lower() in ("bot", "persona"):
        kind = rest[0].lower()
        rest = rest[1:]
    if not rest:
        return None
    if len(rest) >= 2 and _looks_like_instance(rest[-1]):
        instance = rest[-1]
        identity = ":".join(rest[:-1])
    else:
        instance = ""
        identity = ":".join(rest)
    if not identity or not uid:
        return None
    if kind == "bot" and not usable_account(identity):
        return None
    return CareRule(kind, identity, instance, uid, level, text)


def parse_care_policy(raw: Any) -> Tuple[CareRule, ...]:
    """解析权限矩阵；非法条目只跳过，不抛异常，原文留在 CareRule.text。"""
    seen = {}
    for item in _care_items(raw):
        rule = _parse_care_rule(item)
        if rule is None:
            continue
        key = (rule.kind, rule.identity, rule.instance, rule.uid, rule.level)
        if key in seen:
            continue
        seen[key] = rule
    return tuple(seen.values())


@dataclass(frozen=True)
class CarePolicy:
    level: str
    rule_text: str
    conflict: Tuple[str, ...]
    source: str
    # level == "" 表示这次调用没有被矩阵约束（空配置 / 没有命中）


def care_policy_for(
    raw: Any, *, bid: str, persona_id: str, instance: str, uid: str
) -> CarePolicy:
    """判定一次主动联系是否有权限；实例精确规则优先，冲突时拒绝而不是猜。"""
    rules = parse_care_policy(raw)
    if not rules:
        return CarePolicy(ANY_CARE_LEVEL, "", (), "empty")
    want = str(uid or "")
    entries = [row for row in rules if row.uid == want]
    exact = [row for row in entries if row.instance and row.instance == instance]
    # 和 care_route 一样：有实例规则就不再回落到通配规则，避免「别人的实例规则」
    # 悄悄放行本角色。
    pool = exact or [row for row in entries if not row.instance]
    current = {"bot": str(bid or ""), "persona": str(persona_id or "")}
    matched = [
        row
        for row in pool
        if row.identity == current[row.kind]
        and (row.kind != "bot" or usable_account(bid))
    ]
    if not matched:
        return CarePolicy(ANY_CARE_LEVEL, "", (), "unmatched")
    levels = {row.level for row in matched}
    if len(levels) > 1:
        return CarePolicy(ANY_CARE_LEVEL, "", tuple(row.text for row in matched), "conflict")
    return CarePolicy(next(iter(levels)), matched[0].text, (), "rule")


def describe_care_policy_for(
    raw: Any, *, bid: str, uid: str, persona_id: str = "", instance: str = ""
) -> Tuple[str, ...]:
    """给 /配置自检 用：说清这次命中哪条、还是压根没配、还是规则打架。"""
    rules = parse_care_policy(raw)
    if not rules:
        return ("未配置权限矩阵（全部按旧行为）",)
    policy = care_policy_for(
        raw, bid=bid, persona_id=persona_id, instance=instance, uid=uid
    )
    if policy.source == "conflict":
        lines = ["⚠ 规则冲突：以下规则同时命中且级别不同，已阻止本次主动联系"]
        lines.extend("  · " + text for text in policy.conflict)
        return tuple(lines)
    if not policy.level:
        return ("未命中任何矩阵规则（按旧行为：允许主动）",)
    return ("等级 " + policy.level + " ← " + policy.rule_text,)
