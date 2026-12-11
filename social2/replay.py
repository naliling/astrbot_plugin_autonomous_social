# -*- coding: utf-8 -*-
"""离线回放器（M0 验收物）。

两种输入：
1. 线上 state.json  → 用真实 anchors / conversation / 门闸计数重建作业
2. JSONL 聊天记录   → 每行 {"umo","ts","dir","text"}，自动切窗

LLM 默认用桩（从素材里挑一句拼装），不联网；--llm 可以接真实模型做对比。

用法：
    python -m social2.replay --state <state.json> --days 3
    python -m social2.replay --jsonl <chat.jsonl> --persona "娜莉灵的人设..."
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from typing import Any, Dict, List, Tuple

from .models import Evidence, Job, Session, STATE_PENDING
from . import tick as tick_mod
from . import evidence as ev_mod
from .trace import Trace


def load_state(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def sessions_from_state(state: Dict[str, Any], last_any: float = 0.0
                         ) -> Tuple[Dict[str, Session], Dict[str, Evidence]]:
    """从线上 state 造 Session 与 Evidence。只读，不改原数据。"""
    sessions: Dict[str, Session] = {}
    evidence: Dict[str, Evidence] = {}
    for bid, bot in (state.get("bots") or {}).items():
        for uid, user in (bot.get("users") or {}).items():
            umo = str(user.get("umo") or f"unknown:FriendMessage:{uid}")
            is_group = ":GroupMessage:" in umo
            conv = user.get("conversation") or []
            last_user = 0.0
            last_bot = 0.0
            for m in conv:
                ts = float(m.get("ts") or 0.0)
                if m.get("dir") == "in":
                    last_user = max(last_user, ts)
                else:
                    last_bot = max(last_bot, ts)
            sessions[umo] = Session(
                umo=umo,
                last_user_at=last_user,
                last_bot_at=last_bot,
                last_proactive_at=float(user.get("last_proactive_sent") or 0.0),
                silent_streak=int(user.get("no_reply_streak") or 0),
                budget_used_today=int(user.get("proactive_sent") or 0),
                is_group=is_group,
            )
            # v0.1.1：素材来自对话窗口 + 她自己的生活，不再只吃旧的 anchors。
            # 旧 anchors 仍作为兜底（有 ref 才收）。
            life_used = user.get("life_used") if isinstance(user.get("life_used"), list) else None
            # 素材按「这段对话自己的最后时间」造，而不是全局 now：
            # 线上 state 里 554 个用户只有 41 个有 conversation，且全是旧窗口，
            # 用全局 now 当基准会把它们全部判过期（0 条素材 → 不发）。
            ref_now = max(last_any, last_user, last_bot) or last_any
            for ev in ev_mod.build(umo, conv, ref_now, life_used=life_used):
                ev = replace(ev, created_at=min(ev.created_at, last_any))
                evidence[ev.id] = ev
            for i, a in enumerate(user.get("anchors") or []):
                if not isinstance(a, dict):
                    continue
                ev = Evidence.from_legacy(a, umo, i)
                if ev.text and ev.id not in evidence:
                    evidence[ev.id] = ev
    return sessions, evidence


def jobs_from_sessions(sessions: Dict[str, Session], evidence: Dict[str, Evidence],
                       now: float) -> List[Job]:
    by_umo: Dict[str, List[str]] = {}
    for ev in evidence.values():
        by_umo.setdefault(ev.umo, []).append(ev.id)
    jobs: List[Job] = []
    for i, (umo, sess) in enumerate(sorted(sessions.items())):
        ids = by_umo.get(umo) or []
        jobs.append(Job(
            id=f"job-{i:04d}", umo=umo, kind="dialogue",
            due_at=max(sess.last_bot_at, sess.last_user_at),
            intent="" if ids else "（旧由头池已空）",
            evidence_ids=tuple(ids[:3]), state=STATE_PENDING,
        ))
    return jobs


def stub_llm(prompt: str) -> str:
    """桩：从 [3 素材] 里取第一条，包成协议输出。不出网。"""
    lines = prompt.split("\n")
    try:
        start = lines.index("[3 素材]") + 1
    except ValueError:
        return "NO\n没有素材\nNEXT: 60"
    picked = ""
    for ln in lines[start:]:
        if ln.startswith("["):
            picked = ln.split("]", 1)[1].strip()
            break
    if not picked:
        return "NO\n没有能说的事\nNEXT: 60"
    return "SEND\n" + picked + "\nNEXT: 45"


def run(state_path: str | None, jsonl_path: str | None, days: float,
        persona: str, quiet_start: int, quiet_end: int) -> Dict[str, Any]:
    if state_path:
        state = load_state(state_path)
        import time as _t
        sessions, evidence = sessions_from_state(state, _t.time())
    else:
        sessions, evidence = {}, {}

    import time as _time
    now = _time.time()
    jobs = jobs_from_sessions(sessions, evidence, now)

    all_sent: List[Dict[str, Any]] = []
    trace = Trace()
    gate_totals: Dict[str, int] = {}
    llm_calls = 0
    step = 3600.0
    steps = int(days * 24)
    same_tick: List[str] = []

    for k in range(steps):
        t = now - days * 86400 + k * step
        jobs, res = tick_mod.tick(
            t, jobs, sessions, evidence, llm=stub_llm,
            persona_fn=lambda umo: persona,
            quiet_start=quiet_start, quiet_end=quiet_end,
            same_tick_sent=same_tick,
        )
        llm_calls += res.llm_calls
        trace.add_tick(t, res)
        for code, n in res.gates.items():
            gate_totals[code] = gate_totals.get(code, 0) + n
        for s in res.sent:
            s["at"] = t
            all_sent.append(s)
            same_tick = (same_tick + [s["text"]])[-20:]
            sess = sessions.get(s["umo"])
            if sess:
                sess.last_proactive_at = t
                sess.budget_used_today += 1

    total = sum(gate_totals.values())
    summ = trace.summary()
    return {
        "sessions": len(sessions),
        "evidence": len(evidence),
        "jobs": len(jobs),
        "llm_calls": llm_calls,
        "sent": all_sent,
        "gates": gate_totals,
        "gate_total": total,
        "sent_ratio": (len(all_sent) / total) if total else 0.0,
        "summary": summ,
    }


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state")
    ap.add_argument("--jsonl")
    ap.add_argument("--days", type=float, default=3.0)
    ap.add_argument("--persona", default="")
    ap.add_argument("--quiet-start", type=int, default=23)
    ap.add_argument("--quiet-end", type=int, default=7)
    ap.add_argument("--out")
    args = ap.parse_args(argv)

    r = run(args.state, args.jsonl, args.days, args.persona,
            args.quiet_start, args.quiet_end)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
