# -*- coding: utf-8 -*-
"""投递：把 social2 的消息真正发出去（M3）。

只做一件事：调 AstrBot 的 context.send_message，并把失败分成三类：
- not_sent : 确定没发出去（构造失败、返回 False）→ 可以重试
- unknown  : 结果未知（超时、连接中断）→ **绝不重发**
- dead     : 对方不可达（不是好友 / 会话失效）→ 隔离，不再尝试

为什么不在这里判重：旧引擎用 delivery_ledger 判重，social2 用 job.state 判重，
两套并行期间各自记录，互不干扰。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("astrbot_plugin_autonomous_social")

SEND_OK = "ok"
SEND_NOT_SENT = "not_sent"
SEND_UNKNOWN = "unknown"
SEND_DEAD = "dead"

# 中文标记要用原样文本匹配：lower() 对中文不改变大小写，但把列表整个拿去
# 比对小写文本就等于永远匹配不上（v0.1.2 踩过：dead 被判成 not_sent）。
# AstrBot 的原话是「对方不是你的好友」——中间夹着「你的」，所以不能写成一个
# 连串的「不是好友」。用**词组规则**（正负号组合）而不是单字：单纯出现「好友」
# 在正常聊天里太常见，必须和「不是」同时出现才算不可达。
_DEAD_RULES_CN = (
    ("\u4e0d\u662f", "\u597d\u53cb"),          # 不是 + 好友
    ("\u5df2\u88ab\u79fb\u51fa", ""),          # 已被移出
    ("\u4f1a\u8bdd\u4e0d\u5b58\u5728", ""),   # 会话不存在
    ("\u5df2\u88ab\u89e3\u6563", ""),          # 已被解散
)
_DEAD_MARKERS_EN = ("not found", "not a friend", "session not exist", "kicked")
_UNKNOWN_RULES_CN = (
    ("\u8d85\u65f6", ""),      # 超时
    ("\u8fde\u63a5", ""),      # 连接
    ("\u65ad\u5f00", ""),      # 断开
)
_UNKNOWN_MARKERS_EN = ("timeout", "timed out", "connection", "broken pipe", "reset by peer")


@dataclass
class Delivery:
    state: str
    error: str = ""
    retryable: bool = False


def bad_umo(umo: str) -> Optional[str]:
    if not umo:
        return "unified_msg_origin 为空"
    if umo.count(":") < 2:
        return "缺少平台/类型/会话段"
    return None


def _hit(text: str, rules) -> bool:
    """词组规则：元组里的词**全部**出现才算命中；空串表示不要求。"""
    return any(all(w in text for w in rule if w) for rule in rules)


def classify(exc: BaseException) -> Delivery:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return Delivery(SEND_UNKNOWN, str(exc) or "timeout", retryable=False)
    text = str(exc) or type(exc).__name__
    low = text.lower()
    if _hit(text, _DEAD_RULES_CN) or any(m in low for m in _DEAD_MARKERS_EN):
        return Delivery(SEND_DEAD, text, retryable=False)
    if _hit(text, _UNKNOWN_RULES_CN) or any(m in low for m in _UNKNOWN_MARKERS_EN):
        return Delivery(SEND_UNKNOWN, text, retryable=False)
    return Delivery(SEND_NOT_SENT, text, retryable=True)


async def send(context: Any, umo: str, text: str, *, chain_factory=None) -> Delivery:
    """真正发送。不抛异常，一律返回 Delivery。"""
    why = bad_umo(umo)
    if why:
        return Delivery(SEND_NOT_SENT, f"umo 不合法：{why}", retryable=False)
    if context is None or not hasattr(context, "send_message"):
        return Delivery(SEND_NOT_SENT, "context 不支持 send_message", retryable=False)

    chain = None
    if chain_factory is not None:
        try:
            chain = chain_factory(text)
        except Exception as e:  # 纯本地构造失败，确定没发出去
            logger.warning(f"[autonomous_social] MessageChain 构造失败，回退纯文本: {e}")
            chain = None

    try:
        ok = await context.send_message(umo, chain if chain is not None else text)
    except (TypeError, ValueError, AttributeError, KeyError) as e:
        # 参数不被接受 = 本地问题，确定没发出去，可回退纯文本重试一次
        if chain is not None:
            try:
                ok = await context.send_message(umo, text)
            except Exception as e2:
                return classify(e2)
        else:
            return Delivery(SEND_NOT_SENT, str(e), retryable=True)
    except Exception as e:
        return classify(e)

    if ok is False:
        return Delivery(SEND_NOT_SENT, "send_message 返回 False", retryable=False)
    return Delivery(SEND_OK)
