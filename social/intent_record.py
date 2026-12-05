"""每一次「她为什么说话 / 为什么没说话」的中文记录。

用户的原话是「任意一次没发，都要能用中文查到主因」。在此之前，这件事只有
`_gate_trace`（64 条环形缓冲、只有原因码和一段内部文案）和日志（默认关）——
面板上看到的是「本轮 0 人可发」，但没人说得清是「她太累」「还在等回话」还是
「模型说这次别说」。

这里只做一件事：把每一次裁决写成人能读懂的一行，环形保留最近 200 条。

设计边界（重要）：
- **只记录，不判定**。本模块的任何函数都不返回「能不能发」，也不改变调用方
  的返回值。记录失败一律吞掉，绝不让记账把一条该发的消息拦下来。
- 不写日志。日志量按人按轮爆炸，用户真正要看的是「最近 20 条」。
- 中文翻译在 `describe()` 一处收口：写记录的人只放结构化字段，措辞不散落在
  十几个调用点里，改文案只改这里。

字段（一条 = 一次裁决）：
    at       时间戳（秒）
    bid      会话/角色
    uid      对方
    umo      会话来源
    intent   这次想说的由头（人话，例如「刚看完那部片子」）
    category 意图类别码（greet / promise / continue / impulse 等）
    score    候选分（有就记，没有留 None）
    action   considered / sent / blocked / vetoed / empty / impulse
    code     机器码（闸门码、失败码）
    detail   中文原话（为什么被拦、模型说了什么）
    text     真发出去的那句（最多 80 字，便于对照）
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

KEY = "intent_records"
MAX_RECORDS = 200
TEXT_PREVIEW = 80

ACTION_LABELS = {
    "considered": "进候选",
    "impulse": "任性开口",
    "sent": "发了",
    "blocked": "没发",
    "vetoed": "模型说别发",
    "empty": "没写出来",
}

# 这些动作是「她本来想说话，但最后没说成」，查询时排在前面。
_FAILED_ACTIONS = ("blocked", "vetoed", "empty")


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _rows_of(state: Any) -> List[Dict[str, Any]]:
    """取记录表。永远返回列表：state 形状不对时给空表，不抛。"""
    try:
        data = getattr(state, "data", None)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    rows = data.get(KEY)
    if not isinstance(rows, list):
        return []
    return rows


def record(
    state: Any,
    *,
    action: str,
    bid: str = "",
    uid: str = "",
    umo: str = "",
    intent: str = "",
    category: str = "",
    score: Optional[float] = None,
    code: str = "",
    detail: str = "",
    text: str = "",
    at: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """写一条裁决。**永不抛**：记账失败不能影响发送。"""
    try:
        data = getattr(state, "data", None)
        if not isinstance(data, dict):
            return None
        rows = data.get(KEY)
        if not isinstance(rows, list):
            rows = []
        try:
            ts = float(at) if at else time.time()
        except (TypeError, ValueError):
            ts = time.time()
        row = {
            "at": ts,
            "bid": _clip(bid, 64),
            "uid": _clip(uid, 64),
            "umo": _clip(umo, 160),
            "intent": _clip(intent, 120),
            "category": _clip(category, 32),
            "score": None if score is None else round(float(score), 3),
            "action": _clip(action, 16) or "considered",
            "code": _clip(code, 40),
            "detail": _clip(detail, 200),
            "text": _clip(text, TEXT_PREVIEW),
        }
        rows.append(row)
        # 环形：只留最近 MAX_RECORDS 条。旧记录没有留存价值（用户要看的是「刚刚」），
        # 但也不能一次清空——状态文件是用户排查问题的唯一现场。
        if len(rows) > MAX_RECORDS:
            rows = rows[-MAX_RECORDS:]
        data[KEY] = rows
        mark = getattr(state, "mark_dirty", None)
        if callable(mark):
            mark()
        return row
    except Exception:
        return None


def rows(
    state: Any,
    *,
    limit: int = 20,
    bid: str = "",
    uid: str = "",
    only_failed: bool = False,
) -> List[Dict[str, Any]]:
    """取最近 N 条（新的在前）。bid/uid 非空时只取该对象。"""
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    if limit <= 0:
        limit = 20
    picked: List[Dict[str, Any]] = []
    for row in reversed(_rows_of(state)):
        if not isinstance(row, dict):
            continue
        if bid and str(row.get("bid") or "") != str(bid):
            continue
        if uid and str(row.get("uid") or "") != str(uid):
            continue
        if only_failed and str(row.get("action") or "") not in _FAILED_ACTIONS:
            continue
        picked.append(row)
        if len(picked) >= limit:
            break
    return picked


def _clock(at: Any) -> str:
    try:
        ts = float(at)
    except (TypeError, ValueError):
        return "--:--"
    if ts <= 0:
        return "--:--"
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(ts))
    except (OSError, ValueError):
        return "--:--"


def describe(row: Dict[str, Any]) -> str:
    """一条记录 → 一行中文。这是唯一的措辞收口点。"""
    if not isinstance(row, dict):
        return ""
    action = str(row.get("action") or "")
    label = ACTION_LABELS.get(action, action or "记录")
    when = _clock(row.get("at"))
    intent = str(row.get("intent") or "").strip()
    category = str(row.get("category") or "").strip()
    detail = str(row.get("detail") or "").strip()
    text = str(row.get("text") or "").strip()
    code = str(row.get("code") or "").strip()
    score = row.get("score")

    head = f"{when} {label}"
    if category:
        head += f"（{category}）"
    parts = [head]
    if intent:
        parts.append(f"由头「{intent}」")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        parts.append(f"分数 {score:g}")
    if action == "sent" and text:
        parts.append(f"说了「{text}」")
    elif action in ("blocked", "vetoed", "empty"):
        if detail:
            parts.append(f"卡在：{detail}")
        elif code:
            parts.append(f"卡在：{code}")
        if action != "empty" and text:
            parts.append(f"本来要说「{text}」")
    elif detail:
        parts.append(detail)
    return "｜".join(parts)


def report(
    state: Any,
    *,
    limit: int = 20,
    bid: str = "",
    uid: str = "",
    now: float = 0.0,
) -> str:
    """给 /asc 为什么 用的整段文本。没有任何记录也给出明确说明，不说「暂无」。"""
    picked = rows(state, limit=limit, bid=bid, uid=uid)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 20
    if not picked:
        return (
            "最近还没有裁决记录。\n"
            "说明：每轮心跳都会先给候选打分，再逐道闸门判定；只要这一轮真的走到过"
            "某个对象，这里就会出现一行。\n"
            "如果长时间一条都没有，通常是：①主动总开关关了；②没有绑定的会话；"
            "③心跳还没跑过一轮。"
        )
    lines = [f"最近 {min(limit, len(picked))} 条裁决（新的在前）："]
    for idx, row in enumerate(picked, 1):
        lines.append(f"{idx}. {describe(row)}")
    return "\n".join(lines)
