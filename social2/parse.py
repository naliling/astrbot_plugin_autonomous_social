# -*- coding: utf-8 -*-
"""协议解析：一次 LLM 调用返回决策 + 正文 + 下次时间。

输出格式：
    SEND
    <正文>
    NEXT: 45
或
    NO
    <原因>
    NEXT: 30
解析必须容忍：BOM、前后空白、代码块围栏、全角冒号、NEXT 缺失。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

_FENCE = re.compile(r"^```[a-zA-Z]*\s*$")
_NEXT = re.compile(r"^NEXT\s*[:：]\s*(\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
_DECIDE = re.compile(r"^(SEND|NO)\s*$", re.IGNORECASE)

DEFAULT_NEXT_MINUTES = 45.0
MIN_NEXT_MINUTES = 10.0
MAX_NEXT_MINUTES = 720.0


@dataclass(frozen=True)
class Parsed:
    action: str           # SEND | NO | INVALID
    text: str = ""
    reason: str = ""
    next_minutes: float = DEFAULT_NEXT_MINUTES
    code: str = ""        # 非法输入的原因码，供 postcheck/trace 用


def _clean_lines(raw: str) -> list[str]:
    s = (raw or "").replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip() for ln in s.split("\n")]
    # 去掉首尾空行和代码块围栏行
    lines = [ln for ln in lines if not _FENCE.match(ln.strip())]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def parse(raw: str) -> Parsed:
    lines = _clean_lines(raw)
    if not lines:
        return Parsed("INVALID", code="empty")

    head = lines[0].strip()
    m = _DECIDE.match(head)
    if not m:
        return Parsed("INVALID", code="no_decision_marker", next_minutes=DEFAULT_NEXT_MINUTES)
    action = m.group(1).upper()

    body = lines[1:]
    next_minutes = DEFAULT_NEXT_MINUTES
    for i in range(len(body) - 1, -1, -1):
        nm = _NEXT.match(body[i].strip())
        if nm:
            try:
                v = float(nm.group(1))
            except ValueError:
                v = DEFAULT_NEXT_MINUTES
            next_minutes = max(MIN_NEXT_MINUTES, min(MAX_NEXT_MINUTES, v))
            body = body[:i] + body[i + 1:]
            break

    text = "\n".join(ln for ln in body).strip()
    if action == "NO":
        return Parsed("NO", reason=text, next_minutes=next_minutes)
    if not text:
        return Parsed("INVALID", code="send_without_text", next_minutes=next_minutes)
    return Parsed("SEND", text=text, next_minutes=next_minutes)
