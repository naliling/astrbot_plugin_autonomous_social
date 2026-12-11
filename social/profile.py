# -*- coding: utf-8 -*-
"""关系档案（v4.3.9）：一个人一份，ASC 自己维护，不依赖记忆插件。

为什么要有
----------
线上 554 条记录里只有 38 个存了 conversation，人均 0.5 条——对绝大多数人，
她每次都从零开工。缺的不是「记忆插件没开」，是**她自己没有记过任何东西**。
memory_companion 那 628 MB 记的是它自己的摘要流水，不是「我们俩是怎么开始的」。

档案里只放她真的会用的四件事：
- started_at：第一次说话是什么时候（「认识多久了」）
- first_topic：第一次聊的是什么（「最早那回你说的……」）
- milestones：她自己记下的少数几件事（最多 7 条，带时间）
- turns：说过多少来回

边界
----
- 只在 state.json 的 user dict 下挂一个 `_profile`，不新增文件、不新增依赖。
- record / read 都不读时钟，now 由调用方给，便于测试固定时间。
- 不做摘要生成、不调 LLM：记的是原话片段，不是模型重写过的结论。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List

MAX_MILESTONES = 7
GIST_MAX = 60
TOPIC_MIN_CHARS = 4

_FILLER = re.compile(
    r"^(在吗|在不在|最近怎么样|忙吗|睡了吗|晚安|早安|好|嗯|哦|哈+|呵+|在|hi|hello)$",
    re.I,
)


def empty() -> Dict[str, Any]:
    return {"started_at": 0.0, "first_topic": "", "milestones": [], "turns": 0}


def profile_of(user: Dict[str, Any]) -> Dict[str, Any]:
    """取档案，坏了就当空的——外部输入，不能因为一个字段怪就把主动消息停掉。"""
    raw = user.get("_profile") if isinstance(user, dict) else None
    if not isinstance(raw, dict):
        return empty()
    out = empty()
    try:
        out["started_at"] = float(raw.get("started_at") or 0.0)
    except (TypeError, ValueError):
        pass
    out["first_topic"] = str(raw.get("first_topic") or "")[:GIST_MAX]
    try:
        out["turns"] = int(raw.get("turns") or 0)
    except (TypeError, ValueError):
        pass
    rows = raw.get("milestones")
    if isinstance(rows, list):
        out["milestones"] = [r for r in rows if isinstance(r, dict) and r.get("text")][-MAX_MILESTONES:]
    return out


def record_incoming(user: Dict[str, Any], text: str, now: float,
                    *, keep: bool = False) -> bool:
    """对方说了话：补开场信息、数回合，必要时记一条里程碑。返回是否可写回。"""
    if not isinstance(user, dict):
        return False
    p = profile_of(user)
    text = str(text or "").strip()
    if not p["started_at"]:
        p["started_at"] = float(now or 0.0)
    if len(text) >= TOPIC_MIN_CHARS and not _FILLER.match(text):
        if not p["first_topic"]:
            p["first_topic"] = text[:GIST_MAX]
        if keep:
            rows = [r for r in p["milestones"] if r.get("text") != text[:GIST_MAX]]
            rows.append({"at": float(now or 0.0), "text": text[:GIST_MAX]})
            p["milestones"] = rows[-MAX_MILESTONES:]
    p["turns"] = int(p["turns"]) + 1
    user["_profile"] = p
    return True


def gist_line(user: Dict[str, Any]) -> str:
    """给生成侧读的一行：认识多久 + 最早聊过什么 + 最近记下的事。没有就返回空串。"""
    p = profile_of(user)
    if not p["started_at"] and not p["milestones"]:
        return ""
    parts: List[str] = []
    if p["started_at"]:
        parts.append(f"你们认识于 {_fmt_day(p['started_at'])}，说过 {p['turns']} 来回")
    if p["first_topic"]:
        parts.append(f"最早那次她说的是「{p['first_topic']}」")
    if p["milestones"]:
        latest = p["milestones"][-1]
        parts.append(f"最近记下的一件：{latest.get('text')}")
    return "；".join(parts)


def _fmt_day(ts: float) -> str:
    try:
        lt = time.localtime(float(ts))
    except Exception:
        return "很久以前"
    return f"{lt.tm_year}年{lt.tm_mon}月{lt.tm_mday}日"
