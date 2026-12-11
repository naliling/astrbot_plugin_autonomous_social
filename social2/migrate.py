# -*- coding: utf-8 -*-
"""旧 state → social2 状态（M5）。

只做**只读转换**：读旧 state.json，产出 social2 的 sessions/evidence/jobs 快照，
写到一个新文件里，**不改动旧 state**。旧引擎继续用旧文件跑，两边并行。

旧 state 里真正有信息的东西只有四样：
  users[uid].umo / conversation / last_proactive_sent / no_reply_streak
  users[uid].anchors（旧的由头池）
其余 60 多个字段是旧引擎自己的记账，social2 不需要。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Tuple

from .evidence import build as build_evidence
from .models import Evidence, Job, Session, STATE_PENDING


def convert(state: Dict[str, Any], now: float) -> Tuple[Dict[str, Session], Dict[str, Evidence]]:
    sessions: Dict[str, Session] = {}
    evidence: Dict[str, Evidence] = {}
    for bid, bot in (state.get("bots") or {}).items():
        if not isinstance(bot, dict):
            continue
        for uid, user in (bot.get("users") or {}).items():
            if not isinstance(user, dict):
                continue
            umo = str(user.get("umo") or f"unknown:FriendMessage:{uid}")
            conv = user.get("conversation") or []
            last_in = last_out = 0.0
            for m in conv:
                if not isinstance(m, dict):
                    continue
                ts = float(m.get("ts") or 0.0)
                if m.get("dir") == "in":
                    last_in = max(last_in, ts)
                else:
                    last_out = max(last_out, ts)
            sessions[umo] = Session(
                umo=umo, last_user_at=last_in, last_bot_at=last_out,
                last_proactive_at=float(user.get("last_proactive_sent") or 0.0),
                silent_streak=int(user.get("no_reply_streak") or 0),
                budget_used_today=0,
                is_group=":GroupMessage:" in umo,
            )
            ref_now = max(now, last_in, last_out)
            life_used = user.get("life_used") if isinstance(user.get("life_used"), list) else None
            for ev in build_evidence(umo, conv, ref_now, life_used=life_used):
                evidence[ev.id] = replace(ev, created_at=min(ev.created_at, now))
            for i, a in enumerate(user.get("anchors") or []):
                if not isinstance(a, dict) or not str(a.get("about") or "").strip():
                    continue
                ev = Evidence.from_legacy(a, umo, i)
                evidence.setdefault(ev.id, ev)
    return sessions, evidence


def jobs_for(sessions: Dict[str, Session], evidence: Dict[str, Evidence]) -> List[Job]:
    by_umo: Dict[str, List[str]] = {}
    for ev in evidence.values():
        by_umo.setdefault(ev.umo, []).append(ev.id)
    jobs: List[Job] = []
    for i, (umo, sess) in enumerate(sorted(sessions.items())):
        ids = sorted(by_umo.get(umo) or [], key=lambda e: -evidence[e].created_at)[:3]
        jobs.append(Job(id=f"mig-{i:04d}", umo=umo, kind="dialogue",
                        due_at=max(sess.last_bot_at, sess.last_user_at),
                        evidence_ids=tuple(ids), state=STATE_PENDING,
                        created_by="migrate"))
    return jobs


def snapshot(state: Dict[str, Any], now: float) -> Dict[str, Any]:
    sessions, evidence = convert(state, now)
    jobs = jobs_for(sessions, evidence)
    return {
        "version": 1,
        "at": now,
        "sessions": {umo: s.__dict__ for umo, s in sessions.items()},
        "evidence": {eid: ev.to_dict() for eid, ev in evidence.items()},
        "jobs": [j.__dict__ | {"evidence_ids": list(j.evidence_ids)} for j in jobs],
    }
