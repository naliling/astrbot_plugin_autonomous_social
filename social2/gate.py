# -*- coding: utf-8 -*-
"""闸门：8 条，顺序固定，纯函数。

返回 GateResult(ok, code, minutes)。ok=False 表示这一轮否决。
**注意**：否决只写 trace 与 deferred，不释放 evidence（见 models.Job.defer）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from .models import Job, Session

# 顺序即判定顺序，面板按这个顺序展示否决分布
GATE_ORDER = (
    "disabled",      # 最先：关掉的会话不该进任何计算
    "quiet_hours",   # 其次：半夜连素材都不用算（v0.1.1，回放里 8448 次空转）
    "budget",
    "no_evidence",   # 素材为空比间隔更根本
    "recent_reply",
    "unanswered_streak",
    "too_soon",
    "group_not_addressed",
)

RECENT_REPLY_SECONDS = 90.0
MIN_INTERVAL_MINUTES = 30.0
JITTER_RATIO = 0.2
STREAK_HALVE_AT = 2


@dataclass(frozen=True)
class GateResult:
    ok: bool
    code: str = ""
    minutes: float = 0.0
    detail: str = ""


def _local_hour(now: float) -> int:
    return int(time.localtime(now).tm_hour)


def in_quiet(now: float, start: int, end: int) -> bool:
    """跨午夜安全；start==end 视为不设免打扰。"""
    if start == end:
        return False
    h = _local_hour(now)
    if start < end:
        return start <= h < end
    return h >= start or h < end


def _jitter_min_interval(job: Job) -> float:
    """抖动要从作业 id 派生，不能读 random —— 否则同一份回放跑两次结论不同。"""
    h = abs(hash(job.id)) % 1000
    ratio = 1.0 + (JITTER_RATIO * (h / 500.0 - 1.0))
    return MIN_INTERVAL_MINUTES * ratio


def evaluate(job: Job, sess: Session, now: float, *, quiet_start: int = 23,
             quiet_end: int = 7, daily_cap: int = 6,
             breakers_ok: bool = True, evidence_count: int = 0) -> GateResult:
    """按 GATE_ORDER 逐条判定，第一个不通过的返回。"""
    if not sess.enabled:
        return GateResult(False, "disabled", 0.0, "会话关闭")
    if in_quiet(now, quiet_start, quiet_end):
        return GateResult(False, "quiet_hours", 0.0, f"{quiet_start}:00-{quiet_end}:00")
    if not breakers_ok:
        return GateResult(False, "budget", 30.0, "发送熔断中")
    if sess.budget_used_today >= daily_cap:
        return GateResult(False, "budget", 60.0, f"今日已发 {sess.budget_used_today}/{daily_cap}")

    if evidence_count <= 0:
        return GateResult(False, "no_evidence", 15.0, "没有可用的素材")

    if sess.last_user_at and (now - sess.last_user_at) < RECENT_REPLY_SECONDS:
        return GateResult(False, "recent_reply", 5.0, "TA 刚说完")

    if sess.last_proactive_at:
        gap = now - sess.last_proactive_at
        need = _jitter_min_interval(job) * 60.0
        if sess.silent_streak >= STREAK_HALVE_AT:
            need *= 2.0
        if gap < need:
            return GateResult(False, "too_soon", (need - gap) / 60.0,
                              f"距上次 {gap/60:.0f} 分钟，需要 {need/60:.0f}")

    if sess.is_group and not sess.mentioned and not sess.cold_window:
        return GateResult(False, "group_not_addressed", 10.0, "群里没提到她")

    return GateResult(True, "", 0.0, "")
