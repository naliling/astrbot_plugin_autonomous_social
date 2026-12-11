# -*- coding: utf-8 -*-
"""度量：把每个 tick 的判定落成可回答四个问题的结构（SPEC 第 10 条）。

1. 今天为什么只发了 N 条？        → gate 否决分布
2. 最近 20 条相似度多少？          → repeat 曲线
3. 哪些素材过期没用上？            → expires 聚合
4. 每条消息对应哪条素材？          → sent[].evidence
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List

from . import postcheck


@dataclass
class Trace:
    rows: List[Dict[str, Any]] = field(default_factory=list)

    def add_tick(self, at: float, res: Any) -> None:
        for s in res.sent:
            self.rows.append({
                "at": at, "job": s["job"], "umo": s["umo"], "out": "sent",
                "code": "sent", "evidence": s.get("evidence", []),
                "tokens": s.get("tokens", 0), "next": s.get("next_minutes", 0),
                "text": s.get("text", ""),
            })
        for s in res.skipped:
            self.rows.append({
                "at": at, "job": s["job"], "umo": s["umo"], "out": "skip",
                "code": s["gate"], "evidence": [], "tokens": 0, "next": 0,
                "text": s.get("detail", ""),
            })

    def summary(self, window: int = 20) -> Dict[str, Any]:
        sent = [r for r in self.rows if r["out"] == "sent"]
        skips: Dict[str, int] = {}
        for r in self.rows:
            if r["out"] != "sent":
                skips[r["code"]] = skips.get(r["code"], 0) + 1

        # 复读率：最近 window 条两两 bigram Jaccard ≥ 0.85 的比例
        tail = [r["text"] for r in sent[-window:]]
        pairs = [(i, j) for i in range(len(tail)) for j in range(i + 1, len(tail))]
        dup = sum(1 for i, j in pairs
                  if postcheck.jaccard(tail[i], tail[j]) >= postcheck.REPEAT_JACCARD)
        dup_ratio = (dup / len(pairs)) if pairs else 0.0

        # 每条消息都能指回素材
        with_ev = sum(1 for r in sent if r["evidence"])
        total_gate = sum(skips.values()) + len(sent)
        return {
            "sent": len(sent),
            "gate_skips": skips,
            "gate_total": total_gate,
            "sent_ratio": (len(sent) / total_gate) if total_gate else 0.0,
            "traceable_ratio": (with_ev / len(sent)) if sent else 0.0,
            "dup_ratio": dup_ratio,
            "avg_tokens": (sum(r["tokens"] for r in sent) / len(sent)) if sent else 0.0,
        }
