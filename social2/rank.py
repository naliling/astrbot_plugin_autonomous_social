# -*- coding: utf-8 -*-
"""候选排序：纯函数。

分数 = 素材权重之和 + 静默时长奖励 - 连续未回复惩罚。
"全局每 tick 只处理 1 条"由调用方执行，这里只排序。
"""
from __future__ import annotations

from typing import List, Sequence

from .models import Session


def score(sess: Session, weight_sum: float, now: float) -> float:
    s = float(weight_sum)
    if sess.last_proactive_at:
        hours = max(0.0, (now - sess.last_proactive_at) / 3600.0)
        s += min(6.0, hours * 0.25)
    s -= sess.silent_streak * 0.8
    return s


def rank(jobs: Sequence, weights: dict, sessions: dict, now: float) -> List:
    def key(job):
        w = sum(weights.get(eid, 0.0) for eid in job.evidence_ids)
        sess = sessions.get(job.umo)
        base = score(sess, w, now) if sess is not None else w
        return (-base, job.due_at, job.id)

    return sorted(jobs, key=key)
