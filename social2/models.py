# -*- coding: utf-8 -*-
"""数据模型。纯 dataclass，不含任何 I/O。

与 SPEC 对齐，并保留旧 state 的字段兼容：
- Session 对应 state["bots"][bid]["users"][uid]
- Evidence 对应 anchors 条目（新增 id 字段，旧数据迁移时按内容哈希补）
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional, Tuple

EVIDENCE_KINDS = ("msg", "promise", "memory", "life")
JOB_KINDS = ("dialogue", "care", "temp")

# 作业状态机（SPEC 第 5 条）：pending → ready → sent / deferred → expired
STATE_PENDING = "pending"
STATE_READY = "ready"
STATE_SENT = "sent"
STATE_DEFERRED = "deferred"
STATE_EXPIRED = "expired"


@dataclass(frozen=True)
class Evidence:
    """一条可被引用的事实。ref 指回原始消息/记忆 id，没有 ref 的由头不允许进入素材池。"""

    id: str
    umo: str
    kind: str
    text: str
    ref: str = ""
    created_at: float = 0.0
    ttl: float = 0.0
    weight: float = 1.0

    def is_fresh(self, now: float) -> bool:
        return self.ttl <= 0 or (now - self.created_at) < self.ttl

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "umo": self.umo, "kind": self.kind, "text": self.text,
            "ref": self.ref, "created_at": self.created_at, "ttl": self.ttl,
            "weight": self.weight,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Evidence":
        return cls(
            id=str(d.get("id") or ""), umo=str(d.get("umo") or ""),
            kind=str(d.get("kind") or "msg"), text=str(d.get("text") or ""),
            ref=str(d.get("ref") or ""), created_at=float(d.get("created_at") or 0.0),
            ttl=float(d.get("ttl") or 0.0), weight=float(d.get("weight") or 1.0),
        )

    @classmethod
    def from_legacy(cls, anchor: Dict[str, Any], umo: str, idx: int) -> "Evidence":
        """旧 anchors 条目 → Evidence。旧的没有 id 也没有 ref，用内容+due 生成稳定 id，
        ref 留空并在 kind 上降级为 msg —— 这样它们仍然可被消费，但面板会显示"无来源"，
        促使后续只用有 ref 的由头。"""
        import hashlib
        about = str(anchor.get("about") or "")
        due = anchor.get("due") or 0.0
        raw = f"{umo}:{about}:{due}:{idx}".encode("utf-8")
        eid = "legacy-" + hashlib.sha1(raw).hexdigest()[:12]
        return cls(id=eid, umo=umo, kind="msg", text=about,
                   ref="", created_at=float(due or 0.0), ttl=0.0)


@dataclass
class Session:
    umo: str
    last_user_at: float = 0.0
    last_bot_at: float = 0.0
    last_proactive_at: float = 0.0
    silent_streak: int = 0
    budget_used_today: int = 0
    enabled: bool = True
    is_group: bool = False
    mentioned: bool = False
    cold_window: bool = False


@dataclass
class Job:
    id: str
    umo: str
    kind: str = "dialogue"
    due_at: float = 0.0
    expire_at: float = 0.0
    intent: str = ""
    evidence_ids: Tuple[str, ...] = ()
    state: str = STATE_PENDING
    attempts: int = 0
    created_by: str = "scheduler"
    trace: List[Dict[str, Any]] = field(default_factory=list)

    def ready_if_due(self, now: float) -> "Job":
        if self.state == STATE_PENDING and now >= self.due_at:
            return replace(self, state=STATE_READY)
        return self

    def defer(self, now: float, minutes: float, code: str = "") -> "Job":
        """拦截 → deferred。**不释放素材**（SPEC 第 5 条的核心）。"""
        attempts = self.attempts + 1
        rec = {"at": now, "code": code, "attempts": attempts}
        if attempts >= 3:
            return replace(self, state=STATE_EXPIRED, attempts=attempts,
                           trace=self.trace + [rec], intent=self.intent,
                           expire_at=now)
        return replace(self, state=STATE_DEFERRED, attempts=attempts,
                       due_at=now + minutes * 60.0, trace=self.trace + [rec])

    def wake(self) -> "Job":
        return replace(self, state=STATE_READY)

    def mark_sent(self, now: float, text: str, next_minutes: float = 0.0) -> "Job":
        rec = {"at": now, "code": "sent", "attempts": self.attempts, "text": text}
        return replace(self, state=STATE_SENT, trace=self.trace + [rec],
                       due_at=now + max(0.0, next_minutes) * 60.0)
