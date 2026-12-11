# -*- coding: utf-8 -*-
"""后置校验：只做安全与协议，6 条，纯函数。

命中 → 返回 code；engine 拿到 code 就 defer（不重写、不丢素材）。
重写只允许一次，且仅限 length。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional

MAX_CHARS_PER_PARA = 120
MAX_PARAS = 3
REPEAT_JACCARD = 0.85

_PROTO = re.compile(r"(?i)\b(SEND|NEXT)\b|^\s*>\s*\S", re.MULTILINE)
_AI_SELF = re.compile(r"(?i)(作为(一个)?(ai|人工智能)|语言模型|我是(一个)?(ai|机器人)|系统提示|as an ai)")
# 数字/日期/时间：素材里没有就是编造
_NUM = re.compile(r"\d+")
_DATE = re.compile(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{1,2}\s*[:：]\s*\d{2}")


def _bigrams(s: str) -> set:
    t = re.sub(r"\s+", "", s)
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else {t}


def jaccard(a: str, b: str) -> float:
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def check(text: str, *, evidence_texts: Iterable[str] = (),
          recent: Iterable[str] = (), same_tick: Iterable[str] = ()) -> Optional[str]:
    """返回 None 表示放行，否则返回 code。"""
    body = (text or "").strip()
    if not body:
        return "empty"

    if _PROTO.search(body):
        return "protocol_leak"
    if _AI_SELF.search(body):
        return "out_of_bounds"

    material = "\n".join(evidence_texts)
    for d in _DATE.findall(body):
        if d not in material:
            return "fabricated"
    for n in _NUM.findall(body):
        if n not in material:
            return "fabricated"

    paras = [p for p in re.split(r"\n\s*\n", body) if p.strip()]
    if len(paras) > MAX_PARAS or any(len(p) > MAX_CHARS_PER_PARA for p in paras):
        return "length"

    for prev in recent:
        if jaccard(body, str(prev)) >= REPEAT_JACCARD:
            return "repeat"
    for peer in same_tick:
        if jaccard(body, str(peer)) >= REPEAT_JACCARD:
            return "cross_session"

    return None


REWRITE_ALLOWED = ("length",)
