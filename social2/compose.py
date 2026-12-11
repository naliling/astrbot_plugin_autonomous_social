# -*- coding: utf-8 -*-
"""prompt 拼装：纯函数。

四块：[1 人格] [2 此刻] [3 素材] [4 协议]
硬约束：中文指令、否定句不超过 1 条、不列举正例台词、不写字数目标。
"""
from __future__ import annotations

from typing import Sequence

from .models import Evidence, Job, Session

PROTOCOL = """上面 [3] 是你现在真的知道的事。
如果其中有一件能自然说出来，就用它说；确实没有能说的，答 NO。

输出格式（严格遵守）：
SEND
<正文，1-2 句>
NEXT: <分钟数>
或
NO
<一句话原因>
NEXT: <分钟数>"""


def _when(now: float) -> str:
    import time
    lt = time.localtime(now)
    h = lt.tm_hour
    if h < 5:
        part = "深夜"
    elif h < 9:
        part = "清晨"
    elif h < 12:
        part = "上午"
    elif h < 14:
        part = "中午"
    elif h < 18:
        part = "下午"
    elif h < 23:
        part = "晚上"
    else:
        part = "夜里"
    return f"{lt.tm_mon}月{lt.tm_mday}日 {part}"


def build(persona: str, sess: Session, job: Job, evidence: Sequence[Evidence],
          now: float) -> str:
    parts = []
    parts.append("[1 人格]")
    parts.append(persona.strip() or "你是一个有自己生活的普通人。")

    parts.append("")
    parts.append("[2 此刻]")
    parts.append(f"现在是{_when(now)}。")
    if job.intent:
        parts.append(f"你心里想的是：{job.intent}")
    if sess.is_group:
        parts.append("这是群聊。")

    parts.append("")
    parts.append("[3 素材]")
    if evidence:
        for i, ev in enumerate(evidence[:3], 1):
            parts.append(f"[{i}] {ev.text.strip()[:40]}")
    else:
        parts.append("（暂无）")

    parts.append("")
    parts.append("[4 协议]")
    parts.append(PROTOCOL)
    return "\n".join(parts)


def estimate_tokens(prompt: str) -> int:
    """粗估：中文字符约 1 token/字，ASCII 约 4 字符/token。够用来观察预算趋势。"""
    cjk = sum(1 for c in prompt if ord(c) > 0x2E80)
    other = len(prompt) - cjk
    return cjk + other // 4
