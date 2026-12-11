# -*- coding: utf-8 -*-
"""social2 —— 拟人化主动社交引擎（重写版）。

旧引擎 `social/` 保持在线运行，直到本包在回放上产出对等质量才切换。
本包的设计约束（来自 SPEC，逐条可验证）：

- 单文件 ≤ 800 行
- gate / compose / parse / postcheck 均为纯函数，不读时钟、不读磁盘、不调 LLM
- 每条主动消息必须可追溯到 evidence_id
- 拦截不消耗素材：只有 expired 才释放
"""
from .models import Evidence, Job, Session, EVIDENCE_KINDS, JOB_KINDS
from . import gate, parse, postcheck, rank

__version__ = "0.1.0"

__all__ = [
    "Evidence", "Job", "Session", "EVIDENCE_KINDS", "JOB_KINDS",
    "gate", "parse", "postcheck", "rank",
]
