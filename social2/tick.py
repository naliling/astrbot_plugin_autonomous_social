# -*- coding: utf-8 -*-
"""单一主循环：一次 LLM 调用产出决策 + 正文 + 下次时间。

不在这里做 I/O —— store/llm 以参数注入，便于离线回放与单测。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional

from . import compose, gate, parse, postcheck, rank
from .models import (STATE_EXPIRED, STATE_READY, Evidence, Job, Session)

DEFER_MINUTES = 15.0


@dataclass
class TickResult:
    sent: List[Dict[str, Any]] = field(default_factory=list)
    skipped: List[Dict[str, Any]] = field(default_factory=list)
    gates: Dict[str, int] = field(default_factory=dict)
    llm_calls: int = 0

    def bump(self, code: str) -> None:
        self.gates[code] = self.gates.get(code, 0) + 1


def tick(now: float, jobs: List[Job], sessions: Dict[str, Session],
         evidence_by_id: Dict[str, Evidence], *, llm, persona_fn,
         quiet_start: int = 23, quiet_end: int = 7, daily_cap: int = 6,
         breakers_ok: bool = True, recent_fn=None, same_tick_sent=None,
         ) -> (List[Job], TickResult):
    """跑一个 tick。返回 (更新后的作业列表, 结果)。全局每 tick 最多处理 1 条。"""
    res = TickResult()
    jobs = [j.ready_if_due(now) for j in jobs]

    ready = [j for j in jobs if j.state == STATE_READY]
    cands = []
    for j in ready:
        sess = sessions.get(j.umo)
        if sess is None:
            continue
        ev_n = len([e for eid in j.evidence_ids
                    if (e := evidence_by_id.get(eid)) and e.is_fresh(now)])
        g = gate.evaluate(j, sess, now, quiet_start=quiet_start, quiet_end=quiet_end,
                          daily_cap=daily_cap, breakers_ok=breakers_ok,
                          evidence_count=ev_n)
        if g.ok:
            cands.append(j)
        else:
            res.bump(g.code)
            res.skipped.append({"job": j.id, "umo": j.umo, "gate": g.code,
                                "detail": g.detail})

    if not cands:
        return jobs, res

    weights = {e.id: e.weight for e in evidence_by_id.values()}
    chosen = rank.rank(cands, weights, sessions, now)[0]
    sess = sessions[chosen.umo]

    evs = [evidence_by_id[eid] for eid in chosen.evidence_ids
           if eid in evidence_by_id and evidence_by_id[eid].is_fresh(now)]
    if not evs:
        chosen = chosen.defer(now, DEFER_MINUTES, code="no_evidence")
        res.bump("no_evidence")
        return [chosen if j.id == chosen.id else j for j in jobs], res

    prompt = compose.build(persona_fn(chosen.umo), sess, chosen, evs, now)
    raw = llm(prompt)
    res.llm_calls += 1
    out = parse.parse(raw)

    if out.action != "SEND":
        code = out.action.lower() if out.action == "NO" else out.code
        chosen = chosen.defer(now, out.next_minutes, code=code)
        res.bump(code)
        res.skipped.append({"job": chosen.id, "umo": chosen.umo, "gate": code,
                            "detail": out.reason[:60]})
    else:
        recent = recent_fn(chosen.umo) if recent_fn else []
        same = same_tick_sent or []
        code = postcheck.check(out.text, evidence_texts=[e.text for e in evs],
                               recent=recent, same_tick=same)
        if code:
            # 重写只允许一次，且仅限 length
            if code in postcheck.REWRITE_ALLOWED:
                raw2 = llm(prompt + "\n\n上一版太长，请压到一两条短句。")
                res.llm_calls += 1
                out2 = parse.parse(raw2)
                if out2.action == "SEND":
                    code2 = postcheck.check(out2.text, evidence_texts=[e.text for e in evs],
                                            recent=recent, same_tick=same)
                    if not code2:
                        out, code = out2, None
                    else:
                        code = code2
            if code:
                chosen = chosen.defer(now, DEFER_MINUTES, code=code)
                res.bump(code)
                res.skipped.append({"job": chosen.id, "umo": chosen.umo,
                                    "gate": code, "detail": "postcheck"})
            else:
                chosen = chosen.mark_sent(now, out.text, out.next_minutes)
                res.bump("sent")
                res.sent.append({"job": chosen.id, "umo": chosen.umo, "text": out.text,
                                 "evidence": [e.id for e in evs],
                                 "next_minutes": out.next_minutes,
                                 "tokens": compose.estimate_tokens(prompt)})
        else:
            chosen = chosen.mark_sent(now, out.text, out.next_minutes)
            res.bump("sent")
            res.sent.append({"job": chosen.id, "umo": chosen.umo, "text": out.text,
                             "evidence": [e.id for e in evs],
                             "next_minutes": out.next_minutes,
                             "tokens": compose.estimate_tokens(prompt)})

    return [chosen if j.id == chosen.id else j for j in jobs], res
