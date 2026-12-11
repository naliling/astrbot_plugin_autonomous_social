"""社交引擎：念头积累、选谁、该不该说、说完之后。

v1.19.0：
- 不再「每几分钟掷一次骰子，掷中了就发」：每个用户身上有一个随时间积累的 urge，
  越在意的人、对方越可能醒着的时段，攒得越快；刚聊过直接清零
- 攒满也不等于就发：先过规则闸门（热聊/冷脸/作息/睡意），再让模型自己判断要不要说
- 发送后的体验被记下来：被接话会抬高在意度，没人理会压低并抬高下次门槛
- 冷却项降为护栏，不再是节奏的唯一来源
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import importlib
import inspect
import json
import math
import os
import random
import re
import time
from collections import deque
from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from astrbot.api import logger

try:
    from astrbot.api.event import MessageChain
except ImportError:
    MessageChain = None

from . import __version__, anchors, anchors as anchor_mod, core_facade, conversation_quality, desire, guards
from . import intent_record
from . import impulse
from . import history_ingest, identity
from . import memory_bridge
from . import pacing
from .clock import (
    host_utc_offset_minutes,
    TIMEZONE_AUTO,
    city_epoch,
    city_now,
    format_utc_offset,
    normalize_quiet_clock,
    normalize_timezone,
    parse_utc_offset,
    quiet_decision,
    quiet_overlap_seconds,
    seconds_until_quiet_end,
)
from .closing import (
    DEFAULT_WINDOW_SECONDS as DEFAULT_CLOSING_WINDOW,
    closing_decision,
    closing_instruction,
)
from .config import (
    GROUP_SEGMENT_DUP_RATIO,
    SILENT_CHECKIN_DAYS,
    SILENT_PRESSURE_FACTOR,
    SPECIAL_CARE_MIN_AFFECTION_DEFAULT,
    SocialConfig,
)
from .core_bridge import CORE_SAID_MAX, CoreBridge
from .input_state import InputStateNotifier, wait_reason as input_wait_reason
from .sanitize import sanitize_incoming
from .textutil import usable_call_name
from .anchors import (
    anchor_meta,
    anchor_sentence,
    drop_anchor,
    prepare_round_anchors,
    purge_self_narration_anchors,
)
from .verify import (
    _bigrams,
    _check_same_event,
    _content_overlap,
    _content_run,
    _event_content,
    _same_event_text,
    _jaccard,
    opening_head,

    verify_hard_safety,
)
from .signals import FILE_NAME as SIGNALS_FILE_NAME, SignalsWriter
from .style_profile import emoji_habit
from .throttle import closeout_allows, closeout_state, throttle
from .generator import MessageGenerator, grounded_claims
from .persona import resolve_persona, resolve_persona_id
from .reasoning import (
    extract_cue,
    generate_reason,
    greeting_due,
    greeting_window_kind,
    greet_meta,
    impulse_meta,
    report_meta,
    live_cue,
    sleep_signal,
    time_slot,
)
from .state import (
    CONVERSATION_TRUNCATE_LENGTH,
    FLOW_UTTER_DONE_SECONDS,
    SocialState,
    _is_question_text,
    _norm_life_key,
)
from . import groupflow, private_turn
from .threads import (
    live_loops,
    live_promises,
    promise_entries,
    loop_entries,
    promise_meta,
    closer_meta,
    recent_exchange,
    closer_reason,
    extract_open_loop,
    live_loop,
    loop_meta,
    loop_reason,
    thread_meta,
    thread_reason,
    loops_resolved_by,
    loops_resolved_by_review,
    loop_review_pending,
    mark_followup_sent,
    unfinished_signal,
    last_in_text,
    LOOP_LATE_HOURS,
    PROMISE_WAIT_SECONDS,
)
from .timeintent import parse_deadline

# ─── 常量定义 ───────────────────────────────────────

# 上一轮结束后到下一轮开始，随机等这么久（一律秒）。心跳是「想起来看一眼手机」的时机，
# 它的粒度决定了所有分钟级配置的实际精度：心跳 15 分钟时，把 probe_after_minutes
# 从 2 调到 3 不会有任何区别。真正的发送节奏由 urge_refill_hours 与各种冷却决定，
# 心跳变快只是让「到点了」被发现的时机更准，不会凭空多发。
MIN_HEARTBEAT_SECONDS = 60      # 心跳间隔下限，防止有人把配置填成 0 变成忙循环
FLUSH_INTERVAL_SECONDS = 30      # 状态刷盘间隔
HOT_CHAT_THRESHOLD = 900         # 十五分钟内还在聊，不插话（900 秒；注释原来写成十分钟，差一半）

# v2.0.7（2026-11-04 事件循环卡顿）：_thread_pick 每轮遍历一个角色的全部用户，
# 里面曾经对**每个**用户算一次「安静时段吃掉了多少秒」。468 个用户、302 个
# last_said 超过 14 天，一轮心跳纯 CPU 33–89 秒，事件循环被独占。现在：
#   * 重叠计算本身是 O(天数) 的（clock.quiet_overlap_seconds）；
#   * 只有「基准窗口差一点够不着」的人才会去算（见 _continue_max_with_quiet）；
#   * 整轮再给一个时间预算兜底，超了就按原窗口判、本轮不再顺延。
_THREAD_PICK_BUDGET = 0.2        # 一轮接话挑人的时间预算（秒）
_QUIET_DEFER_MAX_SPAN = 14 * 24 * 3600.0   # 顺延最多看得见 14 天，与重叠计算同上限

# F1：本插件已注册的指令名（用于识别被框架剪掉 `/` 的指令消息）。
_COMMAND_NAMES = (
    "自主社交状态", "社交自检", "触发社交", "主动消息预览", "主动消息记录", "群社交状态",
)

# v2.2.49：这些 source 的卡是 Core 按她的人设「排出来」的生活，不是真发生过的事。
# 卡面加注与规划约束都靠这个标记区分（见 generator._card_lines / _plan_block）；
# 刚发生 / 天气 / 节日这类真实来源不在表里，保持 generated=False。
_GENERATED_CARD_SOURCES = frozenset({
    "日程", "想做的事", "未完事项", "梦境", "生活素材",
    "兴趣", "责任", "社交", "歇着", "偶发",
})


def _strip_ts(conv: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """去掉只为排序用的 ts，返回 prompt 侧要的 {dir,text} 列表。

    ts 是 `_generation_conversation` 合并两个来源时的排序键，不属于对话内容；
    留着它会让下游（`_format_conversation`、风格统计、`_recent_proactive` 去重）
    多一个无关字段，也让测试断言变噪。
    """
    return [{"dir": str(m.get("dir", "") or ""), "text": str(m.get("text", "") or "")}
            for m in conv if isinstance(m, dict)]


def _dedupe_key(direction: Any, text: Any) -> Tuple[str, str]:
    """账本与会话库的去重键：两侧必须用同一套截断。

    账本每条 text 由 state 层截到 CONVERSATION_TRUNCATE_LENGTH（200）字，而会话库
    载入时截到 300 字。直接拿截断后的字符串精确比较，超过 200 字的主动消息就会
    「账本 200 字 ≠ 会话库 300 字」被当成缺条目再插一遍，同一句在 prompt 里出现
    两次。这里统一按 200 截断、并去掉首尾空白（会话库侧还会过 sanitize）。
    """
    body = str(text or "").strip()[:CONVERSATION_TRUNCATE_LENGTH]
    return (str(direction or ""), body)


def _splice_ledger_into_session(
    session_history: List[Dict[str, Any]],
    ledger: List[Dict[str, Any]],
    limit: int,
) -> List[Dict[str, Any]]:
    """把账本里会话库没有的条目，按 ts 插回会话库主干的正确位置。

    AstrBot 的会话库只存 role/content，**没有时间戳**；而插件自己的账本每条都带 ts。
    直接「会话库 + 账本剩下的」会把主动消息排到用户所有回复之后（见调用处注释）。

    这里反过来：会话库是主干（它反映真实发生顺序，只是缺了主动消息那几条），
    账本里缺的条目各带 ts，按「落在哪两条之间」插进去。

    锚点：账本与会话库**同文同向**的条目就是同一句话，用它的 ts 当主干上那个位置的
    时刻。一条缺条目插在「第一个比它新的锚点」之前；比所有锚点都旧就插在开头，
    比所有锚点都新就插在末尾。

    同 ts 的缺条目（连发的后续几条）必须**保持账本里的相对顺序**：insert 的 pos
    用 `>` 严格大于来算，等于时不越过，后一条因此落在前一条之后。
    """
    anchor_ts: Dict[Tuple[str, str], float] = {}
    for item in ledger:
        key = _dedupe_key(item.get("dir"), item.get("text"))
        # 账本可能因 store_text 关掉而过期，取不到 ts 时按 0（最旧）
        ts = _num(item.get("ts", 0.0) or 0.0)
        if key not in anchor_ts or ts > anchor_ts[key]:
            anchor_ts[key] = ts

    # 主干：会话库原样搬过来。**不去重**——用户连着说两句一样的「早」是真实发生的，
    # 原来（按来源拼接那版）也保留；这里不能顺手改掉这个既有行为。
    out: List[Dict[str, Any]] = []
    out_keys: List[Tuple[str, str]] = []
    seen = set()
    for s in session_history:
        if not isinstance(s, dict):
            continue
        text = str(s.get("text", "") or "").strip()
        if not text:
            continue
        key = _dedupe_key(s.get("dir"), text)
        seen.add(key)
        out.append({"dir": key[0], "text": text})
        out_keys.append(key)

    # 主干上每个位置的时刻。找不到锚点的位置（会话库有、账本没有：历史导入或手改过库）
    # 记 +inf：不知道它何时发生，但既然「不能拿未知时刻去挡缺条目」，就只能按「最新」
    # 算——缺条目会插在它前面，它自己留在后面（v1.28.1 的契约测试就是这么定的：
    # 导入的历史排在最后，别把刚说的话挡在后面）。
    #
    # 但「按 +inf 算」和「主干原样搬」这两件事会打架：会话库第一条恰好是导入的历史时，
    # 插入位置算出来是 0，所有缺条目全被塞到整段历史最前面（报告 P1-03 的场景）。
    # 所以先把主干按这个时刻**稳定排序**（未知的沉到最后，已知的相对顺序不变），
    # 再按同一张时刻表插入——这样 +inf 的语义在主干和插入两处保持一致。
    # 稳定划分：已知时刻的条目保持原相对顺序在前，未知时刻的沉到最后。
    if any(k not in anchor_ts for k in out_keys):
        order = [i for i, k in enumerate(out_keys) if k in anchor_ts]
        order += [i for i, k in enumerate(out_keys) if k not in anchor_ts]
        out = [out[i] for i in order]
        out_keys = [out_keys[i] for i in order]
    slot_ts = [anchor_ts.get(k, float("inf")) for k in out_keys]

    missing = [
        item for item in ledger
        if _dedupe_key(item.get("dir"), item.get("text")) not in seen
    ]
    # 稳定排序：同 ts 保持账本顺序（连发的 p1、p2 不会颠倒）
    missing.sort(key=lambda m: _num(m.get("ts", 0.0) or 0.0))

    for item in missing:
        ts = _num(item.get("ts", 0.0) or 0.0)
        pos = len(out)
        for i, t in enumerate(slot_ts):
            if t > ts:
                pos = i
                break
        out.insert(pos, {"dir": item["dir"], "text": item["text"]})
        out_keys.insert(pos, _dedupe_key(item.get("dir"), item.get("text")))
        slot_ts.insert(pos, ts)

    if limit > 0:
        out = out[-limit:]
    return out


def _looks_like_command(event: Any, raw: str, msg: str) -> bool:
    """F1：这条消息是不是一次真的要执行的指令（含被框架剪掉 `/` 的情况）。

    框架会把唤醒前缀从 `message_str` 剪掉，所以只看 `msg.startswith('/')` 会漏判——
    别的插件的指令于是被当成聊天记进来，刷新 last_seen、清掉念头，主动消息再也不触发。
    三判据：原始消息链里带 `/`、当前文本带 `/`、或命中已注册指令名且是唤醒消息。
    """
    try:
        chain = getattr(getattr(event, "message_obj", None), "message", None)
        if chain:
            head = "".join(str(getattr(comp, "text", "")) for comp in chain).lstrip()
            if head.startswith("/"):
                return True
    except Exception:
        pass
    if str(raw or "").lstrip().startswith("/") or str(msg or "").lstrip().startswith("/"):
        return True
    try:
        wake = bool(getattr(event, "is_at_or_wake_command", False))
    except Exception:
        wake = True
    if wake:
        body = str(msg or "").strip()
        for name in _COMMAND_NAMES:
            if body == name or body.startswith(f"{name} "):
                return True
    return False


def _intimacy_reason() -> str:
    return "她这会儿有点想他，想问一句可不可以"


def _intimacy_meta() -> Dict[str, Any]:
    """「想要了」通道的元数据：只给写法要求，不给台词（台词交给人设与模型）。"""
    return {
        "msg_type": "intimacy_ask",
        "intent": "intimacy_ask",
        "msg_type_desc": "想问对方一句「今晚可不可以」这类的事",
        "style_hint": (
            "试探着、带点不好意思地问一句，别露骨、别像通知；"
            "对方要是不愿意就当没这回事，别追、别闹。"
        ),
    }
WEEKEND_MOOD_BOOST = 1.25      # 周末人更松，想说话多一点

# 发送前最终检查
FINAL_CHECK_GAP_SECONDS = 120

# 墙钟回拨的容忍上限（秒）。小回拨继续只升不降；超过阈值就按「墙钟被改了」处理。
TIME_ROLLBACK_RESET_SECONDS = 300.0

# 门面存活探测的节流窗口（秒，P2-09）：Core 热重载后旧门面会变成空壳，必须定期用
# `facade.is_current()` / `role_ids()` 探一下；但每次心跳都探一次是浪费，60 秒一次足够
# 在「重载后 5 分钟内自动恢复」的验收标准之内。
FACADE_PROBE_SECONDS = 60.0
# 判死之后探测间隔的上限（v4.3.9）：门面持续失效时最多 30 分钟探一次。
FACADE_PROBE_MAX_SECONDS = 1800.0

# 记忆桥对象的缓存 TTL（秒，P2-07）：成功 5 分钟内复用；失败只等 1 分钟就重试，
# 这样「social 先启动 / memory_companion 后装或后开」不用重载插件也能自己接上。
MEMORY_BRIDGE_OK_TTL = 300.0
MEMORY_BRIDGE_FAIL_TTL = 60.0

# 「没接话」的判定窗口至少给多长。回复率统计用 reply_window_hours（默认 2 小时），
# 但据此认为对方不想理你、从此不再主动找 TA，需要更长的观察期：晚上发的话早上才回，
# 完全正常。
PENDING_IGNORE_MIN_HOURS = 12

# 同一个由头试过一回但没发出去（模型否决/发送失败/对方刚好在说话）之后，往后推多久
# 再想。不推的话，到点的由头会每个心跳都把人拉回去重试，每半小时发一次同一件事。
CUE_RETRY_DELAY_SECONDS = 6 * 3600
# 重试次数上限：每次重试都要跑一遍完整 LLM，不设上限就是持续烧 token。
# 与 expire_at 双保险——有效期管「多久」，次数管「多少次」
CUE_MAX_TRIES = 3

# 错误重试
# 主动消息对时效性不敏感，重试三次意义不大；而 try_once 是串行的：每次失败的发送要
# 2×8 秒的等待，一轮里遇到几个失败的人就能把整个心跳占住几十秒，期间所有用户都停摆。
# 宁可少试、快点失败——下一轮心跳本来还会再试。
SEND_RETRY_COUNT = 0
SEND_RETRY_DELAY = 3.0

# 一轮里「试着说」的次数上限 = max_sends_per_round × 这个倍数。
#
# 为什么必须有：`budget` 只限制**发出去几条**，而发不出去时那条配额会被原样还回来
# （`serve()` 里 `budget[bid] += 1`）。LLM 挂着的时候每个候选都会失败、都会归还配额，
# 于是一轮心跳会把**全部候选**挨个试一遍——线上实测 550 个候选 = 550 次失败 =
# 550 行 `→ LLM 不可用` 日志，每条还要等满 90 秒超时才放弃。这就是用户看到的刷屏。
# 尝试次数不设上限，等于把「一轮最多发 3 条」这道护栏绕过去了。
# 取 4 倍而不是 1 倍（2.0.8 起 2→4）：模型否决（NO）也是「没发出去」，但它是一次
# 成功的调用，不该因此让后面真有由头的人整轮没机会。1 倍只够「每条都一次过」，
# 而实测报告 P1-2 那一轮 14 次尝试里 4 次被模型否决（29%）、另有 9 次因验收/生成
# 失败没发出去——2 倍在「预算 8 条」下只给 16 次尝试，扣掉否决和验收打回，真能发
# 出去的远不到 8 条。4 倍 = 每条预算配 1 次否决 + 1 次验收打回 + 1 次抖动 + 1 次
# 真正发出，刚好覆盖实测的比例。
#
# 为什么敢放大：注释上面那个「550 个候选 = 550 次失败」的坑，现在由 `infra_down`
# 熔断兜着（同一个 provider 第一次失败后，剩下排队的在进锁前就退出），尝试配额
# 只剩「拦住成功但用不上的调用（否决/验收打回）」这一件事，而这类调用是秒级的。
# 时间上也算过账：心跳最短 8 分钟、批量并发默认 3，32 次尝试按每次 10~30 秒算是
# 110~320 秒，仍在最短心跳之内。
ATTEMPT_PER_SEND = 4
# 一个人一轮里最多因为「由头」被找几次（v1.28.6）。
#
# 原来是 1：`_anchor_pick` 返回的 picks 只取第一条，于是派生出来的第二、第三条
# 当晚就过期作废，下一轮重新派生、又只发第一条——用户看到的就是
# 「每次都是同样那几个话题」。由头来源扩了之后（wake / 体感 / feelings / next），
# 一个人手上常常同时挂着两三件具体的事，只发一件是浪费。
#
# 给 2 而不是更多：一轮里对同一个人连说三件不同的事，观感是「她在报日程」。
# 真人一天里对同一个人主动开口，多数也就两三回。
ANCHOR_ROUND_PER_USER = 2
# 一轮里一次都没成功、且失败原因是基础设施（provider 取不到 / 超时 / 401…）时，
# 剩下的候选不必再试：同一个 provider，下一个请求只会得到同样的结果。
_INFRA_NOTES = ("LLM 不可用", "LLM 生成为空")

# 没接 Core 时好感度的合成权重：在意程度（近期的热度）与熟络度（相处时长）。
# 两个都留着，是因为只有在意程度时「最近回不回我」会把认识很久的人压成陌生人；
# 两个都给足，是因为「聊得多」本身也不该把一个长期无视你的人写得很亲。
AFFECTION_INTEREST_WEIGHT = 0.55
AFFECTION_FAMILIAR_WEIGHT = 0.45

# 发送侧熔断。发送是在**生成之后**才知道成不成的，而生成要花钱：平台掉线、风控、
# 适配器未就绪时，每个心跳都会先给每个候选跑一遍完整 LLM 把消息写好，再发现送不到。
# 这些消息一条也送不出去，调用却一次不落——这就是「发不出去还在拼命烧」的全部来源。
# 连续失败到阈值就先停止生成（一条 token 都不花），到期自动恢复。
SEND_BREAKER_TRIP = 3
SEND_BREAKER_BASE_SECONDS = 900.0    # 15 分钟起步
SEND_BREAKER_MAX_SECONDS = 7200.0    # 连续失败越多翻倍，2 小时封顶
# 翻倍指数的上限（见 `_note_send_failure`）。只为挡住 `2 ** 1000` 那种 OverflowError，
# 数值本身远大于 SEND_BREAKER_MAX_SECONDS，所以不影响任何实际退避时长。
_BREAKER_EXP_CAP = 16

# 念头超出门槛多少算「很想说」：很想说的时候不因为最小间隔再等——真人急着说某件事时
# 不会先看一眼上次是几点发的。
EAGER_URGE_RATIO = 1.45

# 单人发送失败后的冷却。平台报「不是好友」那种已经按人隔离了；这里管的是发送本身
# 失败（超时、平台抖动）。以前只有 cue/loop 两条路有重试节奏，收场/问候/追问发不出去
# 时下一轮心跳照旧各写一遍完整 LLM——收场那条能白烧 8 小时。
# 她会记仇的三道限（配合 generator._relationship_line）：
#   阈值——Core 的 aggression 常年 0~20，34 才叫「有点不舒服」
AGGR_NOTE_THRESHOLD = 34.0
#   持续——连着几次采样都在高位才起效
AGGR_NOTE_SAMPLES = 2
#   节制——用过一次之后隔这么久才允许再提
AGGR_NOTE_COOLDOWN = 3 * 86400.0

SEND_FAIL_COOLDOWN_BASE = 1800.0     # 30 分钟起步
SEND_FAIL_COOLDOWN_MAX = 28800.0     # 翻倍到 8 小时封顶

# 平台侧问题（适配器未就绪、**umo 已失效**、平台不支持主动消息）导致的发送失败：
# 不记在这个人的「关系账」上，但**按次数升档**，见 `_mark_send_failed`。
#
# 原来这是一档固定的 5 分钟。问题在「umo 已失效」这类失败**不会自愈**：被删好友、
# 换了号、群散了，那个 umo 永远解析不出平台。5 分钟等于下一轮心跳又把这个人选回来、
# 又花一次完整 LLM 生成、又失败一次。线上实测一轮 612 个候选里就有几十个这样的人，
# 它们把每轮的「尝试配额」吃光，健康的人反而轮不到（一轮 25 次尝试只发出去 2 条）。
# 现在 30 分钟起步、每次 ×4、12 小时封顶：同一个死人最多占掉几次尝试就自己退场，
# 而对方真回来发消息时 `observe` 会清掉隔离（见 `_mark_send_failed` 的说明）。
SEND_FAIL_PLATFORM_COOLDOWN = 1800.0
SEND_FAIL_PLATFORM_MAX = 43200.0     # 12 小时封顶

# v2.2.4：有些平台根本不该主动找人。
# WebChat 是 AstrBot 面板里的调试会话（umo 形如 `webchat!<用户名>!<会话UUID>`）：
# 用户本来就在面板里敲字，插件主动去敲他没有意义；更糟的是每次开新会话 UUID 都变，
# 会被当成一个新「用户」反复建档，把候选池撑大、把每轮的尝试配额吃光。
PROACTIVE_SKIP_PLATFORMS = frozenset({"webchat"})


def _event_umo(event: Any) -> str:
    """取事件里的统一消息来源，取不到返回空串。"""
    try:
        return str(getattr(event, "unified_msg_origin", "") or "")
    except Exception:
        return ""


def _umo_platform(umo: Any) -> str:
    """取 umo 的平台段：`aiocqhttp:private:1` → aiocqhttp，`webchat!u!uuid` → webchat。"""
    head = str(umo or "").strip()
    for sep in (":", "!"):
        if sep in head:
            head = head.split(sep, 1)[0]
    return head.strip().lower()


def _platform_skipped(umo: Any) -> bool:
    """这个会话地址所在的平台是不是「不该主动发消息」的那种。"""
    return _umo_platform(umo) in PROACTIVE_SKIP_PLATFORMS

# 手动触发最多试几个候选：第一个发不出去就换下一个（回退）
TRIGGER_CANDIDATE_LIMIT = 3

# 两次手动触发之间的最短间隔。一次触发最多 3 个候选、每个要跑两轮 LLM，
# 连点会把这些调用成倍放大（而且连点看到的还是同一批候选人）。
TRIGGER_MIN_INTERVAL_SECONDS = 20.0

# 发送失败隔离这个人多久不再试
SEND_BLOCK_HOURS = 24
# 低档连着几次发不出去就停发（真人不会一直追一个不回话的人）
GIVEEUP_TRIES = 2
# 只有平台明确说「这个目标发不了」才隔离该用户。平台级的失败（不支持主动消息、
# 适配器未就绪、传输层报错）不在此列：那是平台与配置的问题，隔离用户只会让一个
# 健康的人凭空消失一整天，表现为「几百小时才发一条」。
# 匹配范围必须很窄：风控、限流、网络抖动的临时失败里也可能含这些字样。
# 好友侧那一半与 `_PERMANENT_DEAD_MARKERS` 重叠（同一批字样，两种处置）——
# 「永久」那一档才是用户要的（见下面），这里保留是为了非好友侧的
# 其它不可达（对方已注销等）仍按 24h 隔离走。
#
# **群侧的字样也必须在这里**：群心流/破冰/连发三条路的隔离分支都是
# `if peer_unreachable:` 才进，「你已被移除群聊」这种 OneBot 通常包在
# `ActionFailed retcode=` 里抛出来，`_is_unreachable_error` 认不出它的话
# 连 24h 隔离都进不去——每轮照样给这个群写一遍 LLM。
_PEER_UNREACHABLE_MARKERS = (
    "请添加对方为好友", "添加对方为好友", "不是好友", "非好友", "对方不在你的好友列表",
    "好友关系不存在", "对方不是你的好友", "not friend", "add friend", "unfriend",
    "friendship", "已被删除", "已删除好友", "删除好友", "拉黑", "已拉黑",
    "对方已注销", "账号已注销",
    # 群侧（与 `_PERMANENT_DEAD_MARKERS` 同一批词）：认出来才进得了隔离分支
    "你已被移除群聊", "已被移除群聊", "被移出群聊", "移出群聊", "已移出群聊",
    "not in group", "notingroup", "群聊不存在", "群不存在",
    "群已解散", "已退出群聊", "退出了群聊", "不在群聊中", "不在该群",
)
# 「这个目标已经不存在了，别再试」的标记：平台明确说不是好友 / 已被移出群聊。
# 这些错**不会自愈**——好友删了就加不回来（对方不通过）、群散了就真散了。
# 用户原话：「关于报错 出现 请添加对方为好友/你已被移除群聊的报错就该对目标永久丢弃」。
#
# 与 `_PEER_UNREACHABLE_MARKERS` 的分工：那一档只判「这条消息发不到这个人」，
# 用 24h 隔离；这里判的是「这个目标本身没了」——**永久隔离**（`block_send` 传一个
# 远超当前时刻的 until，且 `is_send_blocked` 的语义不变：`until > now` 即隔离中）。
#
# 永久隔离**不等于删掉状态**：对方哪天回来发消息，`observe` 会清掉隔离
# （见 `_mark_send_failed` 那段「对方又发消息了」），关系账本一点不丢。
# 删掉状态才是真的丢——那会让「认识多久、聊过多少」从头开始算。
_PERMANENT_DEAD_MARKERS = (
    # 好友侧：QQ/NapCat/OneBot 的原话
    "请添加对方为好友", "添加对方为好友", "不是好友", "非好友",
    "对方不在你的好友列表", "好友关系不存在", "对方不是你的好友",
    "not friend", "not friends", "add friend", "unfriend", "friendship",
    "已被删除", "已删除好友", "删除好友", "拉黑", "已拉黑",
    "对方已注销", "账号已注销",
    # 群侧：被移出群聊（用户原话里的第二种报错）
    "你已被移除群聊", "已被移除群聊", "被移出群聊", "移出群聊", "已移出群聊",
    "not in group", "notingroup", "kicked", "群聊不存在", "群不存在",
    "群已解散", "已退出群聊", "退出了群聊", "不在群聊中", "不在该群",
)
# 平台级原因：只用来把错误说清楚，不用来隔离用户
_PLATFORM_UNAVAILABLE_MARKERS = (
    "未找到匹配", "不支持主动", "qq_official", "adapter", "平台未就绪", "平台未连接",
    "connection refused", "session not found", "session expired", "会话已失效",
)

# 「这条 umo 废了」的标记（相对于「整个平台/适配器坏了」）。见 `_umo_problem`。
_UMO_PROBLEM_MARKERS = (
    "未找到匹配", "会话已失效", "session not found", "session expired",
    "umo 可能已失效",
    # v2.1.2：umo 本身写坏了（线上出现过 `default:aiocqhttp:private`）。
    # 这是那一条会话地址的问题，不是整条链路，更不该熔断整个角色。
    "会话地址不合法", "不合法的 session", "not a valid messagetype",
)


def _umo_problem(err: str) -> bool:
    """这次失败是不是**这个 umo 本身**的问题（会话失效 / 平台解析不出）。

    与 `_platform_problem` 的区别很重要：`_platform_problem` 还包含「adapter 没加载」
    这类**全局**故障，那种才该熔断整个角色；而「未找到匹配的会话平台」在线上
    99% 是这个人自己那条 umo 废了（被删好友、换号、群散了），拿它去熔断会让
    **所有人**陪着停 15 分钟。

    线上实测（`backend.log` 19:25~19:26）：三个这样的死人连着失败三次，
    `[default] 连续 3 次发不出去，暂停生成 15 分钟` —— 于是每一轮都在「熔断中」
    空转，健康的人一条也收不到。账本里 `发送熔断 66946` 就是这么来的。
    """
    low = str(err or "").lower()
    return any(m.lower() in low for m in _UMO_PROBLEM_MARKERS)


# AstrBot 的 umo 形状是 `平台:消息类型:会话 id`，消息类型只有这三种。
_VALID_UMO_TYPES = ("GroupMessage", "FriendMessage", "OtherMessage")


def _bad_umo(umo: Any) -> str:
    """umo 一眼就不合法时返回原因，正常返回空串（v2.1.2）。

    线上有一条 `default:aiocqhttp:private`：平台名成了 "default"，消息类型成了
    "aiocqhttp"，发出去 AstrBot 直接抛「不合法的 session 字符串: private is not a
    valid MessageType」。这种 umo 每轮心跳都被挑中、每次都烧一次完整生成再失败，
    日志里只剩一行看不懂的报错。**在发送前认出来**，比事后从异常文本里猜准。
    """
    text = str(umo or "").strip()
    if not text:
        return "umo 为空"
    parts = text.split(":", 2)
    if len(parts) < 3:
        return f"umo 段数不对（{len(parts)} 段）：{text[:60]}"
    if parts[1] not in _VALID_UMO_TYPES:
        return f"umo 的消息类型不是 {parts[1][:24]!r} 这类合法值：{text[:60]}"
    if not parts[2]:
        return f"umo 没有会话 id：{text[:60]}"
    return ""


# 「平台收下了请求、但拒绝发给**这一个**目标」的标记：`ActionFailed` / `retcode=`。
# 这类失败（被禁言、群被风控、retcode 1200）和「适配器没加载」不是一回事：
# 同一次心跳里别的群/别人照常能发出去，拿它熔断整个角色纯属误伤。
_TARGET_PROBLEM_MARKERS = ("actionfailed", "retcode=")


def _target_problem(err: str) -> bool:
    """平台明确拒绝把这句发给**这一个**目标（区别于整条链路坏了）。"""
    low = str(err or "").lower()
    return any(m in low for m in _TARGET_PROBLEM_MARKERS)


# 「整条链路坏了」的标记：只有能**正面认出**这些，才允许熔断整个角色。
#
# 反过来默认（认不出就当全局故障）代价太大：线上 19:59 有一次 `ActionFailed` 的
# 异常文本是空的，`str(e) == ""`，任何按子串分类都认不出来，于是被当成全局故障
# 数进熔断，第三次就把整个角色停了 15 分钟 —— 而同一分钟别的群照常发得出去。
# 熔断的作用是止损，止损判错了就是**主动断掉所有人的消息**，所以宁可漏判。
_GLOBAL_PROBLEM_MARKERS = (
    "发送超时", "timeout", "timed out", "connection refused", "connection reset",
    "connection aborted", "broken pipe", "平台未就绪", "平台未连接", "adapter",
    "eof occurred", "cannot connect",
)


def _global_problem(err: str) -> bool:
    """这次失败是不是**整条链路**坏了（所有目标都会挂）。认不出来一律当不是。"""
    low = str(err or "").lower()
    return any(m in low for m in _GLOBAL_PROBLEM_MARKERS)


# 永久隔离的到期时刻。用「现在 + 100 年」而不是 float("inf")：
# 这个值会写进 state.json 的 `send_blocked_until`，而 json 不认 inf/nan
# （`json.dump` 默认 allow_nan=True 会写出 `Infinity`，再读回来虽能过，
# 但任何别的 json 解析器都会拒收整个文件）。100 年同时躲开了 32 位时间戳溢出。
_PERMANENT_DEAD_SECONDS = 100 * 365 * 86400.0


def _permanent_dead(err: str) -> bool:
    """平台是不是明说「这个目标已经不存在了」：不是好友 / 已被移出群聊。

    这两种报错**不会自愈**：好友删了就是删了，群散了就是散了。用户原话：
    「关于报错 出现 请添加对方为好友/你已被移除群聊的报错就该对目标永久丢弃」。
    原来它们只走 24 小时隔离，到期后下一轮心跳又把这个人选回来、又写一遍
    完整 LLM、又撞同一面墙——每轮都烧一次生成，而且占掉「尝试配额」，
    健康的人反而轮不到（一轮 25 次尝试只发出去 2 条就是这么来的）。

    与 `_is_unreachable_error` 的区别：那个返回 True 时**这里也返回 True**
    （永久是 24h 的加强），但反过来不成立——`_PERMANENT_DEAD_MARKERS`
    里的群侧字样不在 `_PEER_UNREACHABLE_MARKERS` 里。
    """
    low = str(err or "").lower()
    if not low:
        return False
    return any(m.lower() in low for m in _PERMANENT_DEAD_MARKERS)


def _exc_text(exc: Any, default: str = "原因未知") -> str:
    """异常转成**一定有字**的一句（v2.1.2）。

    线上 73 条发送失败的日志尾巴是空的（`str(e) == ""`，框架把异常 repr 吞了），
    只剩「发送失败: 」——既分不清是谁的问题，也看不出是哪一层抛的。
    补异常类型名，至少能认出是 ApiNotAvailable 还是 TimeoutError。
    """
    msg = str(exc or "").strip()
    if msg:
        return msg
    name = type(exc).__name__ if exc is not None else ""
    if name and name not in ("Exception", "BaseException"):
        return f"{name}（无消息）"
    return default


def _num(value: Any, default: float = 0.0) -> float:
    """容错取数：读不出来、或读出来不是有限值（nan/inf），一律当 default。

    两个来源都不是我们能控制的：`state.json` 是主人能手改的文件，Core 快照是另一个
    插件写的。它们出现 `"2 小时前"`、`""`、`null` 时，裸 `float()` 抛的 ValueError
    会冒泡到闸门/挑选/轮内记账，而那条链路上大多没有逐用户兜底——一条脏数据就作废
    一整轮心跳，事后还看不出是谁。

    更要紧的是 nan/inf 会**静默改变判定**，一个异常都不抛：
      * `now - nan < cooldown` 恒假 → 护栏冷却、最小间隔、48 小时冷静期全部失效
      * `nan <= stopped` 恒假 → 「停发」永不成立，她会一直追一个不回话的人
      * `nan - base < rise`、`nan < affection_min` 恒假 → 硬门槛被静默放过
      * 反过来 `inf >= 急切线` 恒真 → 凭空多出一张「很想说」的豁免券
      * `int(nan)` / `int(inf)` 则直接抛 ValueError / OverflowError
    归到 default 之后这些都变成**确定行为**，与「字段没写」同义，不再看她当天像谁。
    """
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _brief_text(value: Any) -> str:
    """门面 `brief()` 里的单行文本：只收 str / 数字，容器与布尔一律当空。

    口径与 `core_bridge._clean_text` 一致：这些值会被拼进提示词当称呼/标签，
    `str({})`、`str(True)` 那种「把脏数据变成名字/标签念出去」的路径不能有。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value).strip()
    return ""


def _brief_float(value: Any) -> Optional[float]:
    """门面 `brief()` 里的数值：读不出来 / nan / inf 一律 None（=「它没给」）。

    不能用 0 兜底：「好感 0」和「没给好感」是两件事，前者会把她对所有人的语气都
    压成陌生，后者应该退回文件里的值。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _brief_said(value: Any, limit: int = CORE_SAID_MAX) -> List[Dict[str, Any]]:
    """门面 `user.said`（`[{"text", "at"}]`）→ 生成侧认的老形状（`[{"said", "at"}]`）。

    为什么必须转：`generator._compose` 读的是 `x.get("said")`（Core 契约与
    `core_bridge.load_snapshot` 都是这个键）。门面把同一件事叫 `text`，不转的话
    门面值虽然进了 target，那句「你记得TA说过这些」却永远是空的——等于没接。
    """
    if not isinstance(value, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in value[:limit]:
        if isinstance(item, dict):
            text = _brief_text(item.get("text")) or _brief_text(item.get("said"))
            if text:
                out.append({"said": text, "at": item.get("at")})
        else:
            text = _brief_text(item)
            if text:
                out.append({"said": text, "at": 0.0})
    return out


def _ago_text(ts: Any, now: float) -> str:
    """「多久以前」的相对时间。0 / 读不出来 → 空串（表示「没有这件事」）。

    为什么单独抽出来：面板上到处是「X 分钟前」，以前有几处是写死的文案
    （`/社交自检` 的「上次结算：刚刚」不看时间戳，只要 settled 非 0 就永远是刚刚）。
    写死的时间比不写更糟——它看着像证据，实际什么也没说。统一走这一个函数，
    「显示出来的每个时间都是真从时间戳算的」这件事才有唯一入口。
    """
    value = _num(ts or 0.0)
    if value <= 0:
        return ""
    delta = max(0.0, now - value)
    if delta < 60:
        return f"{int(delta)} 秒前"
    if delta < 3600:
        return f"{int(delta / 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta / 3600)} 小时前"
    return f"{int(delta / 86400)} 天前"


def _ccb_present(data: Any) -> bool:
    """这份用户数据里有没有 Humanoid Core 的 ccb 字段（场景 / 次数 / 余韵）。

    为什么用它当「要不要显示亲密段」的总开关：AS 读不到 Core 的配置文件，
    分不清「ccb 关着」和「ccb 开着但从没进过场景」——这两种情况下 state.json
    里都没有 ccb 键。于是只认**已经有数据**这一种证据：有就显示，没有就整段不出。
    这样才能兑现「ccb 关闭 / 老版本 Core 时面板与以前逐字等价」。
    """
    if not isinstance(data, dict):
        return False
    for key in (
        "ccb_stage", "ccb_satisfy", "ccb_last_at", "ccb_turns",
        "ccb_done_count", "ccb_aftercare_until",
    ):
        if data.get(key) is not None:
            return True
    return False


def _body_asleep(body: Any) -> bool:
    """Core 契约里「她现在在睡吗」。

    读它必须用**解析**而不是真值判断：Core 的布尔字段可能是字符串（配置面板、手改
    state.json、老版本迁移都能写出来），而 `bool("false")` 是 True —— 那会把她一整天
    当成「正在睡觉」，所有主动开口整体静默。口径统一在 `desire.truthy`（与 Core 的
    `_as_bool` 同一套词表），别在各处另判一套。

    `body` 不是 dict（Core 返回了字符串/None）时按「没在睡」处理：宁可让她说一句话，
    也不要因为一个读不出来的字段把人永久静音。
    """
    if not isinstance(body, dict):
        return False
    return desire.truthy(body.get("asleep"))


def _person_flow_state(engine: Any, bid: str, now: float) -> Tuple[bool, bool]:
    """现在是不是安静时段、她是不是在睡（人物侧那两道闸）。

    私聊侧五道闸都查了这两项，只有群心流漏了；而群心流是事件驱动的（群消息一到就走，
    不经过心跳），于是深夜群里有人说话她照样插一句。

    之所以是模块级函数而不是方法：调用它的地方（群心流、事件回调、测试桩）有的只装配了
    部分依赖，`engine` 上可能没有 `core`/`_remember_night`/`_moment_of`——缺哪样就按
    「不安静、没在睡」降级，绝不因为查不到而把整轮卡死。
    """
    asleep = False
    try:
        # P2-12：on 模式不读 state.json，改用门面 brief 的自身状态。
        if SocialEngine._facade_only(engine):
            body = SocialEngine._facade_body(engine, bid)
        else:
            body = engine.core.bot_self_state(bid)
        engine._remember_night(bid, body)
        asleep = _body_asleep(body)
    except Exception as exc:
        logger.debug(f"[autonomous_social] 读取人物侧状态失败（按不安静/没睡降级）: {exc}")
    try:
        is_quiet = engine._quiet_at(bid, now)
    except Exception:
        is_quiet = False
    return is_quiet, asleep


def bot_peer_block_reason(u: Any, now: float, today: str) -> str:
    """该不该主动找这台「兄弟 bot」。空串 = 可以，否则是拒绝的理由。

    纯函数（不读时钟、不改状态），`today` 由调用方按**她所在城市**的日期传进来，
    这样日期口径与 greet/icebreak 那些按城市日期记的账一致。

    三道闸（v1.28.16，缺一不可）：

    * 从没聊过（`message_count < 1`）→ 不主动。兄弟 bot 可能只是同进程里另一个
      身份的账号，主动凑上去等于对着陌生 bot 打招呼；
    * 距 `bot_peer_last_sent` 不到 `BOT_PEER_MIN_GAP_SECONDS`（6 小时）→ 不发。
      这是防「两台 bot 互相秒回」的主要一道：一轮对话里她最多接一句；
    * `bot_peer_sent_day == today` 且 `bot_peer_sent_count >= BOT_PEER_DAILY_CAP`（1）
      → 不发。6 小时能挡住「一轮」，挡不住「一天四轮」，日上限补上这个洞。

    坏值（state.json 手改、nan、字符串）一律按「没写过」处理：读不出的时间戳
    当 0（= 不拦 6 小时闸）、读不出的计数当 0（= 没到日上限）。宁可少拦一次
    （后面还有 6h/日上限在这些字段写坏时也失效）的极端情况，也不让一个坏字段
    把整轮心跳抛穿——这个函数跑在 `_speak_inner` 的早段，抛穿会作废整轮。
    """
    data = u if isinstance(u, dict) else {}
    try:
        message_count = int(_num(data.get("message_count", 0) or 0))
    except (TypeError, ValueError):
        message_count = 0
    if message_count < 1:
        return "没跟这台 bot 聊过，不主动搭话"
    last_sent = _num(data.get("bot_peer_last_sent", 0) or 0)
    try:
        now = float(now)
    except (TypeError, ValueError):
        now = 0.0
    if not math.isfinite(now):
        now = 0.0
    # last_sent 在未来（墙钟回拨/坏数据）时 `now - last_sent` 是负数，同样 < 6h，
    # 于是继续不发——与所有其它冷却字段的口径一致：宁可等，不误发。
    if last_sent > 0 and now - last_sent < BOT_PEER_MIN_GAP_SECONDS:
        remain = max(0.0, BOT_PEER_MIN_GAP_SECONDS - (now - last_sent))
        return f"距上次找这台 bot 还不到 6 小时（还差 {int(remain / 60)} 分钟），先不找"
    sent_day = str(data.get("bot_peer_sent_day", "") or "")
    if sent_day and sent_day == str(today or ""):
        try:
            sent_count = int(_num(data.get("bot_peer_sent_count", 0) or 0))
        except (TypeError, ValueError):
            sent_count = 0
        if sent_count >= max(1, BOT_PEER_DAILY_CAP):
            return "今天已经主动找过这台 bot 一次了，明天再说"
    return ""


def note_bot_peer_sent(u: Dict[str, Any], sent_ts: float, today: str) -> None:
    """记一次「已经主动找过这台兄弟 bot」（只在发送成功后调用）。

    `bot_peer_last_sent` 与 `bot_peer_sent_day`/`bot_peer_sent_count` 分工与 greet 的
    `greet_at`/`greet_day` 相同：前一个是「多久前」，后两个是「哪天、几次」。
    跨天时计数从头开始，否则昨天那条会把今天的额度永久吃掉。
    """
    if not isinstance(u, dict):
        return
    try:
        ts = float(sent_ts)
    except (TypeError, ValueError):
        ts = 0.0
    u["bot_peer_last_sent"] = ts if math.isfinite(ts) and ts > 0 else 0.0
    day = str(today or "")
    if day and str(u.get("bot_peer_sent_day", "") or "") == day:
        try:
            u["bot_peer_sent_count"] = int(_num(u.get("bot_peer_sent_count", 0) or 0)) + 1
        except (TypeError, ValueError):
            u["bot_peer_sent_count"] = 1
    else:
        u["bot_peer_sent_day"] = day
        u["bot_peer_sent_count"] = 1


def _life_line_used(line: Any, segments: Any) -> bool:
    """这条生活素材是不是真的被写进了发出去的话里。

    素材行是「整理个案笔记」这种短语，模型会扩写成「刚整理完个案笔记，累得不想动」
    ——所以按**子序列**认，而不是字符串包含：素材里的每个字按顺序出现就算用过。
    这样「正在整理个案笔记」和「刚整理完笔记」都能命中同一条素材，又不会把无关的
    素材算成用过（否则一次破冰会把整本生活账都记成已用）。
    """
    key = _norm_life_key(line)
    if not key:
        return False
    body = "".join("".join(str(seg or "").split()) for seg in (segments or []))
    if not body:
        return False
    it = iter(body)
    return all(ch in it for ch in key)


def _event_text(text: Any) -> str:
    """去掉括号动作与标点，只留正文——比「是不是同一件事」时不该被动作干扰。"""
    body = _ACTION_SPAN_RE.sub("", str(text or ""))
    return re.sub(r"[\s\u3000，。！？、,.!?;:：；…—\-~～\"'“”‘’()（）\[\]【】]+", "", body)


# 纯功能字组成的「共同片段」不算同一件事：「我刚」「了壶」「把窗」这种重合到处都是。
_EVENT_STOP_CHARS = frozenset(
    "刚了的是在把我和你她他它就还也都很有这那个一上下里到与么呢吧啊着过要会能"
)
# 共同片段至少这么长才算「同一件事」的证据（「睡0小时」「洒了半桌」这种）。
EVENT_RUN_MIN = 3
# 字符集合重合度：比 bigram 松，用来抓「换个说法的同一件事」。
EVENT_CHAR_RATIO = 0.30


def _common_run(a: str, b: str) -> str:
    """最长**连续**公共子串（不是子序列）。

    子序列会把「刚…泡茶…洒了半桌」和「泡茶…洒了半桌」算成同一件事，也会把毫不相干
    的两句因为共享几个功能字算成同一件事；连续片段才是「同一件事」的可靠证据。
    """
    if not a or not b:
        return ""
    best_len, best_end = 0, 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best_len:
                    best_len, best_end = cur[j], i
        prev = cur
    return a[best_end - best_len:best_end]


def _same_event(a: Any, b: Any, bigram_ratio: float = GROUP_SEGMENT_DUP_RATIO) -> bool:
    """这两段说的是不是同一件事（v2.2.7 / issue #3）。

    三条任一成立即算：措辞级 bigram 高度重合 / 字符集合重合度高 / 有一段够长的
    共同连续片段。第三条是主力：「刚醒，睡0小时」和「才睡0小时就醒了」措辞差得远，
    但共享「睡0小时」这 4 个字——线上 17 秒 4 条说的就是这一件事。
    """
    ta, tb = _event_text(a), _event_text(b)
    if not ta or not tb:
        return False
    try:
        if _jaccard(_bigrams(ta), _bigrams(tb)) >= bigram_ratio:
            return True
        if _jaccard(set(ta), set(tb)) >= EVENT_CHAR_RATIO:
            return True
    except Exception:
        return False
    run = _common_run(ta, tb)
    if len(run) >= EVENT_RUN_MIN and not all(ch in _EVENT_STOP_CHARS for ch in run):
        return True
    return False


# 碎片段：短、且没有句末落点。线上真机（22:18:52–22:18:57）四条连发：
#   「窗边伸了个懒腰」「眼睛闭了会儿」「骨头都松了。你刚才那句来抱抱」「还暖着呢。…」
# 前两条就是被拆出来的半截话——一段话被拆成弹幕，读起来像她喘不上气。
# v2.2.45：原来这里还有一条 `len(body) >= FRAGMENT_MIN_CHARS` 的早退（8 字），
# 真机（2026-11-11 19:10–19:12）里被切出来的段都在 8~27 字，于是全部判定「不碎」，
# 一句话被拆成 4 条弹幕：「滚烫的汤顺着食道暖进心里了」「那股香气钻在舌尖挥之不去」
# 「可惜眼下这口热气腾腾的汤呀」「少人陪着分食呢。💕」。长度与「说没说完」无关，
# 现在只看落点：有句末标点才算说完。
_FRAGMENT_TAIL = ("。", "！", "？", "…", "~", "～", "!", "?", ".", "”", "’", "」", "』")
# 问句/邀约本身就是完整的一句（「你要不要也来」「来抱抱」），不该被当碎片吞进上一句。
# v2.2.45：把「吧|啊|呀|嘛|么」从这一支删掉——「…这口热气腾腾的汤呀」不是完整句，
# 语气词只说明她想收尾，不代表话已经说完了。
_FRAGMENT_SELF_CONTAINED = re.compile(
    r"要不要|有没有|是不是|好不好|行不行|好吗|行吗|吗|呢？|？|\?"
)
# 合并上限：两段并起来超过这个字数就不再并，避免把整条发言糊成一大坨。
FRAGMENT_MERGE_MAX_CHARS = 90
# 判断「说没说完」时，先剥掉结尾的表情/空白再看标点——「少人陪着分食呢。💕」
# 是说完的，「…这口热气腾腾的汤呀」才是没说完。
_TRAIL_KEEP = "\u4e00-\u9fff0-9A-Za-z。！？…~～!?.”’」』"
# 语气词收尾：短句（≤12 字）就是完整的一句（「那你早点睡吧」「好呀」）；
# 长句里同样的语气词只表示她想收尾，话还没说完（「…这口热气腾腾的汤呀」）。
_FRAGMENT_SOFT_TAIL = ("吧", "啊", "呀", "嘛", "么", "啦", "哦", "喔")
FRAGMENT_SOFT_MAX_CHARS = 12


# v2.2.45：Core 那边这个人的 name 可能只是 UID 数字串（真机：roles[bid].users[uid]
# 的 name/display_name/nickname 全是 "3391908372"），而 aso 自己的名片账本里是「玄黄玲珑」。
# 原取值链 Core 优先，于是提示词把「3391908372」当称呼喂给模型，模型受不了就自己编了
# 一个「星辰」，连续五条都这么叫。名字不可用就该往下回退，而不是硬塞。
def _usable_call_name(name: Any, uid: str = "") -> str:
    """这个名字配不配当称呼。纯数字/纯符号/等于 uid/太短 一律不认。

    v2.2.46：判据下沉到 `textutil.usable_call_name`，生成侧（`_bond_line`）用同一份，
    免得一处洗干净、另一处又把数字串当「她一直这么叫」。
    """
    try:
        return usable_call_name(name, uid)
    except Exception:
        pass
    text = str(name or "").strip()
    if len(text) < 2:
        return ""
    bare = "".join(text.split())
    if not bare or bare == str(uid or "").strip():
        return ""
    if re.fullmatch(r"[0-9０-９]+", bare):
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", bare):
        return ""
    return text


def _is_fragment(seg: Any) -> bool:
    """Deprecated compatibility check; output segmentation is left to the model."""
    return False


def _merge_fragments(segments: List[str], waits: List[float]) -> Tuple[List[str], List[float]]:
    """Deprecated compatibility helper; preserve every generated segment and delay."""
    return list(segments or []), list(waits or [])



# v2.2.26：同一次发言内部判重，只认「几乎在说同一句」。
# 回放 209 个历史连发簇：按 `_same_event_text` 会删掉 14 段，其中 5 段其实
# 是另一个念头（`叠着衣服的手都懒得抬` 被 `叠衣服正巧把情绪捋顺了` 吃掉、
# `后来想清楚了吗` 被 `你上次说的「你最好想清楚」` 吃掉、`那句「没意思」说得
# 倒轻巧` 被`昨夜梦见汝那点温存`吃掉）。真该删的 9 段 bigram 都在 0.26 以上，
# 误删的 5 段都 ≤0.12，中间有清晰间隙，所以这里另立一套更严的阈值。
_SEGMENT_DUP_BIGRAM = 0.25
_SEGMENT_DUP_OVERLAP = 0.70
_SEGMENT_QUESTION = re.compile(
    r"[？?]|吗|呢|什么|怎么|哪|谁|多久|几时|好不好|行不行|要不要"
)


def _near_verbatim(a: str, b: str) -> bool:
    """两段是不是「几乎同一句」——同一次发言里删段只许用这个判据。

    只看**内容字**（去掉「本宫/方才/用蹄子夹着」这些模板字），而且要求
    一段是另一段的子串，或者内容字重合足够高。回放 209 个历史连发簇时，
    这样刚好放过 5 段「其实是另一个念头」的句子（`后来想清楚了吗` 与
    「你最好想清楚」、`那句「没意思」说得倒轻巧` 与「昨夜梦见汝那点温存」）。
    """
    try:
        ca, cb = _event_content(a), _event_content(b)
        if not ca or not cb:
            return False
        na, nb = "".join(ca), "".join(cb)
        if na in nb or nb in na:
            return True
        if _jaccard(_bigrams(na), _bigrams(nb)) >= _SEGMENT_DUP_BIGRAM:
            return True
        return (
            min(len(ca), len(cb)) >= 6
            and _content_overlap(ca, cb) >= _SEGMENT_DUP_OVERLAP
        )
    except Exception:
        return False


def _dedupe_same_event_segments(
    segments: List[str], waits: List[float]
) -> Tuple[List[str], List[float]]:
    """同一次发言里两段说的是同一件事，只留前面那段（v2.2.22）。

    线上真机：`折腾半天，总算把晚饭备好了` 和 1 秒后的 `总算把晚饭备好了`
    是同一条回复拆出来的两段；`傍晚用蹄子夹着锅柄把妹妹带的东西热了一锅`
    之后又发 `把妹妹带来的东西热了一锅`。同一件事在一次发言里说两遍，
    不是「想到什么说什么」，是把一句话说了两遍。
    """
    segs = [str(s or "") for s in (segments or [])]
    ws = [float(w or 0.0) for w in (waits or [])]
    if len(segs) < 2:
        return segs, ws
    kept: List[str] = []
    kept_idx: List[int] = []
    for idx, seg in enumerate(segs):
        # 问句是「这一轮要问对方的那句话」，删了就成了半截话。
        if _SEGMENT_QUESTION.search(seg):
            kept.append(seg)
            kept_idx.append(idx)
            continue
        dup = ""
        for old in kept:
            try:
                if _near_verbatim(seg, old):
                    dup = old
                    break
            except Exception:
                continue
        if dup:
            logger.info(
                f"[autonomous_social] 同一次发言里重复了同一件事，只发前面那段："
                f"{seg[:40]!r}（与 {dup[:40]!r} 是同一件事）"
            )
            continue
        kept.append(seg)
        kept_idx.append(idx)
    if len(kept) == len(segs):
        return segs, ws
    if len(kept) <= 1:
        return kept, []
    new_ws = [ws[i] if i < len(ws) else 0.0 for i in kept_idx[1:]]
    return kept, new_ws


def _cap_group_segments(
    segments: List[str], waits: List[float], cap: int, hard_len: int = 0
) -> Tuple[List[str], List[float]]:
    """Keep generated text intact; an over-cap draft is rejected, never merged."""
    segs = list(segments or [])
    if cap > 0 and len(segs) > cap:
        return [], []
    if any(not str(segment or "").strip() for segment in segs):
        return [], []
    return segs, list(waits or [])[: max(0, len(segs) - 1)]


# ─── 长段按句末切开，而不是整条丢掉（v4.0.0）─────────────────────
#
# 背景：verify_hard_safety 对超长是**整条拒发**（「发送文本超过单条长度上限」），
# 而长段恰恰是「她这次真想说点什么」的样子——越想好好说话，越容易被丢掉，
# 用户看到的就永远是短句和碎片。这里只做一件事：在句末边界把一段切成几条，
# 内容一个字都不删。
#
# 边界只认句末标点与换行（不切在逗号上，那样读起来是断气）；切完仍然超限的
# 单句原样留着，交给长度上限拒发——宁可丢，也不把句子拦腰截断凑长度。
_SEGMENT_BREAKS = frozenset("。！？…～!?\n；;")
# 切开后的段间停顿：1.2~2.4 秒。真人打完一句会停一下，连发两条却零间隔最假。
_SPLIT_WAIT_RANGE = (1.2, 2.4)


def _last_break_before(text: str, limit: int) -> int:
    """在 text 的前 limit 个字符里找最后一个句末标点的位置（返回下标+1，找不到返回 0）。"""
    best = 0
    for i, ch in enumerate(text[:limit], start=1):
        if ch in _SEGMENT_BREAKS:
            best = i
    return best


def _split_one_segment(text: str, limit: int) -> List[str]:
    """把一段超长文本按句末切开；切不开（整句超过上限）时原样返回。"""
    rest = str(text or "").strip()
    pieces: List[str] = []
    while len(rest) > limit:
        cut = _last_break_before(rest, limit)
        if cut <= 0:
            # 这一截里没有可以下刀的句末标点：不硬截断，剩下的整段交回上层。
            return pieces + [rest] if pieces else [text]
        head = rest[:cut].strip()
        if head:
            pieces.append(head)
        rest = rest[cut:].strip()
    if rest:
        pieces.append(rest)
    return [p for p in pieces if p] or [text]


def _split_oversize_segments(
    segments: List[str], waits: List[float], max_length: int
) -> Tuple[List[str], List[float]]:
    """把超过单条上限的段按句末切开，返回新的 (段, 段间等待)。

    段数没变就原样返回（连 waits 都不碰），保证这条路径对「本来就正常」的草稿
    零影响——只有真的超长时才多出几条。
    """
    limit = int(max_length or 0)
    segs = [str(s or "") for s in (segments or [])]
    if limit <= 0 or not segs:
        return segs, list(waits or [])
    out: List[str] = []
    for seg in segs:
        if len(seg) <= limit:
            out.append(seg)
        else:
            out.extend(_split_one_segment(seg, limit))
    if len(out) == len(segs):
        return segs, list(waits or [])
    return out, [
        round(random.uniform(*_SPLIT_WAIT_RANGE), 1) for _ in range(max(0, len(out) - 1))
    ]


# 沉默满 SILENT_CHECKIN_DAYS 天时那一句。固定成一句话、不提问、不要回复：
# 它的作用是「我在」而不是「你为什么不回我」。
SILENCE_CHECKIN_TEXT = "我在，你忙你的"

# 同一句固定文本的节流（v4.3.7）。线上至少 6 个用户收到同一句「我在，你忙你的」，
# 观感就是她只会说这一句；而长期不回的一个人会反复收到，像定时催收。
# * 同一用户：SILENCE_CHECKIN_MIN_DAYS 天内只发一次（原来每段沉默一次，
#   对方一直不回就一直重来）；
# * 全局：SILENCE_CHECKIN_GLOBAL_GAP_DAYS 天内只发给某一个人一次
#   （同一句在多人之间轮流转，比不发更假）。
SILENCE_CHECKIN_MIN_DAYS = 30.0
SILENCE_CHECKIN_GLOBAL_GAP_DAYS = 7.0

# 这些由头是「她想说」的那一侧（早安/约定/续聊/回访），模型的一句 NO 不该把它们
# 抹掉——llm_gate 打开时，它们走「带着否决理由再写一次」，而不是直接丢弃。
_VETO_OVERRIDE_CATEGORIES = frozenset({"greet", "promise", "continue", "loop"})





# ─── 一条主动消息至少得是一句能独立看懂的话（v2.1.2）───────────────
#
# 线上真实记录里大量 3~6 字的碎片：「水壶在响」「灯灭了」「水刚坐上了」
# 「换了杯热的」，同一件小事十分钟内分别发给好几个人。模型把「由头」当成
# 清单上的一项打勾，主语谓语全挤掉，只剩一个场景名词——用户看到的就是「假」。
#
# 只在**分享/叙述**类消息上生效：问候、随口一句、对时间的反应本来就该短
# （MESSAGE_TYPES 里 casual_hello 的 style_hint 就是「一句就够」），
# 用长度去卡它们只会把「晚安」这类合理短句全杀掉。
THIN_BODY_MIN_CHARS = 6
THIN_EXEMPT_TYPES = frozenset({
    "greeting", "casual_hello", "react_time", "check_in", "closer",
})
THIN_EXEMPT_CATEGORIES = frozenset({"greet", "closer"})

_ACTION_SPAN_RE = re.compile(r"[（(][^）)]*[）)]")
_WORDY_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]")


def _body_chars(text: Any) -> int:
    """数「有信息量的字」：去掉括号动作、标点、emoji、空白之后还剩几个。

    括号里的动作（(蜷在被窝里)）是画面，不是内容；「(蜷在被窝里) 晚安」这种
    靠动作撑起来的句子正文是空的，用户读到就是一句没有信息的话。
    """
    body = _ACTION_SPAN_RE.sub("", str(text or ""))
    return len(_WORDY_RE.findall(body))


def _thin_reason(text: Any, meta: Any) -> str:
    """分享类消息正文太空时返回原因，正常返回空串（v2.1.2）。

    豁免按**消息类型和通道**走，不按长度硬卡：问候、随口一句、收尾本来就该短。
    """
    meta = meta if isinstance(meta, dict) else {}
    if str(meta.get("msg_type") or "") in THIN_EXEMPT_TYPES:
        return ""
    if str(meta.get("category") or "") in THIN_EXEMPT_CATEGORIES:
        return ""
    thin = _body_chars(text)
    if thin >= THIN_BODY_MIN_CHARS:
        return ""
    return (
        f"正文只有 {thin} 个字（去掉括号动作和标点），像半句话——"
        "要分享就让人看懂是什么事"
    )


class _SendFailed(Exception):
    """发送失败。

    unknown=True：投递结果未知（超时/连接中断），消息可能已经送达，
    再发一次就是给同一个人发两条一样的。
    peer_unreachable=True：平台明确说这个目标发不了（非好友/已注销），才值得隔离该用户。
    permanent=True：平台明说这个目标**已经不存在了**（不是好友 / 已被移出群聊）。
        这类错不会自愈，处置是永久隔离，而不是 24 小时后放回来再撞一次墙。
        它是 `peer_unreachable` 的加强版，所以两者会同时为真。
    """

    def __init__(
        self,
        message: str,
        *,
        unknown: bool = False,
        peer_unreachable: bool = False,
        permanent: bool = False,
    ) -> None:
        super().__init__(message)
        self.unknown = unknown
        self.peer_unreachable = peer_unreachable
        # 永久档必须同时算「这个人发不了」：下游有几处只读 peer_unreachable
        # （`_send_with_retry` 的 early return、群心流的隔离分支），漏了它
        # 那些路就只会给 24h 隔离。
        self.permanent = bool(permanent)
        if self.permanent:
            self.peer_unreachable = True


class _SendResult(tuple):
    """`_send_with_retry` 的返回：仍是 (是否成功, 最后错误, 是否「对这个人发不了」)。

    为什么用 tuple 子类、而不是 dataclass 或加第四个元素：这个方法有 5 个调用点，
    既有测试桩里还有 `ok, err, peer = await ...` 这样的解包（tests/test_v200_engine.py、
    tests/test_v1273_review_fixes.py 的 `_send` 桩直接返回普通三元组）。改形状会把
    不相关的调用点全改一遍。多带的 `local_skip` 只在需要区分的调用点用
    `_is_local_skip()` 读；普通三元组读不到属性就当 False，老调用点行为逐字不变。
    """

    def __new__(
        cls,
        ok: bool,
        err: str = "",
        peer_unreachable: bool = False,
        local_skip: bool = False,
    ) -> "_SendResult":
        obj = super().__new__(cls, (bool(ok), str(err or ""), bool(peer_unreachable)))
        # 不声明 __slots__：tuple 子类实例要有 __dict__ 才挂得上这个标记。
        obj.local_skip = bool(local_skip)
        return obj


def _is_local_skip(result: Any) -> bool:
    """这次「没发出去」是不是插件自己主动跳过的（安静时段/按人冷却/坏 umo/平台熔断）。

    为什么必须和真实失败分开：本地跳过是「此刻不该发」，不是「TA 收不到」。
    下游那几笔账（投递账本、发送失败退避、giveup、last_failed、群隔离）的语义
    全是后者；照记的话，安静时段一过就有一批人背上「发不出去」的账，
    平台恢复后她反而不再主动找他们——这正是 v2.1.6 线上「安静时段过后名单用户
    集体收不到消息」的成因之一。
    """
    return bool(getattr(result, "local_skip", False))


# 回访那件事之前，这场话至少凉下来多久：还在你来我往时问「后来呢」太急
LOOP_QUIET_GAP_SECONDS = 1800.0

# 早晚问候只对最近有来往的人发：几天没说话的人每天收一句早安，那不是问候是群发
GREET_FRESH_SECONDS = 4 * 86400.0

# TA 一直没开口、她自己已经主动发了这么多条之后，「没有正事」的主动开口（分享/念想/
# 另起话题）就静下来，只留问候（早/晚安，本来就不指望回）与到点的由头，直到 TA 再次开口。
#
# 真人不会一直追一个不回话的人：发两三条没回应，就会等对方先开。
# 用 `silent_sent`（TA 沉默期内的主动条数）而不是 `no_reply_streak`：后者要等
# 回复窗口（12 小时）过了才 +1，实测「一直发、他一句不回」 4 天才涨到 2，太迟钝。
COLD_SILENCE_SENT = 3

# ─── 闸门原因码（v2.1.3）───────────────────────────────
#
# 每一个「没发出去」都要留下机器可读的码，写进状态、可回放。内存里留最近 64 条
# 够看一个心跳周期；落盘砍到 32 条——state.json 每次全量重写，明细留太多只会让
# 「这文件怎么这么大」变成新的排查负担。窗口固定 24 小时，与状态页「最近 24 小时」
# 的口径一致。
GATE_TRACE_MAX = 64
GATE_TRACE_PERSIST = 32
GATE_REPORT_HOURS = 24.0
# 「TA 的话还没说完」信号的有效期。input_state 只给等待码，不负责过期；
# 半小时后对方自己接上了，旧信号就不该继续拦着主动消息。
UNFINISHED_WAIT_SECONDS = 1800.0

# ─── 兄弟 bot 可聊、但严格防刷屏（v1.28.16）──────────────
#
# 多 bot 同进程部署时，兄弟 bot 的私聊消息以前被 observe 直接丢掉，于是它永远
# 进不了用户账本、也永远不会被主动找。现在照常记录（它是个会回话的对象），但主动
# 找它必须极克制：真实使用里两台 bot 互相「你一句我一句」会刷成无限对话。
# 这三道是 social 侧的第二道闸；Core 侧还有「同机 bot 互聊最多连续 3 轮」，
# 两边各自独立把关、互不依赖（任何一边修好都能单独生效）。
TZ_MISMATCH_MINUTES = 120        # 配置时区和本机时区差这么多小时……不，这么多分钟，就必须说出来（v2.2.36）
BOT_PEER_MIN_GAP_SECONDS = 6 * 3600.0   # 距上次主动找它至少隔 6 小时
BOT_PEER_DAILY_CAP = 1                  # 每天最多主动找它 1 次

# 群活跃度用的内存时间戳保留多久（秒）。只为算 `groupflow.activity_score`，
# 不落盘：重启后从空开始，前几分钟按「群里冷」处理——而活跃度只用于抑制，
# 所以重启的后果最多是少接一句，不会凭空多开口。
GROUP_ACTIVITY_KEEP_SECONDS = 1800.0

# ─── v2.1.8 群聊发言质量 ───────────────────────────────────────
#
# 用户原话三句：「群聊接不上话」「破冰全是低质询问」「群聊心流就不该有在睡觉必须
# 不能接话的，谁说不能迷迷糊糊的」。下面这几个常量就是这三句的量化口径。
#
# 群上下文窗口：旧实现直接把 context_inject_count（默认 5）当条数，用户配 0 时群路径
# 还被 max(1, … or 5) 强塞 5 条；5 条消息在活跃群里只够看半分钟前的事，模型当然接不上。
# 群路径至少 12 条，用户配得更大就听用户的；上限 40 防 token 爆炸（一条群消息几百字时
# 40 条已经上万 token）。
GROUP_CONTEXT_INJECT_DEFAULT = 12
GROUP_CONTEXT_INJECT_MIN = 4
GROUP_CONTEXT_INJECT_MAX = 40

# 睡着时的群心流（drowsy）：不再硬拦，但比清醒时窄得多——同一个群 30 分钟最多一条，
# 且群活跃度要到 0.6（清醒时门槛是 groupflow.FLOW_ACTIVITY_MIN，约 0.15）。
# 30 分钟的依据：迷糊着接一句是「半梦半醒听到热闹搭个腔」，连着接三条就是刷屏。
FLOW_DROWSY_GAP_SECONDS = 1800.0
FLOW_DROWSY_ACTIVITY_MIN = 0.6

# v2.2.1：群里没人叫她的时候，插话里出现「你/您」几乎一定是在回应某一句具体的话。
# 线上被投诉的那几条全是这个形状（「那你先扛得住我四蹄踩」「这胃口是真不小」）——
# 她没被叫，却在跟某一个人对话，观感就是「别人没叫她，她像被叫了一样」。
# 「你们」是对全场说的，放行。
_SIDEWAYS_YOU_RE = re.compile(r"您|(?<!你)你(?!们)")
# 整条只是附和：这种话不带任何新东西，群里读起来就是「接了个不存在的话」。
_PURE_ECHO_RE = re.compile(
    r"^\s*(?:确实|是啊|对的|真的|哈哈+|笑死|绝了|好家伙|可以可以|是这样的|那可不)"
    r"[\s，,。.！!~～…·]*$"
)
# v2.2.2：插话必须带一件她自己的具体事，要么不发。用户原话是「插话里必须带一件
# 她自己的具体事，要么不发」「必须保质量」——群里的插话应该是「她正在过的日子」
# 顺带说一句，不是对别人话题的点评。所以判据两条同时满足才算过：
# ①整条里有第一人称（我/咱/俺）；②有一个具体的动作或物件（躺着、烧水、杯子、
# 沙发、翅膀……）。只有评价、没有她自己的事 → 不发。
_SELF_MARKERS = ("我", "咱", "俺")
_FLOW_SELF_ANCHOR_WORDS = frozenset("""
睡 醒 躺 坐 站 趴 蜷 窝 眯 发呆 打盹 伸懒腰 打哈欠 出门 回家 下楼 上楼 散步
走 跑 爬 蹲 靠 抱 摸 拍 敲 按 翻 拎 端 夹 塞 洗 晾 收 擦 扫 煮 烧 泡 冲 倒
喝 吃 咽 嚼 啃 舔 闻 看 听 盯 写 画 读 唱 弹 练 开 关 吹 裹 盖 披 穿 换 揉 晒
水 茶 咖啡 牛奶 面 饭 粥 蛋 汤 杯 壶 碗 盘 锅 手机 耳机 书 本子 笔 纸
窗 阳台 厨房 客厅 卧室 沙发 床 被子 枕头 毯子 外套 毛巾 药 闹钟
翅膀 蹄子 尾巴 耳朵 头发 爪子 毛 角 蹄
""".split())


def _flow_personal_detail_issue(text) -> str:
    """v2.2.2：整条插话里必须有一件她自己的具体事。返回空串表示通过。"""
    body = str(text or "")
    if not any(marker in body for marker in _SELF_MARKERS):
        return "没带她自己的具体事（整条没提她自己）"
    if not any(word in body for word in _FLOW_SELF_ANCHOR_WORDS):
        return "没带她自己的具体事（只有评价，没有她此刻在做什么）"
    return ""


_LEAD_CLAUSE_RE = re.compile(r"[，,。！!？?；;\n]")
# 开口的语气词与「评论腔」起手：剥掉之后再看首句是不是她自己的事。
_LEAD_STRIP = (
    "哈哈", "嘿嘿", "嗯", "哦", "噢", "诶", "哎", "唔",
    "看起来", "听起来", "说起来", "说实话", "讲真", "话说", "其实",
    "确实", "不过", "反正", "感觉",
)


def _flow_lead_issue(text) -> str:
    """v2.2.2：插话的首句必须是她自己，不能上来就接别人的话。返回空串表示通过。

    用户投诉的原话是「别人没叫他搞得好像别人叫他了一样」。当晚真正发出去的是
    「三个也够了，别折腾了，我再眯会儿……」——整条含「我」也含「眯」，只按
    「有没有她自己的事」判是拦不住的：它的问题在**开口就在回应**，在替那场
    「留几个 AI」的讨论下结论。

    所以单独判首句：第一个停顿之前的小句里，必须有第一人称，或一件具体的
    动作/物件。上来就评价别人聊的事（「三个也够了」「和弦转换卡住太正常了」
    「看起来今天挺冷」）一律不发。
    """
    body = str(text or "").strip()
    if not body:
        return ""
    lead = _LEAD_CLAUSE_RE.split(body, 1)[0]
    changed = True
    while changed:
        changed = False
        lead = lead.strip()
        for word in _LEAD_STRIP:
            if lead.startswith(word):
                lead = lead[len(word):]
                changed = True
    lead = lead.strip()
    if not lead:
        return ""
    if any(marker in lead for marker in _SELF_MARKERS):
        return ""
    if any(word in lead for word in _FLOW_SELF_ANCHOR_WORDS):
        return ""
    return "开口就是在接别人的话（首句没有她自己），不发"


def _flow_quality_issue(segments, openings=None) -> str:
    """Compatibility shim; ordinary group style is not a delivery gate."""
    return ""


# v2.2.2：破冰/起话头的「具体」词表。判的是「有没有一件落地的事」，
# 不是「有没有『我』」——模型常把第一人称省掉（「下午去银行回来路上买了花」），
# 硬要「我」会误杀；而「早啊，今天风挺大」这种空话一个词都命中不了。
# 这张表**只给群主动消息用**，心流那条仍走 `_FLOW_SELF_ANCHOR_WORDS`。
_GROUP_CONCRETE_WORDS = tuple(_FLOW_SELF_ANCHOR_WORDS) + (
    "买", "银行", "路", "花", "饭", "菜", "超市", "公交", "地铁", "回家", "回来",
    "出门", "路过", "街", "店", "手机", "电脑", "书", "衣服", "洗", "晾", "收拾",
    "做饭", "吃饭", "茶", "咖啡", "窗", "门", "灯", "光", "影",
    "声音", "楼下", "屋里", "朋友", "工作", "写", "看", "听", "练", "学", "醒",
    "站", "坐", "走", "跑", "爬", "翻", "擦", "拖", "扫", "煮", "烧", "倒", "端",
    "拿", "放", "抱", "背", "穿", "脱", "换", "开", "关", "推", "拉", "挪", "钻",
    "凉", "热", "冷", "空", "懒", "闷", "亮", "暗", "斜", "落", "湿", "响",
)




def _species_safe(engine: Any, bid: str) -> str:
    """取角色种族，取不到一律空串（v2.2.7）。

    验收层和素材兜底都要用它，而这两处会被大量最小替身直接调用；替身上没有
    `_species_of` 时不能因此整条路径炸掉——物种只是「更准」，不是「必需」。
    """
    try:
        return str(engine._species_of(bid) or "")
    except Exception:
        return ""


def _private_gate(engine: Any) -> bool:
    """私聊总开关（v2.2.10）：`allow_private_chat`。

    用 getattr 取而不是直接 self._private_allowed()——测试里的最小替身没有这个方法，
    直接点会 AttributeError 把整条路炸掉。替身按「开」处理：替身测的是别的行为，
    不该因为总开关缺席而全红。
    """
    fn = getattr(engine, "_private_allowed", None)
    if fn is None:
        return True
    try:
        return bool(fn())
    except Exception:
        return True


def _group_gate(engine: Any) -> bool:
    """群聊总开关（v2.2.10）：`allow_group_chat`。语义同 `_private_gate`。"""
    fn = getattr(engine, "_group_allowed", None)
    if fn is None:
        return True
    try:
        return bool(fn())
    except Exception:
        return True


def _group_gate_block(engine: Any, code: str, text: str, **detail: Any) -> bool:
    """群聊侧闸门记账，**永远返回 False**。

    私聊有 37 处 `_gate_blocked`，群聊原来只有 self.log：状态页的「没发出去
    的原因」全是私聊口径，群侧一条都不留痕（线上 353 次 global_proactive_gap
    其实一次都不是群里发生的）。这里一次做两件事——记进闸门报表（码带 group.
    前缀）并落到群记录上，让「群社交状态」与 /触发群发言 能说出具体原因。
    """
    # 码统一成 group.<短名>：调用点写的是 group_binding 这类下划线名，直接再
    # 加 "group." 会拼成 group.group_binding——两层面板排行既难读，也没法和
    # 日志里的原因码对上。这里一处归一，调用点不用改。
    _raw_code = str(code or "").strip() or "unspecified"
    for _prefix in ("group.", "group_"):
        if _raw_code.startswith(_prefix):
            _raw_code = _raw_code[len(_prefix):]
            break
    _full_code = "group." + _raw_code
    # 记账之外仍旧打日志：线上排障第一眼看的还是日志，改记账不能把原有那行
    # 「另一个角色 30 秒前刚在这个群说过话」弄没。
    try:
        _log = getattr(engine, "log", None)
        if callable(_log):
            _log(text)
    except Exception as exc:
        logger.debug(f"[autonomous_social] 群闸门日志失败: {exc}")
    try:
        _gate_note(engine, _full_code, text, **detail)
    except Exception as exc:  # 记账失败不能顶掉闸门结论
        logger.debug(f"[autonomous_social] 群闸门报表记账失败: {exc}")
    try:
        st = getattr(engine, "state", None)
        note = getattr(st, "note_group_block", None)
        bid = str(detail.get("bid") or "")
        gid = str(detail.get("gid") or "")
        if callable(note) and bid and gid:
            now = detail.get("now")
            if now is None:
                try:
                    now = engine._time()
                except Exception:
                    now = 0.0
            note(
                bid,
                gid,
                _full_code,
                text,
                mode=str(detail.get("mode") or ""),
                now=float(now or 0.0),
            )
    except Exception as exc:
        logger.debug(f"[autonomous_social] 群拦截落账失败: {exc}")
    return False


def _group_proactive_issue(
    segments,
    used_lines: Optional[Sequence[str]] = None,
    used_ratio: float = 0.5,
    spoken: Optional[Sequence[str]] = None,
) -> str:
    """Reject empty output and preserve same-event duplicate checks."""
    joined = "".join(str(seg or "") for seg in segments or [])
    if not joined.strip():
        return "整条是空的"
    for old in used_lines or ():
        old_text = str(old or "").strip()
        if not old_text:
            continue
        try:
            if _same_event(joined, old_text, used_ratio):
                return f"这件事刚在这个群讲过（「{old_text[:20]}」）"
        except Exception:
            continue
    if spoken:
        issue = _check_same_event(joined, spoken)
        if issue:
            return issue
    return ""

# v2.2.2：睡着的时候，群侧原来是一条都不发（`groupflow.icebreak_due` 第一行
# 直接 return False），她睡 11 小时那一段群里就完全没声音。真人睡着也会梦话、
# 短时热聊不缩短接话等待；所有候选都服从 continue_after_minutes 配置。


# 连发补发间隔不再用插件自己的常量：拆段与间隔都跟 AstrBot 每个 Bot 的
# 「分段回复」设置走（见 social/pacing.py）。下面这两个旧常量已无引用。

# 读不到 Core 时，主人面板上必须写清楚「少了什么」，而不是只丢一句「未找到」
_DEGRADED_NOTE = (
    "\n   已停用：按她所在城市的时区计时（use_core_clock）、精力/社交能量阈值、"
    "睡意与作息硬闸、Core 给的句长约束。"
    "主动消息仍会发，只是少了这些依据。"
)

# 没拿到 Core 的时区偏移时的提示。静默降级是很坏的一类降级：所有时段判断（早安窗口、
# 安静时段、今天感觉怎么样）都跑在容器本地时区上，差几小时就是「下午收到早安、
# 清晨被叫醒收晚安」，而面板上看不出任何异常。
_NO_TZ_NOTE = (
    "\n   ⚠️ 时段判断跑在**本机时区**上（没拿到 Core 的时区偏移）："
    "所有「早安/晚安/安静时段」都会按你机器的钟点算。"
    "如果这台机器的时区和用户所在地差得多，收发时间会明显不对。"
)

# 过期用户数据清理的扫描间隔（秒）
PRUNE_INTERVAL_SECONDS = 3600


# 播种（读 AstrBot 会话库 + 应用名单）的扫描间隔（秒）
SEED_INTERVAL_SECONDS = 1800


def _gate_blocked(engine, code: str, text: str, **detail) -> Tuple[bool, str]:
    """闸门记账的模块级兜底，返回 (False, text) 与 _blocked 完全一致。

    为什么要这一层：老测试会把 SocialEngine 的某一个方法单独 MethodType 绑到假对象
    （_TriggerEngine / types.SimpleNamespace）上跑，假对象上没有 _blocked / _gate_trace。
    记账只是附加观测，不能因为它把「本来该正常拦下」变成 AttributeError，所以拿不到
    就只回原始答案——fail-open 在这里的含义是「记账失败不影响闸门结论」。
    """
    fn = getattr(engine, "_blocked", None)
    if callable(fn):
        try:
            return fn(code, text, **detail)
        except Exception as exc:  # 记账出错绝不能顶掉闸门本身
            logger.debug(f"[autonomous_social] 闸门记账失败（按原结论放行）: {exc}")
    return False, text


def _gate_note(engine, code: str, text: str, **detail) -> None:
    """只记账不改变返回值的版本（三元组路径用），同样是模块级兜底。"""
    fn = getattr(engine, "_note_blocked", None)
    if callable(fn):
        try:
            fn(code, text, **detail)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 闸门记账失败（忽略）: {exc}")

# ─── v2.1.5 发信链路三件（平台熔断 / 连发收口 / 投递预算）────
#
# 三个模块都是纯函数、可独立缺失：队友并行开发，engine 先接线后等模块。
# 这里**按名字惰性 import**，而不是文件头 try/except 一次性绑定——模块晚到
# 一秒（部署顺序、热重载）也不该让整轮心跳失效；拿不到就当该功能没装。
def _opt_module(name: str):
    """按包内名字取模块；缺失/导入出错一律返回 None（该功能不启用）。"""
    try:
        return importlib.import_module(f".{name}", __package__)
    except Exception:
        return None


# 投递账本：最近 128 条「这条消息到底送到没有」。
# 为什么要有它：平台熔断、连发收口、投递预算三件都需要同一份事实——
# 上一条是发出去了还是卡住了。以前只有 proactive_log（=发过），没有「结果」，
# 于是「连发三条对方都没收到」和「连发三条都收到了」在数据上长得一样。
DELIVERY_LEDGER_KEY = "delivery_ledger"
DELIVERY_LEDGER_MAX = 128
DELIVERY_LEDGER_WINDOW = 3600.0


# 收尾守卫的媒体判定：占位符集合与 social/closing.py 保持一致。这里只粗判「本轮有没有
# 媒体」，真正的收尾语义全在 closing 模块里——engine 不复制一份判据，免得两边漂移。
_MEDIA_HINT = re.compile(
    r"\[(?:图片|语音|音频|视频|文件|合并转发|引用消息|分享卡片)[^\]]*\]"
    r"|【(?:图片|语音|音频|视频|文件|合并转发|引用消息|分享卡片)[^】]*】"
)


def _event_has_media(event: Any, raw: str) -> bool:
    """这一轮消息里有没有图/语音/文件这类「必须看一眼」的东西。

    先看消息链：文本与表情之外的组件都算媒体（对方发来一张图，回一句才自然）；
    取不到链就退回文本里的占位符（[图片]、【语音】…）。判错的代价只是「多回一句」，
    所以拿不准时宁可判有——收尾守卫只在纯文字收尾时才允许静默。
    """
    try:
        chain = event.get_messages()
    except Exception:
        chain = None
    for comp in chain or ():
        name = type(comp).__name__.casefold()
        if "plain" in name or name in ("text", "face", "emoji"):
            continue
        return True
    return bool(_MEDIA_HINT.search(str(raw or "")))


def _closing_dialogue(conv: Any) -> Tuple[List[Dict[str, Any]], str]:
    """把 social 会话账本转成 closing 要的正序对话，并取本轮（最后一条 in）文本。

    closing 只认 dir/text/ts 三个键，账本里的其它字段原样忽略。
    """
    items: List[Dict[str, Any]] = []
    current = ""
    for entry in conv or ():
        if not isinstance(entry, dict):
            continue
        direction = str(entry.get("dir") or "")
        if direction not in ("in", "out"):
            continue
        text = str(entry.get("text") or "")
        items.append({"dir": direction, "text": text, "ts": _num(entry.get("ts", 0) or 0)})
        if direction == "in":
            current = text
    return items, current

def _guard_dialogue(conv: Any) -> List[Dict[str, Any]]:
    """把 social 账本转成 guards 认的对话行（role/ts/text）。

    为什么要转：guards 的对话行识别只认 role/sender/is_self 这类键，social 账本
    用的是 dir（in/out）；直接传过去每一行都会被判成「不知道是谁」，而 guards
    对「不知道」一律不拦——自接自那道闸会静默失效，看起来接好了其实从没命中过。

    这里必须用带 ts 的账本（_closing_dialogue 那条路），不能用生成侧的
    u_copy["conversation"]：那个为了排 prompt 顺序已经把 ts 剥掉了（_strip_ts），
    没有时间戳就算不出「上一句是不是刚说的」，闸同样失效。
    """
    rows: List[Dict[str, Any]] = []
    for item in conv or ():
        if not isinstance(item, dict):
            continue
        direction = str(item.get("dir") or "")
        if direction == "out":
            role = "assistant"
        elif direction == "in":
            role = "user"
        else:
            continue
        rows.append(
            {
                "role": role,
                "text": str(item.get("text") or ""),
                "ts": _num(item.get("ts", 0) or 0),
            }
        )
    return rows


def _gap_jitter_factor(
    cfg: Any, u: Dict[str, Any], tier: str, special_care: bool
) -> float:
    """这一轮的间隔抖动系数（v2.1.8，issue #9）。

    为什么按「轮」抽，而不是每次调用现抽：`_gap_left` 一轮里会被问候判定、
    `_min_gap_left`、面板显示、投放决策各调一次。每次现抽的话，面板上的
    「还剩多久」会来回跳；而且一轮里多次抽签等价于取最小值——实际间隔会比
    配置的区间更早、更不可控，等于把随机变成了「提前」。

    这里用 (uid, 档位, 上次发送时刻, 是否特别关心) 做稳定哈希：同一轮里所有
    调用拿到同一个系数，发完一条 `last_sent` 变了，下一轮自动换一个。重启、
    多进程看到的结果也一致。

    `gap_jitter_low`/`gap_jitter_high` 任一 <= 0、或 low >= high 时返回 1.0
    （关闭，回到确定性间隔）。
    """
    try:
        low = float(getattr(cfg, "gap_jitter_low", 0.0))
        high = float(getattr(cfg, "gap_jitter_high", 0.0))
    except (TypeError, ValueError):
        return 1.0
    if not (math.isfinite(low) and math.isfinite(high)):
        return 1.0
    if low <= 0.0 or high <= 0.0 or high <= low:
        return 1.0
    low = max(0.2, min(3.0, low))
    high = max(0.2, min(3.0, high))
    if high <= low:
        return 1.0
    try:
        last = int(_num(u.get("last_sent", 0) or 0))
    except (TypeError, ValueError):
        last = 0
    seed = "|".join(
        (
            str(u.get("__uid", "") or ""),
            str(tier or ""),
            "sc" if special_care else "t",
            str(last),
        )
    )
    digest = hashlib.blake2b(seed.encode("utf-8"), digest_size=8).digest()
    ratio = int.from_bytes(digest, "big") / float(1 << 64)
    return low + (high - low) * ratio





class SocialEngine:
    """自主社交引擎。"""

    def __init__(
        self,
        context: Any,
        config: Any,
        state_path: Optional[str] = None,
        data_dir: Optional[str] = None,
        time_source=None,
        memory_producer: Any = None,
    ):
        self.context = context
        self.cfg = SocialConfig.from_astrbot(config)
        # 引擎与状态层共用同一个时间源：判断「刚聊过」「超时没回」时两边取到不同的
        # 时钟会让结论互相矛盾
        self._time_source = time_source or time.time
        # 墙钟回拨保护：NTP 校正、容器从快照恢复、宿主改时间，都会让 now 小于已经写进
        # state 的时间戳。而 `now - last_sent < cooldown` 这类判断一旦拿到负数就会同时成立，
        # 于是所有冷却、热话窗口、被否决冷却**一起**把人永久挡住，直到墙钟追上偏差。
        # 集中在这里钳一下：回拨时时间相当于停住（所有“距今多久”都变成 0），宁可多等，
        # 也不会因为一个负数让谁永远静默。逐个改判断点容易漏，这里改一处就覆盖全部 28 处。
        self._time_high: float = 0.0
        # 每个 (bot, 用户) 一把锁。
        #
        # 为什么要：`settle_minds` 遍历所有用户、循环里有 await（读 Core 快照、算窗口），
        # 而 `observe` 可以在任意一个 await 点插进来改**同一个** user dict。不加锁的后果
        # 不是崩，是数据慢慢漂：urge 少加一点、last_seen 被覆盖、conversation 顺序错乱。
        # 锁是 per-user 而不是全局——全局锁会把 176 个用户的结算串成一条。
        #
        # 不像 Core 那样用 WeakValueDictionary：那里的锁存在服务对象上、只有调用栈
        # 持有强引用，所以必须担心回收。这里 `self._user_locks` 自己就持有强引用，
        # 锁的生命周期跟着引擎走，不存在「刚建好就被回收」那个坑。代价是长期运行会
        # 按用户数留锁，量级和 state 里的用户条目相同，可以接受。
        self._user_locks: Dict[Tuple[str, str, str], asyncio.Lock] = {}

        if state_path is None:
            state_path = os.path.abspath(
                "data/plugin_data/astrbot_plugin_autonomous_social/state.json"
            )
        self.state = SocialState(state_path, time_source=self._time)
        # v2.2.48：池子里**已经派生好**的「她今天在干什么」由头清一次。
        # 只关新派生不够——旧条目还在池子里躺着、还能被念两小时（派生类 TTL），
        # 用户看到的就是「改了怎么还在播报我干了啥」。
        # 见 `anchors.purge_self_narration_anchors`（按 kind 清、幂等、打标记）。
        _dropped_self_narration = 0
        for _bot_state in (self.state.data.get("bots") or {}).values():
            if isinstance(_bot_state, dict):
                _dropped_self_narration += purge_self_narration_anchors(_bot_state)
        if _dropped_self_narration:
            logger.info(
                f"[autonomous_social] 清掉 {_dropped_self_narration} 条"
                f"「她今天在干什么」的存量由头"
            )
        self.core = CoreBridge(self.cfg.mode, data_dir=data_dir)
        # 契约 v2 的同进程只读门面。懒解析：插件加载顺序不保证，构造时 Core 可能还没起来。
        # `None` 表示「还没查过」或「查过但没找到」，两者都由 `core_facade` 的缓存区分。
        # 不再有「只查一次」的永久闸（P2-08）：`find_core_facade` 自带 300 秒负缓存，
        # Core 后装/后启用能自己接上；这里只缓存拿到的门面对象。
        self._facade: Any = None
        # 门面存活探测（P2-09）：上次探测时刻与结果，最多每 FACADE_PROBE_SECONDS 探一次。
        self._facade_probe_at = 0.0
        self._facade_alive_cache: Optional[bool] = None
        # v4.3.9：判死时刻与连死次数——探测间隔按它指数退避，日志只在状态迁移时打。
        self._facade_dead_at = 0.0
        self._facade_dead_since = 0.0
        self._facade_dead_streak = 0
        self._facade_last_alive: Optional[bool] = None
        # 记忆桥对象缓存（P2-07）：成功 300 秒 / 失败 60 秒后重查，见 `_memory_bridge`。
        self._memory_bridge_obj: Any = None
        self._memory_bridge_at = 0.0
        self._memory_bridge_resolved = False
        # 实际注册在 AstrBot 的本插件 Star 实例；记忆写回的授权按它核验，
        # 传 None 时桥会明确拒绝（rejected/asc_producer_not_registered），不冒充成功。
        self._memory_producer = memory_producer
        # 写回给 Humanoid Core 的信号（它替她主动开过口、被谁冷落了几次）。写自己目录下的
        # 单独文件，两边不会并发写同一个文件。
        self.signals = SignalsWriter(
            os.path.join(os.path.dirname(state_path), SIGNALS_FILE_NAME), time_source=self._time
        )
        self.generator = MessageGenerator(context, self.cfg, time_source=self._time)
        # 「正在输入」：主动开口前先向 QQ 报一声（仅 NapCat 私聊，纯装饰，出错不影响发消息）
        self.input_state = InputStateNotifier(
            context, lambda: self.cfg, logger, time_source=lambda: time.monotonic()
        )
        # 把面板上配的间隔/超时真正吃到：不然永远按构造时的默认 0.5/120 跑。
        self.input_state.configure(
            self.cfg.input_state_interval_seconds, self.cfg.input_state_timeout_seconds
        )
        self._data_dir = data_dir
        self.running = False
        self._last_flush = 0.0
        self._last_prune = 0.0
        self._last_seed = 0.0
        # 发送侧熔断状态，**按 bid 分**。整份插件只有一个引擎实例，拆不开的话
        # A 的平台掉线会把 B 一起停掉；更糟的是「任何一次成功就清零」，B 每发成一条
        # 就把 A 的失败计数抹掉，A 的熔断永远攒不满阈值。
        self._send_breaker: Dict[str, Dict[str, Any]] = {}
        # 熔断只活在这个引擎实例的生命里。放模块级会让插件重载后新实例继承旧实例
        # 的熔断状态，看上去像刚启动就在停摆。
        # 每个角色最近一次 LLM 失败的样子，状态页逐角色显示
        self._last_llm_error: Dict[str, str] = {}
        # 本轮「有由头但没发」的原因计数（按分类聚合，一轮一行日志）。
        #
        # 为什么不在闸门处逐人打日志：一个 412 人的角色，每轮有一两百人因为
        # 「现在是安静时段」「她正在睡觉」被挡下，一天几十轮 —— 线上实测这两个原因
        # 一天各 5606 / 4917 行，比 LLM 那条刷得还狠。而这些行**没有一个信息量**：
        # 同一个原因在一轮里重复两百遍，结论仍然是「这轮大家都被安静时段挡了」。
        self._round_skips: Dict[str, int] = {}
        # v3.1.1：本轮定向池命中的人（uid → 念头）与没进池的原因，状态页要读。
        self._directed_round: Dict[str, List[Tuple[str, float]]] = {}
        self._directed_notes: Dict[str, List[str]] = {}
        # 归不进已知分类的拦截原因原文 → 次数。轮末只打前三条，用于定位
        # 「其它未发 N 条」到底是什么（v1.27.50：曾把闸门日志降到 debug，
        # 于是 39 条失败一条原因都没有）。
        self._round_skip_samples: Dict[str, int] = {}
        # v2.2.42：发前自评的结果（ok / rewrite / drop / fail），每轮清零并进汇总行。
        # 没有这四个数就看不出「自评到底跑了没」，断言不了就等于没接。
        self._round_review: Dict[str, int] = {}
        # ── 运行指标（只记数字与短原因，不含任何正文）────────────────────
        # 为什么要有：状态页原来只写「心跳：每 8~15 分钟一次」这种**静态说明**，
        # 于是「没触发」时根本分不清是没到时间、provider 取不到、用户被隔离、
        # 模型否决、平台失败，还是后台循环压根没跑。容器侧更没法看——插件自己的
        # debug 日志默认关着，AstrBot 的文件日志也可能没开。
        # 每角色「这一小时已经发了几个」。安全闸，防 180 人同时攒满时一次涌出。
        # 计数是滚动的一小时窗口（记时间戳列表），不是自然小时——跨零点不会归零重来。
        self._hourly: Dict[str, List[float]] = {}
        # v2.1.7：按 (角色, 人) 记的第二个窗口，只给特别关心的
        # `special_care_hourly_cap` 用。v2.1.2 把名单用户的额度直接套在角色窗口上，
        # 于是「这一小时最多找 TA 6 次」变成了「整个角色一小时只许 6 次」：角色先给
        # 别人发 7 条，名单里那位当天就再也收不到（线上 11-06 名单 11 人只有 5 人
        # 收到，Ash 只 2 条）。拆成两层后角色总闸仍是 hourly_sends_cap（防封号），
        # 名单用户另有一份自己的 6 条，互不挤占。
        self._hourly_user: Dict[Tuple[str, str], List[float]] = {}
        # 清洗前的原始模型输出原来存在这里（实例级单字段），并发发送会互相污染；
        # 现在是 `_speak_inner` 的局部变量，验收失败时记下来，下次能分辨
        # 「模型自己漏写了括号」还是「清洗/截断弄坏的」。
        self._m: Dict[str, Any] = {
            # 本次进程的启动时刻。面板上的「本次运行 X 分钟」要有参照物——否则重启后
            # 面对从 state.json 接回来的累计数字，根本分不清哪些是这一轮、哪些像上辈子。
            "boot_at": self._time(),
            "last_heartbeat": 0.0,      # 最后一次心跳进来的时刻（本次运行）
            "last_settled": 0.0,        # 最后一次真正结算了念头（本次运行）
            "last_settled_users": 0,    # 那次结算了多少个人
            "last_ready": 0,            # 多少人念头够了
            "last_candidate": 0,         # 多少个候选进了闸门
            "last_sent": 0,             # 最后一次真的发出去了（本次运行）
            "last_failed": 0.0,          # 最后一次失败
            "last_failure": "",         # 失败在哪一步（短标签）
            "rounds": 0,                # 历史累计心跳轮数（跨重启，从 _runtime 接回）
            "sent_total": 0,            # 历史累计主动消息（跨重启）
            "settle_user_errors": 0,    # 累计被跳过的坏用户数（见 settle_minds 的逐用户兜底）
            # 各闸门各拦下多少。**历史累计**：从 state.json 的 `_runtime` 接回、
            # 跨重启只增不减（`test_counters_survive_a_restart` 钉的就是这个语义）。
            # 以前注释写「近 N 轮滚动」、面板也照着累计念，于是「拦下 900 次」里
            # 有多少是今天发生的完全看不出来——这是用户说的「以前的计数不会变」。
            "blocked_reasons": {},
            # 本次运行的那份。同结构、启动清零，只回答「这台机器这次起来之后发生了什么」。
            # 两份都留：累计回答「一路下来哪道闸最常拦」，本次运行回答「现在卡在哪」。
            "blocked_reasons_run": {},
            # 本进程真的发出去几条 / 跑了几轮。`sent_total`/`rounds` 是累计，
            # 重启后它们会像「这台机器刚发了 900 条」一样骗人，必须有本次运行的对照。
            "sent_run": 0,
            "rounds_run": 0,
            "llm_circuit_scopes": [],  # v1.28.2：当前熔断中的 LLM scope（仅状态展示）
        }
        # 累计类指标从上次落盘的地方接上。`last_*` 那几个不接——它们本来就该是
        # 「最近一次」，接了会让人以为这一轮刚跑过。
        try:
            _prev = self.state.runtime_metrics()
        except Exception:
            _prev = {}
        for _key in ("rounds", "sent_total", "rejected_total", "rule_total",
                     "veto_total", "anchor_cross_user_total",
                     "settle_user_errors"):
            try:
                self._m[_key] = int(_prev.get(_key, 0) or 0)
            except (TypeError, ValueError):
                pass
        _prev_blocked = _prev.get("blocked_reasons")
        if isinstance(_prev_blocked, dict):
            self._m["blocked_reasons"] = {
                str(k): int(v or 0) for k, v in _prev_blocked.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
        # ── 闸门原因码（v2.1.3）───────────────────────────
        #
        # 以前每道闸只 return 一句中文，跑完一轮一条没发出去时，机器侧只能靠
        # `_block_category` 的子串匹配猜是哪一类——文案改一个字就掉进「其它」。
        # 这里给每道闸一个稳定码，与中文**并列**：对外返回值不变，码只进 trace/计数。
        self._gate_trace: deque = deque(maxlen=GATE_TRACE_MAX)
        # 当天各码被拦下的次数，按「自然日」重置（见 `_gate_roll_day`）。
        self._gate_counts: Dict[str, int] = {}
        self._gate_day: str = ""
        self._load_gate_state()

        # 最近一次播种/导入的结果（仅用于状态展示，不落盘）
        self._last_import_note = ""
        # bid -> 本周期实际用到的人格名（仅用于状态展示，不落盘）
        self._last_persona: Dict[str, str] = {}
        # bid -> 她所在城市相对本机的分钟偏移（从 Core 契约里拿）。没有契约时不设，
        # 时段判断退回本机时钟：宁可用错一个时钟，也不能把她的城市当成 UTC。
        self._city_offset: Dict[str, int] = {}
        # bid -> (她实际的夜起始小时, 结束小时)，来自 Core 按今天日程算出的生物钟。
        # 安静时段优先用它：夜猫子人格凌晨四点睡，用配置里写死的 23 点去判是判错的。
        self._night_windows: Dict[str, Tuple[float, float]] = {}
        self._burst_tasks: set = set()
        # 群心流接话的后台任务（观察链路不阻塞）
        self._bg_tasks: set = set()
        # 正在生成心流接话的群 (bid, gid)：一个群同一时刻只允许一条接话在途。
        # 闸门计数要等接话发出后才更新（中间隔着几秒 LLM 生成），没有这道锁时
        # 活跃群里连来几条消息会各派一个任务、全部抢在计数更新前过闸 → 同时发好
        # 几句，把 min_gap/每窗上限/每小时上限一起击穿。
        self._flow_inflight: Set[Tuple[str, str]] = set()
        # v3.1.0：等对方说完时排着的那次复查（同一群只排一个，见 _schedule_flow_recheck）。
        self._flow_recheck: Set[Tuple[str, str]] = set()
        # (bid, gid) -> 真人群消息时刻的 deque（v1.28.16）。内存态、不落盘：
        # 只用来算 `groupflow.activity_score`（群活跃度），而那个分数**只做抑制**。
        # 重启后从空开始 → 分数 0 → 心流先不接几分钟，属于安全方向的降级。
        # 上限由 `GROUP_ACTIVITY_KEEP_SECONDS` 的滑动裁剪保证，不设 maxlen：裁剪在
        # 每次 append 时做（O(新增)），30 分钟窗口里正常群再热也就几百条。
        self._group_activity_ts: Dict[Tuple[str, str], deque] = {}
        # 上一次手动触发（`/主动 触发`）的时刻；None = 本次进程还没触发过。
        # 不持久化：重启之后允许立刻再触发一次是合理的。
        self._last_trigger_at: Optional[float] = None

    # ─── 生命周期 ───────────────────────────────────────

    def _beat_signals(self) -> None:
        """刷新信号文件，并把我们**真实的保鲜期**告诉 Core。

        Core 那边的过期阈值原来是写死的 900 秒，而心跳间隔是可配的（最大 120 分钟）
        —— 只要配得比 15 分钟长，两次心跳之间整份信号就会被判过期、当成没有。
        这里声明「两个心跳间隔」，让对面按我们的节奏算（它自己会夹到上限）。
        """
        try:
            _lo, hi = self._heartbeat_range()
            self.signals.set_ttl_seconds(hi * 2.0)
        except Exception:
            pass
        self.signals.beat()

    def _open_items(self, bid: str, now: float) -> List[Dict[str, Any]]:
        """她手上**还开着**的事：对方提了没下文的（loop）+ 她自己许下还没兑现的（promise）。

        这是发给 Core 的那份「她此刻在惦记什么」。Core 把它渲染进 system_prompt 的稳定段，
        所以两点必须守住：
        1. `at` 取这件事**被记下的那一刻**（条目自己的 `at`），不是 now。每轮重盖成 now 会让
           「三天前答应的事」被说成「刚答应的」，而且那段文本每轮都变，把整段前缀缓存打掉。
        2. 整体重算、整体覆盖（见 `SignalsWriter.note_open_items`）。只增不减的话，对方早就
           给出结果的事会永远挂在她的提示词里。

        与 `live_loops` / `live_promises` 的区别：那两个回答的是「**现在该问 / 该兑现**了吗」，
        这里回答的是「**还开着**吗」。一件三小时后才到点回访的事现在照样是开着的——而对话
        历史一旦被压缩，它就只剩这条通道能留下。
        """
        out: List[Dict[str, Any]] = []
        for uid, u in (self.state.bot(bid).get("users") or {}).items():
            try:
                for item in loop_entries(u):
                    about = str(item.get("about", "") or "").strip()
                    due = _num(item.get("due"))
                    # due<=0 的条目永远不会被回访（live_loops 也跳过它），不该挂在她手上
                    if not about or due <= 0:
                        continue
                    expire_at = _num(item.get("expire_at"))
                    # 老数据没有 expire_at：与 live_loops 用同一个兜底口径，否则同一件事
                    # 会一边被当成「凉过头了」、一边还挂在提示词里
                    if now > (expire_at if expire_at > 0
                              else due + LOOP_LATE_HOURS * 3600.0):
                        continue
                    at = _num(item.get("at"))
                    if at <= 0:
                        # 不知道什么时候记下的：宁可不发，也不能编一个时间戳——Core 把它
                        # 渲染成「三天前」这种相对时间，编出来的比没有更糟
                        continue
                    out.append({"text": about, "uid": str(uid),
                                "at": at, "kind": "loop"})
                for item in promise_entries(u):
                    about = str(item.get("about", "") or "").strip()
                    if not about:
                        continue
                    at = _num(item.get("at"))
                    if at <= 0:
                        # 老数据只有 due：按写侧的公式反推许下的时刻
                        # （due = at + PROMISE_WAIT_SECONDS），而不是拿 0 当 1970 年发过去。
                        # v2.1.6：带时间意图的承诺（due_at）里 due 不再等于 at + 等待时长，
                        # 按旧公式反推会算出错误时刻；有 due_at 就以它为准，没有才回落。
                        due_at = _num(item.get("due_at"))
                        at = due_at if due_at > 0 else (
                            _num(item.get("due")) - PROMISE_WAIT_SECONDS
                        )
                    if at <= 0:
                        continue
                    out.append({"text": about, "uid": str(uid),
                                "at": at, "kind": "promise"})
            except Exception as e:
                # 一条脏记录只该让这个用户这轮不上报，不该连累整轮心跳的信号写回
                self.log(f"整理 {bid}/{uid} 的未完事项失败: {e}")
        return out

    def start(self) -> None:
        """启动引擎。"""
        # 幂等：插件 reload 或重复调用 start() 时不能再起第二套心跳循环，
        # 否则同一个角色会被两轮循环各发一遍——用户看到重复消息，额度也算两遍。
        # 原来没有这道守卫，reload 一次就多一套循环，且旧的永远不会自己退。
        if self.running:
            return
        self.running = True
        # 先把信号文件放下去：Core 那边靠它判断「社交层活着」，不能等到第一次真的发消息才写。
        if self.cfg.mode != "standalone":
            try:
                self._beat_signals()
            except Exception as exc:  # 写不进去不影响启动
                logger.warning(f"[autonomous_social] 信号文件初始化失败: {exc}")
        logger.info(f"[autonomous_social] 引擎启动，模式: {self.cfg.mode}")
        # 启动即播种：读回会话库里的历史私聊对象 + 应用播种名单。放后台任务里跑，
        # 不阻塞插件加载（这段要扫 sqlite 全表）
        task = asyncio.create_task(self._seed_tick(force=True), name="social-seed")
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        # 启动后立刻空跑一轮：只结算不发送不调模型，几十毫秒就出结果。
        # 不做这个的话，部署后要先干等 8~15 分钟才知道链路通不通，而那期间
        # 「零发送」和「插件坏了」在状态页上长得一模一样。
        _dry = asyncio.create_task(self._startup_dry_run(), name="social-dry-run")
        self._bg_tasks.add(_dry)
        # 与上面的 seed 任务一致：跑完从集合里摘掉。原来只有 seed 摘，dry-run 的
        # Task 会一直挂在 _bg_tasks 里，stop() 时被当成「还在跑」，而且集合只增不减。
        _dry.add_done_callback(self._bg_tasks.discard)

    async def _startup_dry_run(self) -> None:
        """等播种跑完再空跑：刚启动时 users 还是空的，跑早了只会得到「0 人」。"""
        try:
            await asyncio.sleep(3.0)
            await self.dry_run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[autonomous_social] 启动 dry-run 失败: {exc}")

    async def stop(self) -> None:
        """停止引擎：等后台任务真正结束后再落盘。

        原来这里是同步的：cancel 完任务就立刻 save。若某个连发任务正好卡在
        「消息已发出、record_outgoing 还没跑」的窗口里被 cancel，这次发送在状态里
        就完全没有记录——下一轮可能重复发，回复率统计也失真。取消后必须等它退出。
        """
        self.running = False
        pending = [t for t in (list(self._burst_tasks) + list(self._bg_tasks)) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._burst_tasks.clear()
        self._bg_tasks.clear()
        self._flow_inflight.clear()
        self._flow_recheck.clear()
        try:
            await self.input_state.stop_all()
        except Exception as exc:  # pragma: no cover - 纯装饰
            logger.debug(f"[autonomous_social] 停输入状态失败: {exc}")
        try:
            await self._persist_state()
            logger.info("[autonomous_social] 引擎已停止，状态已保存")
        except Exception as e:
            logger.error(f"[autonomous_social] 停止时保存状态失败: {e}")

    def _time(self) -> float:
        """当前时间（墙钟），带回拨钳制 + 大回拨重置。全引擎只认这一个时间源。

        小回拨（<= TIME_ROLLBACK_RESET_SECONDS）只升不降，避免「时间倒退 → 负数
        冷却 → 永久静默」；超过阈值则是墙钟被改（NTP 大校正 / 快照恢复 / 手动改
        时间），继续冻结只会让冷却与安静时段停在错误的时间轴上——这时重置高水位
        并告警一次，让「现在」重新跟着真实墙钟走（P3-09）。
        """
        t = self._time_source()
        if t < self._time_high:
            back = self._time_high - t
            if back > TIME_ROLLBACK_RESET_SECONDS:
                if throttle.allow("clock.rollback", window=3600.0):
                    logger.warning(
                        f"[autonomous_social] 检测到墙钟回拨 {int(back)} 秒"
                        f"（阈值 {int(TIME_ROLLBACK_RESET_SECONDS)} 秒），重置时间高水位，"
                        "冷却/安静时段改按新的墙钟重新计算"
                        + throttle.summary("clock.rollback")
                    )
                self._time_high = t
                return t
            return self._time_high
        self._time_high = t
        return t

    def log(self, message: str) -> None:
        """调试日志输出。"""
        if self.cfg.debug:
            logger.info(f"[autonomous_social] {message}")

    @staticmethod
    def _is_infra_note(result: str) -> bool:
        """这条「没发出去」是不是因为 LLM 基础设施坏了（而不是模型说不想说）。

        `_speak_inner` 在 provider 取不到 / 调用失败 / 生成结果为空时返回的说明只有
        `_INFRA_NOTES` 里那两种开头；模型否决与验收拦截的文案不在这里面。
        分辨它只为一件事：基础设施坏掉时，**同一轮剩下的候选不用再试**——同一个
        provider，下一个请求只会得到同样的结果。
        """
        text = str(result or "")
        return any(text.startswith(marker) or marker in text for marker in _INFRA_NOTES)

    def _llm_unavailable_note(self, bid: str) -> str:
        """「LLM 不可用」到底是哪一种，直接写在文案里。

        v2.2.33：以前三种情况共用一句「provider 取不到」。线上 13:00 那一轮我照
        着这行日志先去查了三遍 provider 配置，实际是三条专供 provider 都在 90 秒
        超时之后进了退避。文案说错原因，比没有原因更费时间。

        - 真的没配 provider → 「没配 provider」
        - 正在退避 → 「调不通，退避中（还剩 N 秒）」
        - 其它 → 按台账逐个点名：「deepseek 上游内容安全过滤拒绝 ×3；gemini 超时」
        - 拿不到台账 → 回退旧句「超时/连接/5xx 这类瞬时故障」（老状态/生成器未就绪）
        （v3.0.7：旧文案把所有失败都写成超时/连接/5xx，而线上真实原因是上游内容
        安全过滤拒绝；用户照着那句话去查网络，方向从一开始就错了。）

        前缀固定是「LLM 不可用」：`_INFRA_NOTES` 靠它分类，改了「一轮里剩下的候选
        不必再试」这套判断就失效。
        """
        try:
            ids = [str(x) for x in (getattr(self.cfg, "proactive_provider_ids", None) or []) if str(x).strip()]
        except Exception:
            ids = []
        if not ids:
            return "LLM 不可用（没配 provider），本轮未发送"
        # v3.0.7：原因来自失败台账（只读，不发请求）。拿不到就回退旧句，
        # 老状态/生成器未就绪时文案不变，免得测试与用户脚本一起炸。
        summary = ""
        try:
            summary_fn = getattr(self.generator, "proactive_failure_summary", None)
            if callable(summary_fn):
                summary = str(summary_fn() or "").strip()
        except Exception as exc:
            logger.debug(f"[autonomous_social] 读 provider 失败台账失败: {exc}")
            summary = ""
        left = 0.0
        try:
            left = float(self.generator.llm_backoff_remaining() or 0.0)
        except Exception:
            left = 0.0
        tail = f"；最近失败：{summary}" if summary else ""
        if left > 0.5:
            return (
                f"LLM 不可用（{len(ids)} 条 provider 都调不通，退避中，"
                f"还剩 {int(left + 0.999)} 秒{tail}），本轮未发送"
            )
        if summary:
            return f"LLM 不可用（{len(ids)} 条 provider 调用失败：{summary}），本轮未发送"
        return (
            f"LLM 不可用（{len(ids)} 条 provider 调用失败：超时/连接/5xx 这类瞬时故障），本轮未发送"
        )

    # ─── 记忆联动（astrbot_plugin_memory_companion） ───────

    def _memory_bridge(self):
        """拿 memory_companion 的桥接对象；开关关掉 / 没装都返回 None。

        懒解析 + **TTL 重试**（P2-07）：成功缓存 `MEMORY_BRIDGE_OK_TTL`（300 秒）、
        失败只等 `MEMORY_BRIDGE_FAIL_TTL`（60 秒）。原来一次性解析后永久缓存（失败也
        缓存），于是「social 先启动 / 对面后装 / 面板后开 / 对面重载」整个进程生命周期
        都拿不到桥，只能重载本插件。现在到点先用 `bridge_alive()` 验活，死了就 reset +
        重查；并且**只有解析成功才置 `_memory_bridge_resolved`**（失败不算 resolved）。
        """
        if not getattr(self.cfg, "memory_bridge_enabled", True):
            return None
        now_fn = getattr(self, "_time", None)
        try:
            now = float(now_fn()) if callable(now_fn) else 0.0
        except Exception:
            now = 0.0
        obj = getattr(self, "_memory_bridge_obj", None)
        at = float(getattr(self, "_memory_bridge_at", 0.0) or 0.0)
        if obj is not None:
            if now > 0 and at > 0 and now - at < MEMORY_BRIDGE_OK_TTL:
                return obj
            alive_fn = getattr(memory_bridge, "bridge_alive", None)
            alive = True
            if callable(alive_fn):
                try:
                    alive = bool(alive_fn(obj))
                except Exception as exc:
                    logger.debug(f"[autonomous_social] 记忆桥验活失败（按可用处理）: {exc}")
                    alive = True
            if alive:
                self._memory_bridge_at = now
                return obj
            # 对面重载 / 关了桥接：旧对象不会再活，清缓存重查一次。
            try:
                memory_bridge.reset()
            except Exception as exc:
                logger.debug(f"[autonomous_social] 重置记忆桥缓存失败: {exc}")
            self._memory_bridge_obj = None
            self._memory_bridge_resolved = False
        elif now > 0 and at > 0 and now - at < MEMORY_BRIDGE_FAIL_TTL:
            # 刚查过且失败：一分钟内别反复查注册表（首次失败会打一条 info，见下）。
            return None
        try:
            found = memory_bridge.find_memory_bridge(getattr(self, "context", None))
        except Exception as exc:
            logger.debug(f"[autonomous_social] 解析记忆桥失败: {exc}")
            found = None
        self._memory_bridge_at = now
        self._memory_bridge_obj = found
        if found is not None:
            self._memory_bridge_resolved = True
            try:
                if throttle.allow("memory.bridge.connected", window=600.0):
                    logger.info("[autonomous_social] 记忆桥已连接（memory_companion）")
            except Exception:
                pass
        return found

    def _memory_scope(self, bid: str, umo: str, uid: str):
        """这次私聊的精确记忆作用域；群会话、坏 UMO、占位账号一律不给。"""
        if not identity.usable_account(bid):
            return None
        instance = identity.session_instance(umo)
        if not instance:
            return None
        try:
            return memory_bridge.MemoryScope(
                bot_id=str(bid),
                platform=instance,
                session_id=str(umo),
                user_id=str(uid),
                scope="private",
            )
        except Exception:
            return None

    async def _fetch_memory_note(
        self, bid: str, umo: str, uid: str, query: str = ""
    ) -> str:
        """生成前读这个人的长期记忆（只读当前私聊作用域，拿不到返回空串）。

        query 给的是这次开口的由头：空串等于把记忆按时间倒出来，
        而由头才是这次真正要谈的事。

        读失败、空结果、桥没开都返回空串——但只有 state == "ok" 且正文非空
        才算「真的有记忆」。其它状态既不注入，也不在面板上冒充已连接。
        """
        bridge = self._memory_bridge()
        scope = SocialEngine._memory_scope(self, bid, umo, uid) if bridge is not None else None
        if bridge is None or scope is None:
            return ""
        try:
            result = await memory_bridge.read_memory(
                self.context, scope, enabled=True, query=query
            )
        except Exception as exc:
            if throttle.allow("memory.read", window=600.0):
                logger.debug(
                    f"[autonomous_social] 拉取长期记忆失败（本轮无记忆）: {exc}"
                    + throttle.summary("memory.read")
                )
            return ""
        state = str(getattr(result, "state", "") or "")
        text = str(getattr(result, "text", "") or "").strip()
        if state == "ok" and text:
            return text
        if state not in ("ok", "empty") and throttle.allow("memory.read.state", window=600.0):
            logger.debug(
                f"[autonomous_social] 长期记忆未注入（{state}："
                f"{getattr(result, 'detail', '') or '无详情'}）"
                + throttle.summary("memory.read.state")
            )
        return ""
    def _remember_proactive(
        self, umo: str, uid: str, text: str, ts: float, about: str = "", *, bid: str = ""
    ) -> None:
        """发出后把这条主动消息写回记忆库（后台任务，失败不影响主链路）。

        写回必须带这次私聊的精确作用域与真实生产的 Star 实例；桥只认
        state == "accepted"，拒绝/超时/能力不兼容都算没写成，绝不静默当成功。
        """
        bridge = self._memory_bridge()
        scope = SocialEngine._memory_scope(self, bid, umo, uid) if bridge is not None else None
        if scope is None:
            return
        try:
            task = asyncio.create_task(
                SocialEngine._write_proactive_scoped(self, scope, text, ts, about=about)
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception as exc:
            if throttle.allow("memory.write.proactive", window=600.0):
                logger.debug(
                    f"[autonomous_social] 排记忆写回任务失败: {exc}"
                    + throttle.summary("memory.write.proactive")
                )

    async def _write_proactive_scoped(
        self, scope: Any, text: str, ts: float, *, about: str = ""
    ) -> None:
        body = str(text or "").strip()
        if not body:
            return
        key = hashlib.blake2b(
            f"{scope.session_id}|{scope.user_id}|{int(ts)}|{body[:200]}".encode("utf-8"),
            digest_size=8,
        ).hexdigest()
        try:
            result = await memory_bridge.write_memory(
                self.context,
                scope,
                enabled=True,
                content=body,
                producer=getattr(self, "_memory_producer", None),
                memory_type="proactive_message",
                idempotency_key=f"asc-proactive-{key}",
                metadata={"about": about[:160]} if about else None,
            )
        except Exception as exc:
            if throttle.allow("memory.write.proactive", window=600.0):
                logger.debug(
                    f"[autonomous_social] 写回主动消息异常（未确认）: {exc}"
                    + throttle.summary("memory.write.proactive")
                )
            return
        if str(getattr(result, "state", "") or "") == "accepted":
            try:
                self._m["memory_write_accepted"] = int(self._m.get("memory_write_accepted", 0)) + 1
            except Exception:
                pass
            return
        if throttle.allow("memory.write.proactive", window=600.0):
            logger.debug(
                f"[autonomous_social] 主动消息未写回记忆（{getattr(result, 'state', '')}："
                f"{getattr(result, 'error_code', '') or '无回执'}）"
                + throttle.summary("memory.write.proactive")
            )
    def _persist_proactive_to_history(
        self, bid: str, uid: str, umo: str, text: str
    ) -> None:
        """把已发送的主动消息写入 AstrBot 会话历史，不参与普通回复处理。

        主动消息通过 context.send_message 发送，AstrBot 不会自动追加到会话库。
        这里补一条 assistant 记录，供 WebUI 与会话记忆读取；写回失败只记日志，
        不会注入或改写后续普通回复。

        默认开启，可用 persist_proactive_history 关闭。
        """
        if not getattr(self.cfg, "persist_proactive_history", True):
            return
        if not umo or not str(text or "").strip():
            return
        try:
            task = asyncio.create_task(
                self._persist_proactive_to_history_inner(bid, uid, umo, text)
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception as exc:
            if throttle.allow("history.persist.proactive", window=600.0):
                logger.debug(
                    f"[autonomous_social] 排会话历史写回任务失败: {exc}"
                    + throttle.summary("history.persist.proactive")
                )

    async def _persist_proactive_to_history_inner(
        self, bid: str, uid: str, umo: str, text: str
    ) -> bool:
        """真正读-改-写会话历史；任何异常都吞掉，绝不外抛。"""
        body = str(text or "").strip()
        if not body:
            return False
        cm = getattr(self.context, "conversation_manager", None)
        if cm is None:
            return False
        # 读与写之间只隔一次 await（get_conversation 算读、update_conversation 算写）
        # 仍有并发丢失窗口：主链路同一时刻回消息会整段重写 history。失败重试一次；
        # 重试前重新读，且按「末条同文」去重，写成功但报错时也不会重复追加。
        for attempt in (0, 1):
            try:
                cid = await cm.get_curr_conversation_id(umo)
                if not cid:
                    return False
                conv = await cm.get_conversation(umo, cid)
                history: List[Dict[str, Any]] = []
                raw_history = getattr(conv, "history", "") if conv is not None else ""
                if raw_history:
                    try:
                        loaded = json.loads(raw_history)
                    except (TypeError, ValueError):
                        loaded = []
                    if isinstance(loaded, list):
                        history = [m for m in loaded if isinstance(m, dict)]
                last = history[-1] if history else {}
                # P3-07：会话库里的 content 不一定是 str——AstrBot 新版会把一条
                # 消息存成分段列表（[{"type": "text", "text": ...}, ...]）。旧代码
                # str(content).strip() 对分段内容永远不等于正文，于是「写成功但
                # 报错」重试时会再追加一条，用户看到同一句话出现两遍。
                _last_content = last.get("content")
                if isinstance(_last_content, str):
                    _last_text = _last_content.strip()
                elif isinstance(_last_content, (list, tuple)):
                    _last_text = "".join(
                        str(part.get("text") or "") if isinstance(part, dict)
                        else str(part or "")
                        for part in _last_content
                    ).strip()
                elif isinstance(_last_content, dict):
                    _last_text = str(_last_content.get("text") or "").strip()
                else:
                    _last_text = str(_last_content or "").strip()
                already = (
                    str(last.get("role") or "") == "assistant"
                    and _last_text == body
                )
                if not already:
                    history.append({"role": "assistant", "content": body})
                    await cm.update_conversation(umo, cid, history=history)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt == 0:
                    continue
                if throttle.allow("history.persist.proactive", window=600.0):
                    logger.debug(
                        f"[autonomous_social] 主动消息写会话历史失败: {exc}"
                        + throttle.summary("history.persist.proactive")
                    )
                return False
        return False

    def _remember_open_closed(
        self, umo: str, uid: str, about: str, result: str = "", kind: str = "loop", *, bid: str = ""
    ) -> None:
        """一件还开着的事有了结果 → 落一条长期记忆（后台任务，失败不影响主链路）。

        中间层到此就不再管它；长期层只接受带精确私聊作用域、由本插件 Star 实例
        发起、且回执明确 accepted 的写入。
        """
        bridge = self._memory_bridge()
        scope = SocialEngine._memory_scope(self, bid, umo, uid) if bridge is not None else None
        if scope is None:
            return
        try:
            task = asyncio.create_task(
                SocialEngine._write_open_closed_scoped(self, scope, about, result, kind)
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except Exception as exc:
            if throttle.allow("memory.write.closed", window=600.0):
                logger.debug(
                    f"[autonomous_social] 排记忆写回任务失败: {exc}"
                    + throttle.summary("memory.write.closed")
                )

    async def _write_open_closed_scoped(
        self, scope: Any, about: str, result: str, kind: str
    ) -> None:
        topic = str(about or "").strip()
        outcome = str(result or "").strip()
        if not topic and not outcome:
            return
        body = f"「{topic[:80]}」有了结果：{outcome[:200]}" if topic else f"这件事有了结果：{outcome[:200]}"
        key = hashlib.blake2b(
            f"{scope.session_id}|{scope.user_id}|{topic}|{outcome[:120]}|{kind}".encode("utf-8"),
            digest_size=8,
        ).hexdigest()
        try:
            result_obj = await memory_bridge.write_memory(
                self.context,
                scope,
                enabled=True,
                content=body,
                producer=getattr(self, "_memory_producer", None),
                memory_type="open_closed",
                idempotency_key=f"asc-closed-{key}",
                metadata={"about": topic[:160]} if topic else None,
            )
        except Exception as exc:
            if throttle.allow("memory.write.closed", window=600.0):
                logger.debug(
                    f"[autonomous_social] 写回已了结事项异常（未确认）: {exc}"
                    + throttle.summary("memory.write.closed")
                )
            return
        if str(getattr(result_obj, "state", "") or "") == "accepted":
            return
        if throttle.allow("memory.write.closed", window=600.0):
            logger.debug(
                f"[autonomous_social] 已了结事项未写回记忆（{getattr(result_obj, 'state', '')}："
                f"{getattr(result_obj, 'error_code', '') or '无回执'}）"
                + throttle.summary("memory.write.closed")
            )
    # ─── 消息观察 ───────────────────────────────────────

    async def observe(self, event: Any) -> None:
        """记录用户消息。只标记脏，不立即刷盘。

        Args:
            event: AstrBot 消息事件对象
        """
        if not self.cfg.enabled:
            return

        # 入群/退群这类 notice 不是聊天消息，不进观察账本。
        raw_obj = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw_obj, dict) and str(raw_obj.get("notice_type") or ""):
            return

        # 获取消息文本。**必须先清洗**：`message_str` 里可能夹着框架注入的内容
        # （Core 的「〔她的身体与生活 v10〕」事实块、<system_reminder>），
        # 原样存进 state 会被当成「对方说的话」喂回给模型，还会污染话题与时间锚点提取。
        raw = ""
        try:
            raw = str(getattr(event, "message_str", "") or "")
        except Exception:
            raw = ""
        msg = ""
        try:
            msg = sanitize_incoming(raw)
        except Exception:
            pass

        if not msg:
            return
        # F1/F2：指令（含被剪掉 `/` 的）与非聊天消息不入观察账本。
        if _looks_like_command(event, raw, msg):
            return
        # v2.2.4：WebChat 不进账本——面板里的调试会话不该被主动找，
        # 而且它的 umo 每开一个新会话就换一个 UUID，会被当成一堆新用户。
        if _platform_skipped(_event_umo(event)):
            return

        # 群消息走群聊心流那条路（与私聊主动各自独立开关），不进 per-user 记录。
        # 注意：private_only 只管私聊侧；群聊侧由 group_* 开关控制。
        if self._detect_is_group(event):
            await self._observe_group(event, msg)
            return

        # 只观察可确认的真实账号，旧占位桶不再转移或参与主动触达。
        bid = self._get_bot_id(event)
        if not identity.usable_account(bid):
            return
        # 本账号真实处理到了一条消息 → 它是个真实 bot（不只是 default 占位）。
        # 记下来：多 bot 同进程时，只混群的兄弟也能被 _sibling_bots 认出来。
        try:
            self.state.note_bot_id(bid)
        except Exception:
            pass

        # 获取用户 ID
        uid = self._get_sender_id(event)
        if not uid:
            return
        # 挡掉 bot 自己的消息。note_spoken 与群聊的 is_bot 都做了这个判断，只有私聊这条
        # 路漏了：适配器把自消息回灌进 EventMessageType.ALL 时（自消息回环、多端同步），
        # bot 会被建成一个「用户」，记下指向自己会话的 umo、攒念头、给自己私聊发「我好想你」
        if uid == bid:
            return
        # 兄弟 bot（同一进程里的另一台 bot）现在也是「能聊的人」（v1.28.16）。
        #
        # 以前这里直接 return：多 bot 同机时它们永远进不了用户账本，于是既不会被
        # 回、也永远不会被主动找。现在照常 `record_incoming`（它是个会回话的对象，
        # 该记的 last_seen / conversation / umo 都记），但**不提取 cue/loop**——
        # 给一台 bot 排「明天问它面试结果」没有意义，只会让两台互相追问。
        # 真正的防刷屏闸在 `_speak_inner` 早段（`bot_peer_block_reason`：6 小时 +
        # 每天 1 条）；群聊侧不变，兄弟 bot 在群里仍然不触发心流。
        is_bot_peer = False
        try:
            is_bot_peer = uid in self.state.known_bot_ids()
        except Exception:
            is_bot_peer = False

        # 获取统一消息来源（用于发送）
        umo = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            pass

        try:
            persona_id = await resolve_persona_id(self.context, umo, self.cfg)
        except Exception:
            persona_id = ""

        with SocialEngine._account_scope(self, bid, identity.session_instance(umo), uid=uid,
                                         persona_id=persona_id):
            await SocialEngine._observe_private(self, event, msg, bid, uid, umo, is_bot_peer)

    async def _observe_private(
        self, event: Any, msg: str, bid: str, uid: str, umo: str, is_bot_peer: bool,
    ) -> None:
        # 获取发送者名称
        sender_name = uid
        try:
            name = event.get_sender_name()
            if name:
                sender_name = str(name)
        except Exception:
            pass

        # 记录消息；顺带从话里找可跟进的时间锚点（「明天面试」）
        # 兄弟 bot 不排追问（见上面 is_bot_peer 的说明）：它回话本身已经记进账本了。
        cue_text: Optional[str] = None
        cue_due = 0.0
        if not is_bot_peer and self.cfg.cue_followup and self.cfg.store_message_text:
            try:
                cue_text, cue_due = extract_cue(
                    msg, self._time(), self._clock_offset_for(bid)
                )
            except Exception as e:
                self.log(f"提取时间锚点失败: {e}")
                cue_text = None
        # 没有锚点但没说完结果的事（「今天面试了」）走另一条路：过几小时回访
        loop_text: Optional[str] = None
        loop_due = 0.0
        if (
            not is_bot_peer
            and self.cfg.loop_enabled
            and self.cfg.store_message_text
            and not cue_text
        ):
            try:
                loop_text, loop_due = extract_open_loop(
                    msg,
                    self._time(),
                    self._clock_offset_for(bid),
                    min_hours=self.cfg.loop_min_hours,
                    max_hours=self.cfg.loop_max_hours,
                )
            except Exception as e:
                self.log(f"提取未完话题失败: {e}")
                loop_text = None

        # 本轮有没有图/语音/文件：收尾守卫要用（有媒体就一定得回）。群消息在
        # 更上面已经分流走了，这里只会是私聊。
        _has_media = _event_has_media(event, msg)
        # 「话没说完」信号：unfinished 才产生等待码，complete/uncertain 一律空串
        # （uncertain 照常回）。它**不新增阻塞**——只是把码挂到 u 上，由主动消息
        # 那边读一次，见 _speak_inner 的 await_unfinished 闸门。
        _wait_code = ""
        try:
            _wait_code = input_wait_reason(unfinished_signal(msg))
        except Exception as e:
            self.log(f"判断半截话失败（照常回）: {e}")
            _wait_code = ""

        # 这一段全是「读改写同一个 user dict」，**必须在 per-(bot,uid) 锁里**。
        #
        # `_speak` 里有 LLM 调用（秒级），发送分支正是靠这把锁保证「observe 不会插进
        # 同一个 user dict」—— 但原来 `observe` **根本没取这把锁**：注释里承诺的保护
        # 是单向的（发送方之间互斥，observe 随时可以插进去）。不锁的后果不是崩，是
        # 数据慢慢漂：urge 少加一点、last_seen 被覆盖、conversation 顺序错乱。
        async with self._user_lock(bid, uid):
            # P2-21：state 里只要有一个字段类型坏了（旧版本写进去的、手改过 state.json、
            # 别的插件写串了类型），record_incoming 在这个人身上就会**每条消息都抛**，
            # 而且它自己不会修——插件从此对这个人彻底失联，日志里只有一串同样的异常。
            # 这里把参数先收成 dict：失败时先就地修一遍这个 user 记录，再试一次；
            # 还不行就限流告警、继续往下走（不因为记账坏了就不回话）。
            _rec_kwargs = dict(
                name=sender_name,
                reply_window_seconds=self.cfg.reply_window_hours * 3600,
                max_topics=max(3, self.cfg.topic_memory_count + 3),
                store_text=self.cfg.store_message_text,
                cue=cue_text,
                cue_due=cue_due,
                loop=loop_text,
                loop_due=loop_due,
                pending_window_seconds=self._pending_window(),
                hour_override=self._moment_of(bid, self._time()).hour,
            )
            try:
                self.state.record_incoming(bid, uid, msg, **_rec_kwargs)
            except Exception as rec_exc:
                repaired = self._repair_user_record(bid, uid)
                if repaired:
                    try:
                        self.state.record_incoming(bid, uid, msg, **_rec_kwargs)
                    except Exception as rec_exc2:
                        if throttle.allow(f"observe.record.{bid}", window=600.0):
                            logger.warning(
                                f"[autonomous_social][{bid}] 修复后仍无法记录 {uid} 的入站消息"
                                f"（本轮继续回话）: {rec_exc2}"
                                + throttle.summary(f"observe.record.{bid}")
                            )
                else:
                    if throttle.allow(f"observe.record.{bid}", window=600.0):
                        logger.warning(
                            f"[autonomous_social][{bid}] 无法记录 {uid} 的入站消息，"
                            f"且该用户记录修不动（本轮继续回话）: {rec_exc}"
                            + throttle.summary(f"observe.record.{bid}")
                        )

            # 记录/更新 umo（主动发送目标，始终跟随最近一次会话来源）
            u = self.state.user(bid, uid)
            # 收尾守卫要的「本轮含媒体」标记：跟着最近一条入站消息走，对方下一条
            # 是纯文字时它自然被覆盖成 False。
            if bool(u.get("last_in_media")) != _has_media:
                u["last_in_media"] = _has_media
                self.state.mark_dirty()
            # 半截话等待码：unfinished 才写，complete/uncertain 一律清空。带时间戳
            # 是为了只在一小段时间内有效——对方半小时后又发「算了没事」，上一句的
            # 「没说完」就不该继续拦着。
            if _wait_code:
                if u.get("await_unfinished") != _wait_code:
                    u["await_unfinished"] = _wait_code
                    u["await_unfinished_at"] = self._time()
                    self.state.mark_dirty()
            elif u.get("await_unfinished"):
                u["await_unfinished"] = ""
                u["await_unfinished_at"] = 0.0
                self.state.mark_dirty()
            # 时间锚点同时挂成一条由头：由头池负责挑选/消费/重试/过期，u["cue"] 只留作
            # 提示词里的「你们说好的」。少了这一步，cue 永远不会被消费——消费分支要求
            # category=="cue"，而自动心跳里的 category 永远是 "anchor"/"greet"/…，
            # 于是它会在每条主动消息的提示词里挂满 36 小时。
            if cue_text and cue_due:
                try:
                    item = anchors.add_anchor(
                        u, anchors.KIND_CUE, cue_text, due=cue_due, now=self._time()
                    )
                    # 由头池的 schema 是「每条都带 tries」：live_anchors / mark_failed
                    # 都读它。add_anchor 自己不写，别处都是在调用点补（prepare_round_anchors、
                    # derive_nag 都补了），只有这一条以前漏了——读侧虽然容错不崩，
                    # 但这条由头的重试计数与 ANCHOR_MAX_TRIES 淘汰判断就失去了意义。
                    # 这里拿到的是**已经存进 u["anchors"] 的那个 dict**，setdefault 即生效。
                    if isinstance(item, dict):
                        item.setdefault("tries", 0)
                except Exception as e:
                    self.log(f"挂时间锚点由头失败: {e}")
            # T2：对方这条里带了某件未完事的**结果** → 这件不必再回访了。
            # 中间层到此为止（不再回访、也不再进注入），但**棒子交给长期层**：
            # 「对方终于答了」是这段关系里真实发生过的事，不该随账本一起消失。
            try:
                # 用「复核版」收口：它比 loops_resolved_by 更保守——除了要能判出
                # 「这句在收尾」，还要求这句里有明确的结果词（过了/搞定/黄了…）。
                # 不给 confident=True：engine 这边没有强证据，宁可多留一条线索，
                # 也不要因为对方随口一句「嗯」就把没办完的事划掉。
                for about in loops_resolved_by_review(u, msg):
                    self._drop_loop(u, about)
                    self.state.mark_dirty()
                    self._remember_open_closed(umo, uid, about, msg, bid=bid)
                    self.log(f"未完话题「{about[:20]}」对方已给出结果，不再回访")
            except Exception as e:
                self.log(f"关闭已了结的未完话题失败: {e}")
            # v2.1.2：不拿一条明显写坏的 umo 覆盖原来能用的那条。线上有过
            # `default:aiocqhttp:private` 这种，覆盖之后这个人就再也发不出去了。
            if umo and not _bad_umo(umo) and u.get("umo") != umo:
                u["umo"] = umo
                self.state.mark_dirty()
            # 对方又发消息了：说明这个会话现在能通，清掉之前的发送隔离
            if _num(u.get("send_blocked_until", 0)) > 0:
                u["send_blocked_until"] = 0.0
                u["send_blocked_reason"] = ""
                self.state.mark_dirty()
            # P2-03：对方能发进来 = 这条 umo 至少收得到消息。发送失败的长冷却
            # （含「未找到匹配的会话平台」升到 12 小时那一档）在这里解除，
            # 而不是非得等它自己到期——这是「用户重新发消息解除」的落点。
            if _num(u.get("send_fail_until", 0)) > 0 or u.get("platform_fail_count"):
                SocialEngine._clear_send_failure(u)
                self.state.mark_dirty()
        # 注意：这里不调用 save()，靠周期性 flush 落盘

    async def note_spoken(self, event: Any) -> None:
        """记下 bot 在主链路里自己说出去的那句话。

        插件原本只看得见对方说的话：「最后一句是谁说的」永远是对方的，她也永远不知道
        自己上一句问了什么——那正好是把未完话题接下去所需的全部信息。主动发出去的那句
        走 record_outgoing 记账，不经过这里（context.send_message 不进 respond 阶段）。
        """
        if not self.cfg.enabled or not self.cfg.track_own_replies:
            return
        if _platform_skipped(_event_umo(event)):
            return
        text = self._spoken_text(event)
        if not text:
            return
        bid = self._get_bot_id(event)
        uid = self._get_sender_id(event)
        if not identity.usable_account(bid) or not uid or uid == bid:
            return
        if self._detect_is_group(event):
            # bot 在群里说了话（主链路回复，多半是被 @ 后回的）：开心流关注窗口，
            # 之后窗口内群里继续聊就无需被 @ 也能接。不进 per-user 追问账本。
            if self.cfg.group_flow_enabled or self.cfg.group_silence_followup_enabled:
                gid = self._get_group_id(event)
                if gid:
                    now = self._time()
                    umo = ""
                    try:
                        umo = str(getattr(event, "unified_msg_origin", "") or "")
                    except Exception:
                        umo = ""
                    group = self.state.group(bid, gid)
                    last_human_at = _num(group.get("last_human_at", 0) or 0)
                    previous_bot_spoke = _num(group.get("last_bot_spoke", 0) or 0)
                    if self.cfg.group_silence_followup_enabled and last_human_at > previous_bot_spoke:
                        group["silence_followup_reply_at"] = now
                        group["silence_followup_activity_at"] = last_human_at
                        group["silence_followup_done_for"] = 0.0
                    self.state.record_group_message(
                        bid, gid, umo, "", "", text, True, now, store_text=False,
                        is_self=True,
                    )
                    if self.cfg.group_flow_enabled:
                        self.state.open_flow(bid, gid, now, self.cfg.flow_window_minutes * 60.0)
                        # 开窗是为了等群友继续聊，不是让 bot 立刻再插一句。
                        self.state.hold_flow(bid, gid, now, self.cfg.flow_hold_seconds)
            return
        umo = _event_umo(event)
        try:
            persona_id = await resolve_persona_id(self.context, umo, self.cfg)
        except Exception:
            persona_id = ""
        with SocialEngine._account_scope(self, bid, identity.session_instance(umo), uid=uid,
                                         persona_id=persona_id):
            user = self.state.user(bid, uid)
            # 同一条消息可能被分几条发：跟上一条重复就不另记一次。
            if str(user.get("last_spoken_text", "") or "") != text[:120]:
                self.state.record_spoken(bid, uid, text, store_text=self.cfg.store_message_text)

    def _generation_conversation(
        self, user: Dict[str, Any], session_history: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """合并用户/正常聊天历史与插件账本，供本次主动消息生成使用。

        AstrBot 会话库是只读来源；插件自己主动发出的消息默认会补写进会话库
        （persist_proactive_history），补写失败时才只留在 state 的 conversation
        里。两者按文本去重后合并，避免同一句在 prompt 里出现两遍。
        """
        limit = int(getattr(self.cfg, "context_inject_count", 8) or 0)
        if limit <= 0:
            return []

        # 账本里带 ts（`_splice_ledger_into_session` 按它插位）；会话库不带。
        ledger: List[Dict[str, Any]] = []
        for item in user.get("conversation") or []:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text", "") or "").strip()
            if not text:
                continue
            ledger.append(
                {
                    "dir": "out" if item.get("dir") == "out" else "in",
                    "text": text[:300],
                    "ts": _num(item.get("ts", 0.0) or 0.0),
                }
            )
        if not session_history:
            return _strip_ts(ledger)[-limit:]

        # **按时间排序，不按来源拼接**（v1.28.1）。
        #
        # 原来是「会话库在前，账本里没有的追加到末尾」。两个来源的条目交替出现时
        # （她昨晚主动发了一句 → 用户今天回 → 她主链路回 → 用户再回），那句**主动消息
        # 会被排到用户所有回复之后**，模型看到的历史变成：
        #   对方：我也才忙完 / 我：那正好一起摸鱼 / 对方：哈哈行 / 我：刚下班今天累死了
        # 她以为「刚下班」是自己**刚说完**的话，于是接着这句往下接。用户看到的就是
        # 「她根本不知道自己在说哪一句，只会一个劲地问」。
        #
        # 去重本身没错，错的是去重之后没有恢复时间顺序。会话库的条目不带 ts
        # （AstrBot 的 history 只存 role/content），所以**不能**给它们编一个占位 ts
        # 再整体排序：整段会被一起推到账本最老一条之前或之后，顺序反而更乱。
        #
        # 做法：会话库保持原样当主干，只把账本里**它没有的**条目按 ts 插回正确位置。
        # 账本比会话库全（主动消息只在账本里），缺的正是这些；而主动消息全都带 ts，
        # 插得准。
        return _strip_ts(
            _splice_ledger_into_session(session_history, ledger, limit)
        )

    def _prepare_private_context(
        self, target: Dict[str, Any], user: Dict[str, Any], meta: Dict[str, Any],
        now: float, recent: Any,
    ) -> Tuple[Dict[str, Any], str]:
        """把「这轮能当当前对话看的素材」投影到生成目标上。

        v2.2.50：`last_message` / `last_spoken_text` / `topics` / Core 的 `said`
        都不带时间戳。把它们原样塞进 prompt，模型会把 500 小时前的一句「你冷吗」
        当成刚问的来答，于是隔几小时还在冒「不冷呀」。这里只认带时间戳、
        落在这条主动消息之后、且在有效窗口内的真实对话；其余一律不进「当前对话」。
        风格样本仍保留原始账本（那是口吻参考，不是事实）。
        """
        meta = dict(meta or {})
        category = str(meta.get("category") or "")
        try:
            limit = int(_num(getattr(self.cfg, "context_inject_count", 8)))
        except (TypeError, ValueError):
            limit = 8
        window = _num(getattr(self.cfg, "continue_window_hours", 0)) * 3600.0
        rows = (
            private_turn.dialogue(
                user, meta, now, window, include_recent_context=True,
            )
            if limit > 0 else []
        )
        peer = next((row["text"] for row in reversed(rows) if row["dir"] == "in"), "")
        own = next((row["text"] for row in reversed(rows) if row["dir"] == "out"), "")
        if category in private_turn.THREADS:
            meta.update(asked=own, about=peer)
            if category == "continue":
                meta["asked_question"] = own.endswith(("?", "？"))
        if category == "closer":
            meta["asked"] = own
            meta["about"] = ""
            meta["exchange"] = [row["text"] for row in rows if row["dir"] == "in"][-3:]
        if category == "continuity" and not rows:
            # 老状态留下的「continuity」在无真实来话时退化成普通时段类，别当续话写。
            meta.update(category="time", msg_type="", msg_type_desc="", style_hint="")
        sent = private_turn.last_proactive(user)
        waiting = private_turn.unanswered(user)
        target.update(
            _private_scene=("thread" if category in private_turn.THREADS or category == "closer" else "context" if rows else "starter"),
            _style_conversation=user.get("conversation") or [],
            _proactive_unanswered=waiting,
            _proactive_unanswered_hours=round(max(0.0, now - sent) / 3600.0, 1) if waiting else 0.0,
            _recent_proactive=[
                str(row.get("text") or "").strip() for row in recent or ()
                if isinstance(row, dict) and str(row.get("text") or "").strip()
            ],
            conversation=rows[-limit:] if limit > 0 else [],
            last_message=peer, last_spoken_text=own,
            topics=[], _said=[], cue="", loop="",
        )
        # Core 的日程/正在做的事只是背景，不能当「她刚做完」的事实进素材块。
        body = target.get("_body")
        if isinstance(body, dict):
            target["_body"] = {k: v for k, v in body.items()
                               if k not in ("activity", "day", "schedule")}
        return meta, peer

    async def _load_session_history(self, umo: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """只读 AstrBot 会话库，取最近几轮用户与正常聊天记录。

        插件主动发出的消息默认也会补写进会话库（persist_proactive_history）；
        生成时仍由 _generation_conversation 用账本补齐漏写的那些。
        条数由 context_inject_count 控制。
        """
        if limit is None:
            limit = int(getattr(self.cfg, "context_inject_count", 8) or 0)
        if limit <= 0:
            return []
        cm = getattr(self.context, "conversation_manager", None)
        if cm is None or not umo:
            return []
        try:
            cid = await cm.get_curr_conversation_id(umo)
            if not cid:
                return []
            conv = await cm.get_conversation(umo, cid)
            if conv is None or not conv.history:
                return []
            history = json.loads(conv.history)
            if not isinstance(history, list):
                return []
            out: List[Dict[str, Any]] = []
            for m in history[-limit:]:
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or "")
                content = m.get("content")
                if isinstance(content, list):
                    # 分段消息（如 qq_official 的多段 content）拼成一段纯文本
                    content = "".join(
                        str(seg.get("text", "") or "") if isinstance(seg, dict) else str(seg)
                        for seg in content
                    )
                # 会话库里存的是拼装后的消息，同样可能带框架注入块（Core 的事实块
                # 就是追加在 user 消息后面的，而 AstrBot 存的就是拼装后的那条）。
                # 不在这里洗，它会直接进生成上下文。
                text = sanitize_incoming(content)
                if not text or text.startswith("/"):
                    continue
                out.append({"dir": "out" if role == "assistant" else "in", "text": text[:300]})
            return out
        except Exception as e:
            logger.debug(f"[autonomous_social] 读取会话历史失败: {e}")
            return []

    @staticmethod
    def _spoken_text(event: Any) -> str:
        """从事件的发送结果里取出纯文本。命令回显（状态面板那种）不算她说的话。"""
        try:
            result = event.get_result()
        except Exception:
            return ""
        if result is None:
            return ""
        for name in ("is_model_result", "is_llm_result"):
            probe = getattr(result, name, None)
            if callable(probe):
                try:
                    if not bool(probe()):
                        return ""
                except Exception:
                    pass
                    continue
                break
        getter = getattr(result, "get_plain_text", None)
        if not callable(getter):
            return ""
        try:
            body = str(getter() or "").strip()
        except Exception:
            return ""
        if len(body) < 2 or body.startswith("/"):
            return ""
        return body[:400]

    def _note_soft_fail(self, where: str, exc: BaseException) -> None:
        """降级继续的地方，至少要留个痕。

        v2.2.22 那次 `_dedupe_same_event_segments` 漏了 import，`NameError` 被
        `except Exception: pass` 吞掉，去重静默空转——**代码在跑，功能没跑**。
        所以凡是「出错了也不停」的地方，都过这里：同一个位置前 3 次、之后每 50 次
        记一条 warning，既不刷屏，也不会再无声降级。
        """
        try:
            counts = getattr(self, "_soft_fail_counts", None)
            if counts is None:
                counts = {}
                self._soft_fail_counts = counts
            key = str(where or "未知")
            seen = int(counts.get(key, 0)) + 1
            counts[key] = seen
            if seen <= 3 or seen % 50 == 0:
                logger.warning(
                    f"[autonomous_social] {key} 出错了，已降级继续"
                    f"（第 {seen} 次）：{type(exc).__name__}: {exc}"
                )
        except Exception:
            pass

    def tidy_outgoing(
        self, text: str, bid: str, context: Any = (), uid: str = ""
    ) -> str:
        """普通对话回复保持原样，不由插件改写。"""
        return text

    @staticmethod
    def _get_bot_id(event: Any) -> str:
        """安全获取 bot ID。"""
        # 优先调用方法
        try:
            bid = event.get_self_id()
            if bid:
                return str(bid)
        except Exception:
            pass

        # 尝试属性
        for attr in ("self_id", "bot_id"):
            try:
                val = getattr(event, attr, "")
                if val:
                    return str(val)
            except Exception:
                pass

        # 尝试从 message_obj 获取
        try:
            msg_obj = getattr(event, "message_obj", None)
            if msg_obj:
                val = getattr(msg_obj, "self_id", "")
                if val:
                    return str(val)
        except Exception:
            pass

        return "default"

    @staticmethod
    def _get_sender_id(event: Any) -> str:
        """安全获取发送者 ID。"""
        try:
            uid = event.get_sender_id()
            if uid:
                return str(uid)
        except Exception:
            pass

        # 尝试从 sender 对象获取
        try:
            sender = getattr(event, "sender", None)
            if sender:
                uid = getattr(sender, "user_id", "")
                if uid:
                    return str(uid)
        except Exception:
            pass

        # 尝试从 message_obj 获取
        try:
            msg_obj = getattr(event, "message_obj", None)
            if msg_obj:
                sender = getattr(msg_obj, "sender", None)
                if sender:
                    uid = getattr(sender, "user_id", "")
                    if uid:
                        return str(uid)
        except Exception:
            pass

        return ""

    @staticmethod
    def _detect_is_group(event: Any) -> bool:
        """判定是否群消息。多路取证，任一权威信号说是群就按群处理。

        误判成私聊代价最大：会把一条群消息记成 per-user 记录、拿群 umo 当私聊
        目标，主动开口时把「我好想你」发进群里。所以宁可多查几处，也别漏判。
        """
        # 1. 最权威：AstrBot 的 MessageType 枚举（FriendMessage / GroupMessage）
        try:
            mt = event.get_message_type()
            token = str(
                getattr(mt, "name", "") or getattr(mt, "value", "") or mt
            ).upper()
            if "GROUP" in token or "GUILD" in token:
                return True
            if any(k in token for k in ("FRIEND", "PRIVATE", "DIRECT", "C2C")):
                return False
        except Exception:
            pass
        # 2. message_obj.group_id：群消息非空、私聊为空（官方文档明确）
        try:
            mo = getattr(event, "message_obj", None)
            if mo is not None:
                gid = getattr(mo, "group_id", None)
                if gid is None:
                    gid = getattr(mo, "group", None)
                if gid not in (None, "", 0):
                    return True
        except Exception:
            pass
        # 3. is_private_chat()：私聊 True
        try:
            ipc = event.is_private_chat()
            if isinstance(ipc, bool):
                return not ipc
        except Exception:
            pass
        # 4. is_group 布尔属性
        try:
            ig = getattr(event, "is_group", None)
            if isinstance(ig, bool):
                return ig
        except Exception:
            pass
        # 5. 最后看 unified_msg_origin 的 message_type 段
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            kind = history_ingest.umo_kind(umo)
            if kind == "group":
                return True
            if kind == "private":
                return False
        except Exception:
            pass
        return False

    @staticmethod
    def _get_group_id(event: Any) -> str:
        """安全获取群 ID（群会话的主键）。"""
        try:
            gid = event.get_group_id()
            if gid:
                return str(gid)
        except Exception:
            pass
        try:
            mo = getattr(event, "message_obj", None)
            if mo is not None:
                for attr in ("group_id", "group"):
                    val = getattr(mo, attr, None)
                    if val not in (None, "", 0):
                        return str(val)
        except Exception:
            pass
        return ""

    @staticmethod
    def _mentions_bot(event: Any, bid: str) -> bool:
        """这条群消息是不是 @ 了 bot。用作心流「有人接我插的话」的硬信号。"""
        if not bid:
            return False
        return str(bid) in SocialEngine._at_targets(event)

    @staticmethod
    def _at_targets(event: Any) -> List[str]:
        """这条消息 @ 了哪些 id（去重、原样字符串）。私聊或没有 @ 时返回空列表。

        多 bot 同群时这是唯一靠得住的「是不是在叫我」判据：
        一条消息 @ 了谁，在消息链里写得明明白白，不依赖模型猜。
        """
        at_all_cls, at_cls = SocialEngine._at_component_classes()
        out: List[str] = []
        try:
            chain = getattr(getattr(event, "message_obj", None), "message", None) or []
            for comp in chain:
                # 优先 isinstance（框架定义了类就用真类型，重命名/包装都不怕）；
                # 拿不到框架类时退到类名比对，保证只读场景也能工作。
                if at_all_cls is not None:
                    is_at_all = isinstance(comp, at_all_cls)
                    is_at = isinstance(comp, at_cls)
                else:
                    label = type(comp).__name__
                    is_at_all = label == "AtAll"
                    is_at = label == "At"
                if is_at_all:
                    # @全体成员也是「有目标」的消息：不当作没人点名的闲聊去接。
                    if "all" not in out:
                        out.append("all")
                    continue
                if not is_at:
                    continue
                val = getattr(comp, "qq", None)
                if val is None:
                    val = getattr(comp, "target", None)
                if val is None:
                    val = getattr(comp, "user_id", None)
                if val is None:
                    continue
                text = str(val)
                if text and text not in out:
                    out.append(text)
        except Exception:
            pass
        return out

    @staticmethod
    def _at_component_classes():
        """(AtAll, At) 两个框架类；导入失败时返回 (None, None) 退回类名比对。"""
        try:
            from astrbot.api.message_components import At, AtAll
        except Exception:
            try:
                from astrbot.api.message_components import At  # type: ignore
                AtAll = None  # type: ignore
            except Exception:
                return None, None
        return AtAll, At

    def _sibling_bots(self, bid: str) -> set:
        """本进程见过的其它 bot id（多 bot 同进程部署时的「兄弟」）。

        它们的消息在事件层看起来就是普通群成员，框架不会替我们区分。
        两个来源取并集：

        * 顶层 `bots` 键——有过私聊用户/被心跳结算的角色；
        * `_known_bot_ids`——本插件实例以某个 bid 真实处理过的账号（含只混群的）。

        只认确实见过的 id。各 bot 跑在不同进程/不同 state 文件时本函数恒为空——
        跨进程的兄弟认不出，README 里写清了边界。
        """
        out = set()
        try:
            for other in (self.state.data.get("bots", {}) or {}):
                other = str(other or "")
                if other and other != "default" and other != str(bid):
                    out.add(other)
        except Exception:
            pass
        try:
            for other in self.state.known_bot_ids():
                if other and other != str(bid):
                    out.add(other)
        except Exception:
            pass
        return out

    # ─── 群聊心流（v1.11.0） ───────────────────

    def _note_group_activity(self, bid: str, gid: str, now: float) -> None:
        """记一条「真人刚刚在这个群说了话」（只数非 self、非兄弟 bot，见调用点）。

        维护的是内存时间戳队列，喂给 `groupflow.activity_score`。裁剪按
        `GROUP_ACTIVITY_KEEP_SECONDS`（30 分钟）做：`activity_score` 最长只看 90 秒，
        留 30 分钟是为了「心流窗口刚开时能立刻判断这个群刚才热不热」，而不是等
        新消息重新攒。裁剪用 while + popleft：时间戳来自 `self._time()`（单调钳制
        过的墙钟），append 顺序天然非递减，队头就是最老的。
        """
        key = (str(bid or ""), str(gid or ""))
        if not key[0] or not key[1]:
            return
        try:
            ts = float(now)
        except (TypeError, ValueError):
            return
        if not math.isfinite(ts):
            return
        # 懒建这个 dict：`_observe_group` 会被只挂了少数依赖的轻量引擎桩调用
        # （本仓库的测试习惯），桩上可能没有构造期那个属性。
        bucket = getattr(self, "_group_activity_ts", None)
        if not isinstance(bucket, dict):
            bucket = self._group_activity_ts = {}
        dq = bucket.get(key)
        if dq is None:
            dq = bucket[key] = deque()
        # 时钟回拨时 ts 可能小于队尾：插到正确位置代价高且没必要，直接忽略这条
        # 活跃度采样（心流闸门里还有 is_quiet/asleep 等硬闸兜着）。
        if dq and ts < dq[-1]:
            ts = dq[-1]
        dq.append(ts)
        cutoff = ts - GROUP_ACTIVITY_KEEP_SECONDS
        while dq and dq[0] < cutoff:
            dq.popleft()

    def _group_activity(self, bid: str, gid: str, now: float) -> float:
        """这个群「现在有多热闹」的分数（0~1）；没有历史时返回 0.0。

        注意 0.0 的含义：**心流闸门会按「群里刚安静下来」抑制**。这是有意的——
        活跃度只做抑制、不构成任何开口理由，所以「没有数据」落在保守那一侧。
        """
        try:
            dq = self._group_activity_ts.get((str(bid or ""), str(gid or "")), ())
            return groupflow.activity_score(list(dq), now)
        except Exception:
            # 活跃度是辅助信号：算不出来就当 1.0（不抑制），绝不让它把心流链路
            # 抛穿——那会让一条群消息直接丢掉当前观察。
            return 1.0

    def _flow_drowsy_gap_ok(self, group: Dict[str, Any], now: float) -> bool:
        """drowsy 心流的额外节流：同一个群 30 分钟内最多接一条。

        v2.1.8 放开「睡着不接话」之后，只靠 groupflow 的活跃度门槛不够：活跃群里
        每来一条消息都满足 0.6，她会半梦半醒连刷三条。这里单独记一个
        `drowsy_last_reply_at`，与清醒时的 flow_last_reply_at 分开——不能共用，
        否则迷糊着接一句会把清醒后的正常接话也一起冷却掉。
        """
        try:
            last = float(group.get("drowsy_last_reply_at", 0) or 0)
        except (TypeError, ValueError):
            last = 0.0
        if last <= 0:
            return True
        return (now - last) >= FLOW_DROWSY_GAP_SECONDS

    async def _observe_group(self, event: Any, msg: str) -> None:
        """观察一条群消息：进参考库、刷 last_seen；如果心流窗口开着且值得接，派一个后台任务去接。

        心流、破冰、参考库只要有一个开着就需要 last_seen/umo，所以只要不是全关就记录。
        """
        if not (self.cfg.group_flow_enabled or self.cfg.group_icebreak_enabled or self.cfg.group_ref_lib_enabled or self.cfg.group_silence_followup_enabled):
            return
        # 群消息同样可能带框架块（进了群参考库就会一直被当「这个群怎么说话」的样本）
        msg = sanitize_incoming(msg)
        bid = self._get_bot_id(event)
        gid = self._get_group_id(event)
        if not bid or not gid:
            return
        # 本账号真实处理到了群消息 → 它是个真实 bot。记下来供 _sibling_bots 识别
        # （只混群、从不私聊的兄弟也会出现在顶层 bots 之外，靠这个名单补上）。
        try:
            self.state.note_bot_id(bid)
        except Exception:
            pass
        uid = self._get_sender_id(event)
        # bot 自己的群发言不进参考库（不学自己）；主链路回复另走 note_spoken 开窗
        is_bot = bool(uid) and uid == bid
        # 兄弟 bot（同一账本里见过的其它 bot）：也不是真人。它们的消息不进风格库、
        # 不触发心流——不然多 bot 同群时，一个 bot 说话，另一个 bot 把它当群友接一句，
        # 串台就是从这儿开始的。
        is_sibling = bool(uid) and uid in self._sibling_bots(bid)
        umo = ""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
        except Exception:
            pass
        if _platform_skipped(umo):
            return
        group_name = ""
        try:
            group_name = str(getattr(event, "get_group_name", lambda: "")() or "")
        except Exception:
            group_name = ""
        sender_name = ""
        try:
            sender_name = str(event.get_sender_name() or "")
        except Exception:
            sender_name = ""

        store_text = self.cfg.group_ref_lib_enabled and self.cfg.group_store_message_text
        now = self._time()
        g = self.state.record_group_message(
            bid, gid, umo, group_name, sender_name, msg, is_bot or is_sibling, now,
            store_text=store_text and not is_sibling, sample_cap=self.cfg.group_ref_sample_size,
            # 只有「我自己」不算别人开口；兄弟 bot 说话要刷 last_human_at。
            is_self=is_bot,
        )
        # 群活跃度（v1.28.16）：只数**真人**发言。放在下面所有早退之前——活跃度
        # 要在任何时候都跟得上，否则「心流窗口刚打开时」永远没有历史、分数恒 0，
        # 这道抑制会把所有群都按「刚安静下来」处理。
        if not is_bot and not is_sibling:
            self._note_group_activity(bid, gid, now)
        # 有人 @ 了 bot 且心流窗口开着：算「接住了我刚插的话」，把连着插没人理的计数清零，
        # 允许继续接。不是 @ 的普通群聊不算接话（避免一有人说话就当受欢迎继续无脑插）。
        # P3-08：原来下面 `_mentions_bot` 和心流分支的 `_at_targets` 各解析一次
        # 消息链，同一条群消息解析两遍。这里算一次共用，两处结果还必然一致——
        # 分开算时一旦 at_targets 对分段消息的解析有细微差别，就会出现「算 @ 了
        # 本 bot、却又当作没 @」的自相矛盾。
        _at_ids = self._at_targets(event) if (not is_bot and not is_sibling) else []
        if (
            not is_bot
            and not is_sibling
            and bool(bid)
            and str(bid) in _at_ids
            and _num(g.get("flow_open_until", 0) or 0) > now
        ):
            self.state.note_flow_pickup(bid, gid)
        # 心流：窗口开着、不是 bot（自己和兄弟都算）发的、**没有任何 @**、预筛过了，
        # 才去试着接一句。
        #
        # 「无艾特接话」的字面意思就是接没人点名的话：
        # - 消息 @ 了别人（哪怕不是本 bot）→ 那是对着某个具体的人说的，不掺和；
        # - 消息 @ 了本 bot → 主链路会正经回它，心流再插一句就是同一个人连说两遍；
        # - 多 bot 同群时，@ 还常常是「另一台 bot 在跟它说话」的信号，接了就串台。
        if not self.cfg.group_flow_enabled or is_bot or is_sibling:
            return
        if _at_ids:
            return
        # v3.1.0：记下这一波谁在说、说到哪了。只服务「对方说完没有」这一个判断，
        # 与 record_group_message（整群活跃度/参考库，含 bot 自己）分开。
        try:
            self.state.note_flow_turn(
                bid, gid, sender_name, msg, now,
                store_text=bool(self.cfg.group_store_message_text),
            )
        except Exception:
            pass
        if _num(g.get("flow_open_until", 0) or 0) <= now:
            return
        if not groupflow.flow_prefilter(msg, is_command=False):
            return
        is_quiet, asleep = _person_flow_state(self, bid, now)
        # v2.1.8：睡着不再直接拦（用户原话「谁说不能迷迷糊糊的」），但同一个群
        # 30 分钟只许接一条——否则活跃群里她会半梦半醒连刷。清醒后这条记录
        # 不影响正常接话（与 flow_last_reply_at 分开记）。
        if asleep and not self._flow_drowsy_gap_ok(g, now):
            self.log(f"群 {gid} 心流本轮不接：迷糊着，离上一条 drowsy 不到 {int(FLOW_DROWSY_GAP_SECONDS // 60)} 分钟")
            return
        # 上一波「插了没人理」的账要能随时间作废，否则这个群会被**永久**钉在退出阈值上：
        # 计数只由「新开窗」或「被 @」清零，而不再插话就永远不会新开窗。
        # 放在这里而不是闸门里 —— `flow_should_consider` 是纯函数，改状态得留在状态层。
        self.state.forgive_stale_flow_ignored(bid, gid, now)
        # 语境：她要看这个群**现在在干什么**，而不是只盯着这一条消息。
        # 近几条真人发言（去掉她自己）用来判断「是不是两个人在对聊」；本条消息开头
        # 如果叫了某个群友的名字，那它就是在叫那个人。S3（v1.28.0）：这两件事不再
        # 硬拦，而是写成 `context_note` 放进提示词交给模型判断——用户原话
        # 「不是必须，但是能不能插嘴看模型」。
        speakers = [
            str(s.get("name", "") or "").strip()
            for s in (g.get("samples") or [])
            if not s.get("self") and str(s.get("name", "") or "").strip()
        ]
        addressed = groupflow.addressed_to(msg, speakers)
        # v2.2.1：这句话开头如果叫了某个群友的名字，那它是在叫**那个人**，不是在叫她。
        # 以前这里只把这件事写成提示词里的一句「最后一句像是说给 X 的」，模型照样
        # 把它当提问接过去，群里就出现「别人没叫她，她却像被叫了一样」的插话
        # （用户原话：「别人没叫他搞得好像别人叫他了一样」）。
        # `speakers` 是从 samples 里剔掉她自己之后取的名字，所以 addressed 非空
        # 就一定是别人，不可能是她的名字——这里硬拦是安全的。
        if addressed:
            self.log(f"群 {gid} 心流本轮不接：这句话在叫 {addressed}，不是在叫她")
            return
        context_note = groupflow.flow_context_note(speakers, addressed)
        # v3.1.0：先看「对方这一句说完没有」——独立记录 + 8 秒短窗口，与 30 分钟的
        # alive 不是一回事（alive 只说上次接话的对象还在活跃窗口）。没说完不是
        # 「不接」：先挂起，排一次短延迟复查，别把这句话咽掉。
        try:
            _utter = self.state.flow_utter(bid, gid, now)
        except Exception:
            _utter = {}
        _fmode, _fmode_why = self._flow_mode(bid, gid, now)
        try:
            self.state.note_flow_mode(bid, gid, _fmode, now)
        except Exception:
            pass
        if (
            isinstance(_utter, dict)
            and bool(_utter.get("known", True))
            and not bool(_utter.get("done"))
        ):
            _wait_why = str(_utter.get("reason") or "对方好像还没说完")
            self.log(f"群 {gid} 心流本轮等一等（{_fmode}）：{_wait_why}")
            try:
                self.state.note_flow_skip(bid, gid, now, "还没说完：" + _wait_why)
            except Exception:
                pass
            try:
                _uage = float(_utter.get("age", 0.0) or 0.0)
            except (TypeError, ValueError):
                _uage = 0.0
            self._schedule_flow_recheck(
                bid, gid, max(1.0, FLOW_UTTER_DONE_SECONDS - _uage)
            )
            return
        if _fmode == "flow_thread":
            self.log(f"群 {gid} 心流本轮按接力判：{_fmode_why}")
        ok, why = groupflow.flow_should_consider(
            g, now,
            max_replies=self.cfg.flow_max_replies_per_window,
            min_gap_seconds=self.cfg.flow_min_gap_seconds,
            hourly_cap=self.cfg.flow_hourly_cap,
            hour_count=self.state.flow_hour_count(g, now),
            ignored_exit=self.cfg.flow_ignored_exit,
            is_quiet=is_quiet,
            asleep=asleep,
            interject_enabled=self.cfg.group_interject_others,
            context_note=context_note,
            # 别人对聊时，刚插过话就先缓一缓：至少是这个 Bot 自己的最小间隔，
            # 并且不短于 3 分钟——上一句刚落就再扎进两个人的对话里最招人烦。
            interject_gap_seconds=max(self.cfg.flow_min_gap_seconds, 180),
            # 同上：尝试也要节流，别让每条群消息都重打一次 LLM。
            attempt_gap_seconds=self._flow_attempt_gap(),
            # v1.28.16：群活跃度只做抑制（低于门槛就不硬接），不因高分放行任何东西。
            # v2.1.8：睡着时门槛抬到 0.6——迷糊着判断力差，群里不够热闹就别硬接。
            activity=self._group_activity(bid, gid, now),
            activity_min=FLOW_DROWSY_ACTIVITY_MIN if asleep else 0.0,
        )
        if not ok:
            self.log(f"群 {gid} 心流本轮不接：{why}")
            return
        if context_note:
            # 日志要能区分「两人对聊但交给模型判断」与「配置关闭不插话」——
            # 后者在 `why` 那条日志里已经写明了。
            self.log(f"群 {gid} 心流：{context_note}；交给模型判断要不要插")
        # 同一个群已有一条接话在生成中：先挣着。不然这条会抢在上一条落账前
        # 过闸（计数只在 note_flow_reply 里才 +1），两条同时发出就派了 min_gap。
        # 检查与标记都在同一个事件循环步里、create_task 前无 await → 原子。
        if (bid, gid) in self._flow_inflight:
            self.log(f"群 {gid} 心流本轮不接：上一条还在生成中")
            return
        self._flow_inflight.add((bid, gid))
        # 后台任务：不阻塞观察链路；生成前会再校一次闸
        task = asyncio.create_task(self._flow_reply(bid, gid, now))
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _flow_mode(self, bid: str, gid: str, now: float) -> Tuple[str, str]:
        """v3.1.0：这一轮是「接一句」还是「接力」（flow_single / flow_thread）。

        · flow_single：没有正在进行的接力——上次接话已出 30 分钟窗口，或者上次接的
          人之后没再说话（现在说话的是别人）。这时接的是**当前这一句**。
        · flow_thread：上次接的人还在说，或者这一波已连着好几句子——接的是**这段
          对话**，所以要等对方说完才插（调用点拿 utter["done"] 把关）。

        只用 flow_round 的只读快照，不结算、不写状态：模式是解释用的，判定仍在
        原来的闸门里。
        """
        try:
            rnd = self.state.flow_round(bid, gid)
        except Exception:
            rnd = {}
        if not isinstance(rnd, dict):
            rnd = {}
        try:
            utter = rnd.get("utter") or {}
        except Exception:
            utter = {}
        if not isinstance(utter, dict):
            utter = {}
        alive = bool(rnd.get("alive"))
        reply_to = str(rnd.get("reply_to") or "")
        participating = bool(rnd.get("reply_participating"))
        try:
            count = int(utter.get("count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        speaker = str(utter.get("speaker") or "")
        if not alive:
            return "flow_single", "上次接话已经出了 30 分钟窗口，这轮重新起"
        if reply_to and participating:
            return (
                "flow_thread",
                f"上次接的 {reply_to} 之后还在说（这一波第 {count} 句）",
            )
        if count >= 2:
            return "flow_thread", f"这一波已经连着 {count} 句，接的是这段对话"
        if reply_to and speaker and speaker != reply_to:
            return (
                "flow_single",
                f"上次接的是 {reply_to}，{speaker} 接过了话头，这轮只接当前这句",
            )
        return "flow_single", "这轮只接当前这一句"

    def _schedule_flow_recheck(self, bid: str, gid: str, delay: float) -> None:
        """v3.1.0：对方还没说完时，短延迟后再看一次，别把这一句咽掉。

        心流是事件驱动的：只在消息到达时判一次，没人接着说就再也不会重新评估，
        于是「先等等」会变成「永远不接」。这里排一次复查（最多 12 秒），到点重走
        _flow_reply——生成前会把闸门、配额、说完判定全部重算一遍，不绕任何一道闸。
        同一个群同时只排一个，免得连发几条消息排出一串。
        """
        key = (str(bid), str(gid))
        if key in self._flow_recheck:
            return
        try:
            _delay = float(delay)
        except (TypeError, ValueError):
            _delay = FLOW_UTTER_DONE_SECONDS
        _delay = max(1.0, min(_delay, 12.0))
        self._flow_recheck.add(key)

        async def _later() -> None:
            try:
                await asyncio.sleep(_delay)
                if (bid, gid) in self._flow_inflight:
                    return
                self._flow_inflight.add((bid, gid))
                await self._flow_reply(bid, gid, self._time())
            except Exception as exc:
                logger.debug(f"[autonomous_social] 群 {gid} 心流复查失败: {exc}")
            finally:
                self._flow_recheck.discard(key)

        task = asyncio.create_task(_later())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def _flow_attempt_gap(self) -> float:
        """心流两次**尝试**之间至少隔多久（秒）。

        与 `flow_min_gap_seconds`（两句真正发出去的话之间）分开：那个数的是
        「说出去的话别太密」，这个数的是「别把 LLM 当免费的打」。

        取 `flow_min_gap_seconds` 与一个下限的较大者：下限 60 秒——再短的话
        活跃群里两条消息就能打一次模型，限流期间尤其浪费。
        没有单独配置项：复用现有那个即可，主人要调节奏时改的还是同一个数。
        """
        try:
            base = float(getattr(self.cfg, "flow_min_gap_seconds", 120) or 120)
        except (TypeError, ValueError):
            base = 120.0
        return max(base, 60.0)
    async def _flow_reply(self, bid: str, gid: str, trigger_ts: float) -> None:
        """包一层 in-flight 释放：无论生成/发送成不成功、中途抛不抛，都把
        该群的在途标记拿掉，让后续消息能重新触发（此时计数/min_gap 已落账）。"""
        if not _group_gate(self):
            return
        try:
            await self._flow_reply_inner(bid, gid, trigger_ts)
        finally:
            self._flow_inflight.discard((bid, gid))

    @staticmethod
    def _is_degenerate_segment(reason: str) -> bool:
        """这段是模型多吐的一句废话（纯称呼/只有标题），不是「她驾驭不了这句话」。

        v2.2.4：这类段以前会让**整条消息**作废——实测一夜 36 次（
        「空泛（正文只有 '笨凝'）」8 次、「整条只有一行标题、没有正文」22 次等）。
        一句话不值得让整条作废：丢掉坏段、剩下的照发。
        """
        text = str(reason or "")
        return text.startswith("空泛") or text.startswith("整条只有一行标题")

    # v2.2.6：主段不能是碎片——只有称呼、半句（以「因为」收尾）、或指着「那句」的指代。
    @staticmethod
    def _lead_body(text: str) -> str:
        """Deprecated compatibility helper; preserve text exactly."""
        return str(text or "")

    @staticmethod
    def _incomplete_lead(text: str, names: Tuple[str, ...] = ()) -> bool:
        """Deprecated compatibility gate; generated wording is not classified here."""
        return False

    @staticmethod
    def _merge_incomplete_lead(
        segments: List[str], waits: List[float], names: Tuple[str, ...] = ()
    ) -> Tuple[List[str], List[float], str]:
        """Deprecated compatibility helper; preserve every segment and delay."""
        return list(segments or []), list(waits or []), ""


    @staticmethod
    def _verify_all_segments(segments, *, recent=(), called="", allow_short=False,
                             require_about_peer=False, msg_type="", species="", max_length=0,
                             peer_context=(), peer_context_kind="private", now=0.0):
        """Reject the complete draft if any final segment violates a hard boundary."""
        if not segments:
            return "", "没有可发送的消息段"
        seen = set()
        for text in segments:
            body = str(text or "")
            if not body.strip():
                return body, "空消息段"
            normalized = " ".join(body.split())
            if normalized in seen:
                return body, "同一消息中出现完全重复的段"
            seen.add(normalized)
            passed, reason = verify_hard_safety(
                body, species=species, max_length=max_length
            )
            if not passed:
                return body, reason
            quality_why = conversation_quality.proactive_content_issue(
                body, peer_context, now, group=(peer_context_kind == "group")
            )
            if quality_why:
                return body, quality_why
        return "", ""

    async def _flow_reply_inner(self, bid: str, gid: str, trigger_ts: float) -> None:
        """在关注窗口内无 @ 接一句。生成前重校闸（状态可能变了），模型可选择不接。"""
        if not self.running or not self.cfg.enabled or not self.cfg.group_flow_enabled:
            return
        breaker = self.send_breaker_left(bid)
        if breaker > 0:
            # 群消息比心跳密得多：熔断期间每条群消息都会走到这里，不早退就是一轮群消息
            # 一次 LLM。而现在发不出去，写了也白写。
            return
        now = self._time()
        g = self.state.group(bid, gid)
        umo = str(g.get("umo", "") or "")
        if not umo:
            return
        is_quiet, asleep = _person_flow_state(self, bid, now)
        # v2.1.8：生成前重校也要过 drowsy 节流——_observe_group 过闸到真正生成之间
        # 可能已经有另一条 drowsy 发出去了（群消息密时尤其如此）。
        if asleep and not self._flow_drowsy_gap_ok(g, now):
            return
        # 上一波「插了没人理」的账要能随时间作废，否则这个群会被**永久**钉在退出阈值上：
        # 计数只由「新开窗」或「被 @」清零，而不再插话就永远不会新开窗。
        # 放在这里而不是闸门里 —— `flow_should_consider` 是纯函数，改状态得留在状态层。
        self.state.forgive_stale_flow_ignored(bid, gid, now)
        # 生成前重校也要看语境：生成要几秒，这几秒里群里可能已经变成两个人对聊、
        # 或者有人开始叫别人了。S3（v1.28.0）起这两件事不再直接否掉，而是把**最新**
        # 语境带进提示词——模型看到的是当下这个群，而不是几秒前的快照。
        # 触发消息的原文不在这个函数里，只能从 samples 里取最新一条真人发言来判
        # 「这句话是不是在叫谁」。
        speakers = [
            str(s.get("name", "") or "").strip()
            for s in (g.get("samples") or [])
            if not s.get("self") and str(s.get("name", "") or "").strip()
        ]
        latest_human = ""
        for sample in reversed(g.get("samples") or []):
            if sample.get("self"):
                continue
            latest_human = str(sample.get("text", "") or "")
            break
        _addressed = groupflow.addressed_to(latest_human, speakers)
        # v2.2.1：与 `_observe_group` 同一道闸——这句话开头叫的是别人，就不是在叫她，
        # 不接。生成前这几秒群里可能刚换了说话对象，所以这里要重算一次。
        if _addressed:
            self.log(f"群 {gid} 心流本轮不接：这句话在叫 {_addressed}，不是在叫她")
            return
        context_note = groupflow.flow_context_note(speakers, _addressed)
        # v3.1.0：生成前重校也要看「对方说完没有」——这几秒里对方可能又补了半句。
        # 这里不再排复查（_observe_group 已经排过），只把原因记下来给状态页。
        try:
            _utter = self.state.flow_utter(bid, gid, now)
        except Exception:
            _utter = {}
        if (
            isinstance(_utter, dict)
            and bool(_utter.get("known", True))
            and not bool(_utter.get("done"))
        ):
            _wait_why = str(_utter.get("reason") or "对方好像还没说完")
            self.log(f"群 {gid} 心流本轮不接：还在等对方说完（{_wait_why}）")
            try:
                self.state.note_flow_skip(bid, gid, now, "还没说完：" + _wait_why)
            except Exception:
                pass
            return
        ok, why = groupflow.flow_should_consider(
            g, now,
            max_replies=self.cfg.flow_max_replies_per_window,
            min_gap_seconds=self.cfg.flow_min_gap_seconds,
            hourly_cap=self.cfg.flow_hourly_cap,
            hour_count=self.state.flow_hour_count(g, now),
            ignored_exit=self.cfg.flow_ignored_exit,
            is_quiet=is_quiet,
            asleep=asleep,
            interject_enabled=self.cfg.group_interject_others,
            context_note=context_note,
            interject_gap_seconds=max(self.cfg.flow_min_gap_seconds, 180),
            # 「模型选择不接」也要占一次尝试：不然活跃群里每条消息都重打一次 LLM。
            attempt_gap_seconds=self._flow_attempt_gap(),
            # 生成前重校（v1.28.16）：这几秒里群里可能已经安静下来了，也重新算一次。
            activity=self._group_activity(bid, gid, now),
            activity_min=FLOW_DROWSY_ACTIVITY_MIN if asleep else 0.0,
        )
        if not ok:
            return
        # ── 群硬收口（social/throttle.py）──
        # 群里已经连着几轮「她插话、没人理」时先闭嘴一段时间。判据是**已确认送达**
        # 的轮次时间戳（samples 里 self=True 的 ts），不是「想发」的次数：没送出去的
        # 那些不该把群算成热场。整段 fail-open——算不出来就照常插话。
        if getattr(self.cfg, "group_closeout_enabled", False):
            try:
                _rounds = [
                    _num(s.get("ts", 0) or 0)
                    for s in (g.get("samples") or [])
                    if s.get("self") and _num(s.get("ts", 0) or 0) > 0
                ]
                _closeout = closeout_state(
                    _rounds,
                    now,
                    window_seconds=self.cfg.group_closeout_window_seconds,
                    threshold=self.cfg.group_closeout_threshold,
                    cooldown_seconds=self.cfg.group_closeout_cooldown_seconds,
                )
            except Exception as e:
                self.log(f"群收口判定失败（照常插话）: {e}")
                _closeout = {}
            if isinstance(_closeout, dict) and _closeout.get("active"):
                # 归因只决定「这条算不算在叫她」：At / 当面叫名字是直呼，其余一律
                # 按普通插话处理（收口期间静音）。reason 用闸门码，便于状态页回放。
                try:
                    _attr = groupflow.attribution(
                        latest_human,
                        bot_id=bid,
                        bot_names=(str(self._last_persona.get(bid, "") or ""),),
                        known_names=tuple(speakers),
                    )
                    _attr_reason = str((_attr or {}).get("reason") or "")
                except Exception:
                    _attr_reason = ""
                _closeout_reason = {
                    "mention": "mention",
                    "name_only": "direct_word",
                }.get(_attr_reason, "flow_interject")
                if not closeout_allows(_closeout_reason, _closeout):
                    self._note_blocked(
                        "closeout_active",
                        "群里最近连着她插话没人接，先收口 "
                        f"{int(_num(_closeout.get('remaining_seconds', 0)))} 秒",
                        reason=_closeout_reason,
                        recent_wakeups=int(_num(_closeout.get("recent_wakeups", 0))),
                        until=float(_num(_closeout.get("until", 0))),
                    )
                    return
        group_ctx = self._build_group_ctx(bid, gid, g)
        group_ctx["now"] = now
        group_ctx["clock_offset"] = self._clock_offset_for(bid)
        group_ctx["context_note"] = context_note
        # v2.1.8：把「迷迷糊糊」告诉生成侧。提示词由 generator 侧接（不在本次 scope），
        # 这里只负责把状态放进 ctx；拿不到该键的旧生成器会自然忽略。
        group_ctx["drowsy"] = bool(asleep)
        # v3.0.3：心流是**主动插话**，与破冰共用同一套群闸。3.0.2 只给破冰加了
        # 闸，有人说话时的心流一条都不经过：没绑定的角色照样插嘴、两个角色前后脚
        # 接同一句话、隔离中的群照发、群日上限被顶破。这里在花钱生成之前先拦。
        # 被 @、被叫到、正常回话不走心流（_observe_group 里带 @ 直接不进），所以
        # 这道闸挡不到正常回复链。
        if await SocialEngine._group_flow_gate_block(self, bid, gid, now):
            return
        if context_note:
            self.log(f"群 {gid} 心流：{context_note}；交给模型判断要不要插")
        try:
            _persona_name, persona_prompt = await self._persona(umo, bid)
        except Exception as e:
            self.log(f"群 {gid} 解析人格失败: {e}")
            persona_prompt = ""
        # 记一次尝试：无论模型答不答应，这一轮都算试过。
        # 少了它，「模型选择不接」就不占任何配额，活跃群里会一条消息一次 LLM。
        self.state.note_flow_attempt(bid, gid, now)
        try:
            parts = await self.generator.group_message(
                umo, "flow", group_ctx, persona_prompt,
                at=now, clock_offset=self._clock_offset_for(bid),
            )
        except Exception as e:
            if throttle.allow(f"flow.generate.{bid}"):
                logger.warning(
                    f"[autonomous_social] 群心流生成失败: {e}" + throttle.summary(f"flow.generate.{bid}")
                )
            return
        if not parts:
            self.log(f"群 {gid} 心流：模型选择不接或生成为空")
            # v3.1.0：模型答 NO 也是「这轮没接」的一种，要能被状态页看见。
            try:
                self.state.note_flow_skip(bid, gid, now, "模型判断接不上（答 NO 或生成为空）")
            except Exception:
                pass
            return

        # ── 验收层（与私聊侧同一套五道检查）────────────────────
        # 群心流以前没有任何验收：模型写什么就发什么，含动机泄漏、括号截断、
        # 复读（同一晚 23 条一个调子）的毛病都可能直接进群。与私聊侧对齐：
        # 判不过就不发（不重生成、不退回）——宁可不接，不可发一条废话。
        # 先拆段再逐段验：只验 parts[0] 的话，后续补发的段等于免检。
        # 近期发过的话用她在这个群自己说过的，防接话与自己的上一句重复。
        try:
            own_recent_texts = [
                str(t).strip()
                for t in (group_ctx.get("own_recent") or [])
                if str(t).strip()
            ]
        except Exception:
            own_recent_texts = []
        called = str(self._last_persona.get(bid, "") or "")
        # 拆不拆、隔多久：跟这个 Bot 的分段回复设置。模型已经分过的段（---）也一并
        # 交给它定：主人没开分段就合并回一条，开了才按框架的拆法与间隔发。
        segments, waits = pacing.plan_segments(
            parts, umo, self.context,
            allow_burst=bool(getattr(self.cfg, "allow_burst", False)),
        )
        if not segments:
            return
        # Preserve model-created segments; reject the draft if the configured cap is exceeded.
        segments, waits = _cap_group_segments(
            segments, waits,
            int(getattr(self.cfg, "group_topic_max_segments", 0) or 0),
            int(getattr(self.cfg, "max_message_length", 0) or 0),
        )
        if not segments:
            self.log(f"群 {gid} 心流段数超出上限或为空，本轮不发")
            return
        # Sleepy mode only permits one-part replies; reject multipart drafts without dropping text.
        if asleep and len(segments) > 1:
            self.log(f"群 {gid} 当前状态不适合连发，本轮不发")
            return

        bad_text, flow_why = self._verify_all_segments(
            segments, recent=own_recent_texts, called=called,
            species=_species_safe(self, bid),
            max_length=int(getattr(self.cfg, "max_message_length", 0) or 0),
            peer_context=group_ctx.get("recent") or (),
            peer_context_kind="group",
            now=now,
        )
        if bad_text or flow_why:
            self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
            self._m["last_rejected"] = str(bad_text)[:200]
            if throttle.allow(f"flow.rejected.{bid}", window=1800.0):
                logger.info(
                    f"[autonomous_social][{bid}] 群 {gid} 心流验收不过，未发送：{flow_why}｜"
                    f"原文：{str(bad_text)[:120]!r}"
                    + throttle.summary(f"flow.rejected.{bid}")
                )
            self.log(f"群 {gid} 心流验收不过（{flow_why}），不发")
            try:
                self.state.note_flow_skip(bid, gid, now, "验收不过：" + str(flow_why))
            except Exception:
                pass
            return

        # v3.0.3：生成要几秒，这几秒里额度可能已经被别的路径用掉、群也可能刚被
        # 隔离——**先查再发**，发出去之后才记账（note_group_send 在成功分支里）。
        # 绑定不重查：本次已经过了，中途改配置不该让这条半路作废。
        if await SocialEngine._group_flow_gate_block(
            self, bid, gid, self._time(), include_binding=False
        ):
            return

        _send_res = await self._send_with_retry(umo, segments[0], bid)
        ok_send, err, peer_unreachable = _send_res
        if not ok_send:
            if _is_local_skip(_send_res):
                # 本地闸（安静时段/按人冷却/坏 umo/平台熔断）不是「这个群发不出去」：
                # 原来这里一律当发送失败给群记 fail_count 并指数退避（最久 8 小时），
                # 安静时段一过，一个好好的群还被压着；坏 umo 更是每轮都撞同一面墙。
                # 只记一笔日志就收手，下一轮心跳自然重来。
                self.log(f"群 {gid} 心流本轮跳过（本地闸）：{err}")
                return
            if peer_unreachable:
                # 「你已被移除群聊」/「群已解散」这类报错不会自愈：24h 隔离只是
                # 让下一轮再撞一次同一面墙。永久隔离，直到有人在群里重新说话
                # （`observe` 会清掉隔离）。
                if self._is_permanent_dead_error(err):
                    self.state.block_group(
                        bid, gid, self._time() + _PERMANENT_DEAD_SECONDS, err
                    )
                    logger.warning(
                        f"[autonomous_social] 群 {gid}（bid={bid}）平台报告已不在群/群不存在，"
                        f"永久隔离（群里有人说话才恢复）：{err}"
                    )
                else:
                    self.state.block_group(bid, gid, self._time() + SEND_BLOCK_HOURS * 3600.0, err)
                    logger.warning(f"[autonomous_social] 群 {gid}（bid={bid}）发送失败，隔离 {SEND_BLOCK_HOURS}h：{err}")
            else:
                self.log(f"群 {gid} 心流发送失败：{err}")
                g = self.state.group(bid, gid)
                try:
                    n = int(g.get("fail_count", 0) or 0) + 1
                except (TypeError, ValueError):
                    n = 1
                g["fail_count"] = n
                delay = min(
                    SEND_FAIL_COOLDOWN_BASE * (2 ** min(n - 1, 6)),
                    SEND_FAIL_COOLDOWN_MAX,
                )
                self.state.block_group(
                    bid, gid, self._time() + delay, err or "发送失败"
                )
                self.log(
                    f"群 {gid} 心流发送失败，{int(delay / 60)} 分钟后再试：{err}"
                )
            return
        sent_ts = self._time()
        try:
            self.state.group(bid, gid)["fail_count"] = 0
        except Exception as exc:
            logger.debug(f"[autonomous_social] 清群 {gid} 发送失败计数失败: {exc}")
        if asleep:
            # v2.1.8：drowsy 的 30 分钟节流只记真正发出去的那一条（失败/验收不过
            # 不算），否则模型偶尔抽风一次就白白占掉半小时的迷糊额度。
            try:
                self.state.group(bid, gid)["drowsy_last_reply_at"] = sent_ts
            except Exception as exc:
                logger.debug(f"[autonomous_social] 记群 {gid} drowsy 时间失败: {exc}")
        self.state.note_flow_reply(
            bid, gid, sent_ts, segments[0],
            sample_cap=self.cfg.group_ref_sample_size,
            store_text=self.cfg.group_store_message_text,
            # v3.0.6：记下这句接的是谁的话（生成时点名的那一位）。
            reply_to=str((group_ctx.get("latest") or {}).get("name") or ""),
        )
        # v2.1.0：心流发出去的也算进「她最近怎么说话」的账，起话头的反问闸才
        # 不是只看起话头自己。
        try:
            self.state.note_send_shape(bid, segments[0], sent_ts)
            # v2.1.2：心流也算进「她今天在群里说了几句」的全局账。
            self.state.note_group_send(
                bid, sent_ts, self._moment_of(bid, sent_ts).strftime("%Y-%m-%d"),
                reply=True,
            )
            # v3.0.3：群里主动开口后记**群聊面**令牌（不是私聊面那份
            # last_any_bot_proactive_ts）。破冰/起话头/心流三处都写这一本，
            # 状态页才能说清「群里刚是谁开的口」，也不会顺手压住私聊间隔。
            self.state.note_any_bot_group_proactive(
                sent_ts, bid=bid,
                platform=SocialEngine._account_platform(self, bid),
                gid=gid,
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 记心流发送形态失败: {exc}")
        await self._persist_state()
        self.log(f"群 {gid} 心流接话→ {segments[0]}")
        # 同一句拆成了多段：剩下的快速补发。算同一次插话（不再各自计额/过闸）。
        if len(segments) > 1:
            self._schedule_group_burst(bid, gid, umo, segments[1:], waits, sent_ts)

    def _build_group_ctx(self, bid: str, gid: str, g: Dict[str, Any]) -> Dict[str, Any]:
        """给生成侧凑群上下文：风格参考 + 最近几条群友发言 + 上一句心流接的话。"""
        samples = g.get("samples", []) or []
        # v2.1.8：群聊接不上话。旧实现直接把 context_inject_count（默认 5）当条数，
        # 5 条消息在活跃群里只够看半分钟前的事，模型当然接不上；用户配 0 时群路径
        # 更被旧的 max(1, … or 5) 强塞 5 条。群路径至少给 12 条，用户配得更大就听
        # 用户的；上限 40 防 token 爆炸（一条群消息几百字时 40 条已经上万 token）。
        try:
            _cfg_n = int(getattr(self.cfg, "context_inject_count", 8) or 0)
        except (TypeError, ValueError):
            _cfg_n = 8
        n = max(
            GROUP_CONTEXT_INJECT_MIN,
            min(GROUP_CONTEXT_INJECT_MAX, max(_cfg_n, GROUP_CONTEXT_INJECT_DEFAULT)),
        )
        recent = [
            {
                "name": str(s.get("name", "") or ""),
                "text": str(s.get("text", "") or ""),
                "self": bool(s.get("self")),
                "ts": s.get("ts"),
            }
            for s in samples[-n:]
            if str(s.get("text", "") or "").strip()
        ]
        style_ref = ""
        if self.cfg.group_ref_lib_enabled:
            style_ref = groupflow.build_style_reference(
                self.state.group_samples(bid, gid, self.cfg.group_ref_prompt_count)
            )
        # 她自己最近在这个群里说过的话（最新在前）。以前只传最后一条
        # `last_flow_reply_text`，连发的后续句读不到——模型以为自己上一句还是第一条，
        # 于是接话要么重复、要么跟自己的最新句对不上。
        own_recent: List[str] = []
        for s in reversed(samples):
            if not s.get("self"):
                continue
            text = str(s.get("text", "") or "").strip()
            if not text:
                continue
            if text in own_recent:
                continue
            own_recent.append(text)
            if len(own_recent) >= 3:
                break
        # 最新一条群友发言（不是她自己的）：接话建议要指向它。
        latest: Dict[str, Any] = {}
        for s in reversed(samples):
            if s.get("self"):
                continue
            text = str(s.get("text", "") or "").strip()
            if not text:
                continue
            latest = {"name": str(s.get("name", "") or ""), "text": text}
            break
        # v2.1.8：最后一条是不是在叫某个群友。生成侧据此决定「这条接话要不要顺着
        # 那个人说」——以前 ctx 里只有 speakers 列表，模型得自己从上下文猜谁在被叫。
        # 用 groupflow 现成的判定（与心流语境提示同一套），没有则 None。
        _speakers = [
            str(s.get("name", "") or "").strip()
            for s in samples
            if not s.get("self") and str(s.get("name", "") or "").strip()
        ]
        addressed = ""
        if latest:
            try:
                addressed = groupflow.addressed_to(str(latest.get("text", "") or ""), _speakers)
            except Exception:
                addressed = ""
        return {
            "recent": recent,
            "style_ref": style_ref,
            # 她在这个群自己说过的话：用不用 emoji 由此判定，不是配置开关
            "emoji": emoji_habit(
                [str(s.get("text", "") or "") for s in samples if s.get("self")]
            ),
            "last_flow_text": str(g.get("last_flow_reply_text", "") or ""),
            # v3.0.6：这次要接谁的话。与 latest 同源，单独给一个键是为了让
            # 生成侧不必再判断「latest 是不是她自己的」。
            "reply_to": dict(latest) if latest else {},
            "own_recent": own_recent,
            "latest": latest,
            # v2.1.8：最后一条在叫谁（昵称），没叫则 None。生成侧接话时可顺着这个人。
            "addressed": addressed or None,
            "group_name": str(g.get("name", "") or ""),
            # G3：近期在群里说过话的人名（供「自然地点一下某个人」）。
            "members": groupflow.member_names(samples) if self.cfg.group_mention_member else [],
        }

    SPECIES_CACHE_TTL = 600.0

    def _species_of(self, bid: str) -> str:
        """角色的种族（Core 门面的 `her.species`）。取不到返回空串。

        v2.2.7 / issue #10 / #15：物种信息一直只进提示词，验收层和本地兜底素材
        都没有它——于是蹄类角色能说出「我刚醒手还有点僵」，兜底素材里也有
        「手还是湿的」。这里给两处消费者提供一个统一取数口。

        v2.2.9：原来只读 `users[*]["_brief"]`，而那个键**生产环境从来没被写过**
        （state.json 里连键都不存在）——于是物种闸整条链是死代码：`_check_species`
        永远放行、`local_materials` 永远不换「蹄子」、出口改写永远不改。
        改成先问 Core 门面（`_core_brief`，和提示词那条路同一个来源，实测线上返回
        「天马」），拿不到才回退旧路径。结果按 bot 缓存 10 分钟：门面调用不算便宜，
        而物种换人设才会变。
        """
        key = str(bid or "")
        try:
            now = time.time()
        except Exception:
            now = 0.0
        cache = getattr(self, "_species_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._species_cache = cache
        hit = cache.get(key)
        if isinstance(hit, tuple) and len(hit) == 2:
            try:
                if now and float(hit[1]) and (now - float(hit[1])) < float(
                    self.SPECIES_CACHE_TTL
                ):
                    return str(hit[0] or "")
            except Exception:
                pass
        sp = ""
        try:
            brief = SocialEngine._core_brief(self, bid, "")
        except Exception:
            brief = None
        if isinstance(brief, dict):
            her = brief.get("her")
            if isinstance(her, dict):
                try:
                    sp = _brief_text(her.get("species"))
                except Exception:
                    sp = ""
        if not sp:
            # 回退：旧路径（测试桩/旧数据把 brief 挂在用户记录里）。
            try:
                users = (self.state.bot(bid).get("users") or {})
            except Exception:
                users = {}
            for u in users.values():
                if not isinstance(u, dict):
                    continue
                brief2 = u.get("_brief")
                if not isinstance(brief2, dict):
                    continue
                her2 = brief2.get("her")
                if isinstance(her2, dict):
                    try:
                        sp = _brief_text(her2.get("species"))
                    except Exception:
                        sp = ""
                    if sp:
                        break
        try:
            cache[key] = (str(sp or ""), now)
        except Exception:
            pass
        return str(sp or "")

    def _group_topic_hint(
        self, bid: str, gid: str, g: Dict[str, Any], now: float
    ) -> Tuple[str, str, List[str]]:
        """K1/S2：破冰/起话头可用的现成素材。

        v2.1.0 起返回 (素材文本, 本次采用的天气, 剔重后剩下的生活素材行)。第三项
        给 `_icebreak` 用：真发出去之后才知道该把哪一条记成「这个群用过了」。

        素材以**她自己的生活**优先（`groupflow.life_lines`：刚做完/正在做/今天想去/
        还没做完/昨晚梦到），节日其次，天气最后。天气既要由近期群友提起，也要过
        `anchors.weather_worth_telling` 的「变了 + 6 小时未说过」闸，避免无关天气成为兜底。

        天气的去重存在**群状态** `g` 里（不是用户状态）：同一个群连着破冰不该反复
        说同一句天气；发送成功后由 `_icebreak` 调 `mark_weather_told` 落账。
        返回空天气表示这次没采用天气（或者压根没天气）。
        """
        # P2-12：on 模式改由门面 brief 提供自身状态（群通道同样不读 state.json）。
        body = SocialEngine._body_state(self, bid) or {}
        if not isinstance(body, dict):
            body = {}
        life = groupflow.life_lines(body, now)
        # v2.1.0：她的生活只有一份，群有好几个。_run_group_topics 每轮只挑一个群，
        # 于是同一件事会在一小时里挨个群播一遍——线上 11-06 16:40，五个群分别收到
        # 「刚睡醒/端着牛奶挪到客厅/蹄子揣着热水杯窝沙发上」这一套。文本级去重（比
        # 措辞）抓不住「换个说法的同一件事」，所以在**素材**这一层再拦一道：刚给别的
        # 群用过的行剔掉，剔完一件不剩就这次不发（起话头宁可空着，不拿剩余素材硬编）。
        dedup_hours = float(getattr(self.cfg, "group_topic_dedup_hours", 0.0) or 0.0)
        if dedup_hours > 0 and life:
            # v2.2.7 / issue #2：**同群**也算用过了。旧判据 `life_used_elsewhere`
            # 只认「别的群」，于是「旧票据」在同一个群 15:22 说了两遍、15:45 又说
            # 两遍——同群重复全部放行。同一个群里同一件事六小时内说第二遍就是复读。
            kept = [
                line for line in life
                if not self.state.life_used_elsewhere(
                    bid, line, gid, now, hours=dedup_hours, same_group=True
                )
            ]
            if len(kept) != len(life):
                self.log(
                    f"群 {gid} 素材去重：{len(life)} 条里剔掉 "
                    f"{len(life) - len(kept)} 条近期已经用过的"
                )
            life = kept
        holiday = str(body.get("holiday") or "").strip()
        raw_weather = body.get("weather")
        if isinstance(raw_weather, dict):
            weather = str(raw_weather.get("env") or raw_weather.get("weather") or "").strip()
        else:
            weather = str(raw_weather or "").strip()
        weather_used = ""
        if weather and conversation_quality.has_recent_weather_mention(
            g.get("samples") or [], now, group=True
        ):
            # 近期群友确实提过天气后，再应用变化/去重闸并保留完整原句。
            worth = anchors.weather_worth_telling(
                g, {"weather": {"env": weather}}, now
            )
            if worth:
                weather_used = weather
        if (
            bool(getattr(self.cfg, "local_materials_enabled", True))
            and not life and not holiday and not weather_used
        ):
            # v2.2.61：本地硬编码生活场景默认开——这些句子会被当成「她今天的事」。
            # 开关打开且没有 Core（或 Core 还没给出任何东西）时，节日和天气同样是空的：
            # 原来这里直接返回空串，起话头一句话都起不来。用时间本身兜底。
            #
            # v2.2.7 / issue #2：兜底素材**也要过一遍去重**。旧实现完全绕开
            # `life_used` 账本，于是 Core 素材被剔空之后，本地硬编码那几句就会一轮
            # 接一轮地重复——用户看到的「阴天/毛潮 6 次」就是这么来的。
            life = groupflow.local_materials(now, species=_species_safe(self, bid))
            if dedup_hours > 0 and life:
                _kept_local = [
                    line for line in life
                    if not self.state.life_used_elsewhere(
                        bid, line, gid, now, hours=dedup_hours, same_group=True
                    )
                ]
                if len(_kept_local) != len(life):
                    self.log(
                        f"群 {gid} 兜底素材去重：{len(life)} 条里剔掉 "
                        f"{len(life) - len(_kept_local)} 条这个群刚讲过的"
                    )
                life = _kept_local
            if life:
                self.log(f"群 {gid} 没有 Core 素材，改用本地兜底素材")
        return (
            groupflow.topic_materials(
                life=life, holiday=holiday, weather=weather_used
            ),
            weather_used,
            list(life),
        )

    async def _run_icebreaks(self, bots: List[str], now: float) -> None:
        """每个角色一轮最多给一个冷得最久的群破冰（别一口气把好几个群都点一遍）。

        每个角色包在自己的 try 里（与 `try_once` 的 per-bot 隔离同一套写法）：
        一个坏群条目、一条脏群记录抛出来，只该让这个角色这一轮不破冰，
        不该掀翻整轮心跳——异常逃到 `run()` 会触发崩溃退避（30s→30min），
        而且每轮复发，表现就是**所有角色一起永久安静**。
        """
        if not _group_gate(self):
            return
        for bid in bots:
            try:
                _picker = getattr(self, "_group_silence_followup_pick", None)
                followups = _picker(bid, now) if callable(_picker) else []
                if followups:
                    followups.sort(
                        key=lambda item: _num(item[1].get("silence_followup_reply_at", 0))
                    )
                    gid, g = followups[0]
                    await self._icebreak(bid, gid, g, now, mode="silence_followup")
                    continue
                due = self._icebreak_pick(bid, now)
                if not due:
                    continue
                # v2.2.0：按「最久没被尝试过」优先，其次才按冷场时长。只看 last_seen
                # 时，失败过的那一个群永远排第一，别的冷群永远轮不上（饿死）。
                due.sort(
                    key=lambda item: (
                        _num(item[1].get("icebreak_try_at", 0) or 0),
                        _num(item[1].get("last_seen", 0) or 0),
                    )
                )
                gid, g = due[0]
                await self._icebreak(bid, gid, g, now)
            except Exception as e:
                if throttle.allow(f"icebreak.round.{bid}"):
                    logger.warning(
                        f"[autonomous_social][{bid}] 本轮破冰出错，这个角色这轮不破冰"
                        f"（其它角色照常）：{e}" + throttle.summary(f"icebreak.round.{bid}")
                    )

    def _candidate_sort_key(self, item: Tuple[Any, ...]) -> Tuple[int, float, float, float]:
        """本轮候选的排序键：特别关心 → 关系档 → 最久没联系 → 念头（v2.1.2）。

        item 是 (bid, uid, u, urge, 由头)。四段各有理由，见调用点那段长注释：
        置顶只决定**谁先拿本轮名额**，各人的间隔/日上限/小时配额照旧生效。
        """
        try:
            first = 0 if SocialEngine._special_care_now(self, item[1], item[2], bid=item[0]) else 1
        except Exception:
            first = 1
        u = item[2] if isinstance(item[2], dict) else {}
        # 关系档与念头都可能被手改坏（affection 为 null、urge 写成中文）。排序键
        # 抛异常会作废**整轮候选**：一个脏字段就让这一轮一条都发不出去。
        try:
            bucket = self._relation_bucket(u)
        except Exception:
            bucket = 0
        try:
            urge = float(item[3])
        except (TypeError, ValueError):
            urge = 0.0
        if not math.isfinite(urge):
            urge = 0.0
        return (first, -bucket, _num(u.get("last_sent", 0) or 0), -urge)

    def _group_daily_exhausted(self, bid: str, today: str) -> bool:
        """v2.1.2：这个角色今天在群里说话的总数是否已经用满。

        「每群每天几条」这套账在群多的时候会失控：59 个群 × 破冰 2 条 = 一天 118 条，
        而主人只看到满屏群消息、私聊一条没有。上限记在角色上（见
        `state.note_group_send`），破冰 / 起话头 / 心流三个入口都先查这一道。
        """
        try:
            cap = int(getattr(self.cfg, "group_daily_total_cap", 0) or 0)
        except (TypeError, ValueError):
            cap = 0
        if cap <= 0:
            return False
        try:
            used = int(self.state.group_send_count(bid, today))
            _rfn = getattr(self.state, "group_reply_count", None)
            _replied = int(_rfn(bid, today)) if callable(_rfn) else 0
        except Exception:
            return False
        if used < cap:
            return False
        if throttle.allow(f"groupcap.{bid}.{today}"):
            logger.info(
                f"[autonomous_social][{bid}] 今天群聊已经说了 {used} 条（上限 {cap}，"
                f"其中接群友的话 {_replied} 条），"
                "剩下的时间只回话、不再主动开口" + throttle.summary(f"groupcap.{bid}.{today}")
            )
        return True

    def _group_silence_followup_pick(
        self, bid: str, now: float
    ) -> List[Tuple[str, Dict[str, Any]]]:
        if not self.cfg.group_silence_followup_enabled:
            return []
        dt = self._moment_of(bid, now)
        is_quiet, asleep = _person_flow_state(self, bid, now)
        today = dt.strftime("%Y-%m-%d")
        if self._group_daily_exhausted(bid, today):
            return []
        delay = self.cfg.group_silence_followup_after_minutes
        out: List[Tuple[str, Dict[str, Any]]] = []
        for gid, group in self.state.groups(bid).items():
            if not isinstance(group, dict) or not group.get("umo"):
                continue
            if _num(group.get("blocked_until", 0) or 0) > now:
                continue
            if _platform_skipped(str(group.get("umo") or "")):
                continue
            if groupflow.silence_followup_due(
                group, now, delay, is_quiet=is_quiet, asleep=asleep
            ):
                out.append((gid, group))
        return out

    def _icebreak_pick(self, bid: str, now: float) -> List[Tuple[str, Dict[str, Any]]]:
        """这个角色名下，哪些群冷场到该破冰了。返回 [(gid, g)]。"""
        if not self.cfg.group_icebreak_enabled:
            return []
        dt = self._moment_of(bid, now)
        # 安静时段与「她是不是在睡」都走人物侧那道闸（与私聊/心流同一个口径，见
        # `_flow_person_state`）。原来这里只查 quiet，漏了 asleep：深夜群里有人说话，
        # 她照样去破冰——而「别在人家睡着时把人叫醒闲聊」正是这道闸要挡的事。
        is_quiet, asleep = _person_flow_state(self, bid, now)
        today = dt.strftime("%Y-%m-%d")
        if self._group_daily_exhausted(bid, today):
            return []
        out: List[Tuple[str, Dict[str, Any]]] = []
        for gid, g in self.state.groups(bid).items():
            # 群条目可能是 null/非 dict（手改、旧版残留、外部工具写入）：
            # 直接 `g.get()` 会让整个角色这一轮破冰报废，跳过这一个就好。
            if not isinstance(g, dict) or not g.get("umo"):
                continue
            if groupflow.icebreak_due(
                g, now,
                idle_hours=self.cfg.group_idle_hours,
                daily_cap=self.cfg.icebreak_daily_cap,
                stale_days=self.cfg.group_stale_days,
                today=today,
                is_quiet=is_quiet,
                asleep=asleep,
            ):
                out.append((gid, g))
        return out

    async def _run_group_topics(self, bots: List[str], now: float) -> None:
        """G1：每个角色一轮最多在一个群里主动起个话头（不只在冷场时）。

        与 `_run_icebreaks` 同样按角色隔离：这条 await 在 `try_once` 末尾，
        异常逃出去就是整轮丢失 + 崩溃退避，而且每轮复发。
        """
        if not _group_gate(self):
            return
        for bid in bots:
            try:
                due = self._group_topic_pick(bid, now)
                if not due:
                    continue
                # v2.2.0：同上——先按「最久没被尝试过」，其次按她自己多久没在群里开口。
                due.sort(
                    key=lambda item: (
                        _num(item[1].get("topic_try_at", 0) or 0),
                        _num(item[1].get("last_bot_spoke", 0) or 0),
                    )
                )
                gid, g = due[0]
                await self._icebreak(bid, gid, g, now, mode="topic")
            except Exception as e:
                if throttle.allow(f"grouptopic.round.{bid}"):
                    logger.warning(
                        f"[autonomous_social][{bid}] 本轮起话头出错，这个角色这轮不开口"
                        f"（其它角色照常）：{e}" + throttle.summary(f"grouptopic.round.{bid}")
                    )

    def _group_topic_pick(self, bid: str, now: float) -> List[Tuple[str, Dict[str, Any]]]:
        """这个角色名下，哪些群该由她主动起个话头。返回 [(gid, g)]。"""
        if not self.cfg.group_topic_enabled:
            return []
        dt = self._moment_of(bid, now)
        # 同上：起话头也要看她是不是在睡，不然半夜群里冒一句「今天怎么样」。
        is_quiet, asleep = _person_flow_state(self, bid, now)
        today = dt.strftime("%Y-%m-%d")
        if self._group_daily_exhausted(bid, today):
            return []
        out: List[Tuple[str, Dict[str, Any]]] = []
        for gid, g in self.state.groups(bid).items():
            # 同上：坏群条目只跳过它自己，别让整个角色这一轮起不了话头。
            if not isinstance(g, dict) or not g.get("umo"):
                continue
            if groupflow.group_topic_due(
                g, now,
                gap_hours=self.cfg.group_topic_gap_hours,
                daily_cap=self.cfg.group_topic_daily_cap,
                stale_days=self.cfg.group_stale_days,
                today=today,
                is_quiet=is_quiet,
                asleep=asleep,
                live_minutes=float(getattr(self.cfg, "recent_talk_minutes", 0.0) or 0.0),
                flow_on=bool(getattr(self.cfg, "group_flow_enabled", True)),
            ):
                out.append((gid, g))
        return out

    def _group_proactive_gap_block(self, now: float, bid: str) -> str:
        """v3.0.2：同一个角色跨群主动开口的最小间隔（0 = 不限制）。

        群聊原来借用私聊面的 global_proactive_gap_seconds，于是「刚跟人私聊过」
        也会把群里的话压下去；而用户要的防刷屏其实已经有 group_cross_bot_gap、
        心流窗口和 group_daily_total_cap 三道，错峰默认给 0 不再挡群聊。
        """
        try:
            gap = int(getattr(self.cfg, "group_proactive_gap_seconds", 0) or 0)
        except (TypeError, ValueError):
            gap = 0
        if gap <= 0:
            return ""
        try:
            last = float(self.state.last_group_proactive(bid) or 0.0)
        except Exception:
            last = 0.0
        if last > 0 and 0.0 <= now - last < gap:
            return (
                f"这个角色 {int(now - last)} 秒前刚在群里说过话"
                f"（group_proactive_gap_seconds={gap}）"
            )
        return ""

    async def _group_binding_block(self, bid: str, gid: str) -> str:
        """v3.0.2：这个群是不是绑给了本角色。空串 = 可以主动。

        group_targets 为空时保持旧行为（任何角色都能在群里主动）。配置了绑定
        就只放行命中的角色；同一群被多条规则命中（冲突）时谁都不发——宁可这
        次安静，也不要两个角色同时以为「这个群是我的」。
        """
        targets = getattr(self.cfg, "group_targets", None)
        if not targets:
            return ""
        umo = ""
        try:
            umo = str(self.state.group(bid, gid).get("umo", "") or "")
        except Exception:
            umo = ""
        persona_id = ""
        try:
            persona_id = str(
                await resolve_persona_id(self.context, umo, self.cfg) or ""
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 群 {gid} 解析 persona 失败: {exc}")
        route = identity.group_route(
            targets,
            bid=bid,
            persona_id=persona_id,
            instance=identity.session_instance(umo),
            gid=str(gid or ""),
        )
        if route == "owner":
            return ""
        if route == "conflict":
            return f"群 {gid} 的角色绑定冲突（多条 group_targets 命中同一个群），为避免猜错不发"
        if route == "other":
            return f"群 {gid} 绑定给了别的角色，本角色在群里只回话不主动"
        return f"群 {gid} 不在 group_targets 里，本角色在群里只回话不主动"

    async def _group_flow_gate_block(
        self, bid: str, gid: str, now: float, *, include_binding: bool = True
    ) -> bool:
        """v3.0.3：心流接话的四道群闸，被拦返回 True。

        3.0.2 只把闸加在破冰/起话头（`_icebreak`）上，有人说话时的心流插话一条
        都不经过：未绑定的角色照样插嘴、两个角色能同一秒接话、被隔离的群照发、
        群日上限被顶破。这里补齐，并且与破冰共用一套记账（`_group_gate_block`
        → `_gate_counts` 里的 group.flow_* 与群记录 last_block），状态页因此能
        看见「心流被拦」。

        只管主动插话：被 @、被叫到、正常回话走主链路，`_observe_group` 里带 @
        的消息根本不进心流，所以这里加闸不会挡住正常回复。

        跨角色跨群错峰（group_proactive_gap_seconds）**不**管心流——那是「别到处
        冷不丁开口」的语义；接话节奏由 flow_min_gap / 心流窗口和同群错峰
        （group_cross_bot_gap_seconds）负责。
        """
        if include_binding:
            why = ""
            try:
                why = await SocialEngine._group_binding_block(self, bid, gid)
            except Exception as exc:
                logger.debug(f"[autonomous_social] 群 {gid} 心流绑定判定失败: {exc}")
                why = ""
            if why:
                _group_gate_block(
                    self, "group_flow_binding", why,
                    bid=bid, gid=gid, mode="flow", now=now,
                )
                return True
        # 隔离（被踢 / 群不存在 / 发送失败退避）：破冰在发送前查过，心流原来不查。
        try:
            blocked = bool(self.state.is_group_blocked(bid, gid, now))
            _reason = str(self.state.group(bid, gid).get("blocked_reason") or "")
        except Exception:
            blocked, _reason = False, ""
        if blocked:
            _group_gate_block(
                self, "group_flow_isolated",
                "这个群在冷却：" + (_reason or "发送失败退避"),
                bid=bid, gid=gid, mode="flow", now=now,
            )
            return True
        # 同群其它角色刚说过话：两个「人」前后脚接同一句，读起来最假。
        try:
            _gap = float(getattr(self.cfg, "group_cross_bot_gap_seconds", 0) or 0)
        except (TypeError, ValueError):
            _gap = 0.0
        try:
            _other = float(self.state.group_other_bot_spoke(bid, gid) or 0.0)
        except Exception:
            _other = 0.0
        if _gap > 0 and _other > 0 and 0 <= now - _other < _gap:
            _group_gate_block(
                self, "group_flow_cross_bot_gap",
                f"另一个角色 {int(now - _other)} 秒前刚在这个群说过话"
                f"（group_cross_bot_gap_seconds={int(_gap)}）",
                bid=bid, gid=gid, mode="flow", now=now,
            )
            return True
        # 群聊每日总量：**先查再发**，真发出去之后才由 note_group_send 记账。
        try:
            _today = self._moment_of(bid, now).strftime("%Y-%m-%d")
            _cap = int(getattr(self.cfg, "group_daily_total_cap", 0) or 0)
            _used = int(self.state.group_send_count(bid, _today) or 0)
        except Exception:
            _cap, _used = 0, 0
        if _cap > 0 and _used >= _cap:
            _group_gate_block(
                self, "group_flow_quota",
                f"这个角色今天在群里已经说了 {_used} 条，"
                f"到 group_daily_total_cap={_cap} 了",
                bid=bid, gid=gid, mode="flow", now=now, used=_used, cap=_cap,
            )
            return True
        return False

    async def trigger_group_once(
        self, bid: str, gid: str, *, mode: str = "icebreak"
    ) -> str:
        """v3.0.2：手动让指定群立刻走一次**真实**主动（所有闸门照旧）。

        与私聊的 /触发社交 同口径：绕过的是「等不等得到时机」，不是证据、验收、
        去重、绑定、错峰这些闸门；也不伪造用户消息、不往会话里插话。返回一句
        人话，发不出去时说明是哪一道闸拦的。

        v3.0.3：mode 只收 icebreak（破冰）/ topic（起话头）。心流接话是「顺着
        别人刚说的话接」，没有真实新消息就没有可接的内容——手动触发它只能伪造
        一条用户消息，那是这个插件明确不做的事。要看心流被什么挡住，用
        /群闸自检 <群号>（只读，不发送）。
        """
        mode = str(mode or "").strip().lower()
        if mode in {"", "auto", "icebreak"}:
            mode = "icebreak"
        elif mode != "topic":
            return (
                f"不认得的模式「{mode}」。手动触发只支持 icebreak（破冰）或 "
                "topic（起话头）；心流接话不手动触发（要真有人说话才有可接的"
                "内容，伪造用户消息这事不做），想看它被哪道闸挡住，用 "
                "/群闸自检 <群号>。"
            )
        if not _group_gate(self):
            return "群聊主动总开关关着（allow_group_chat=false），先打开再触发。"
        try:
            g = self.state.group(bid, gid)
        except Exception as exc:
            return f"读取群状态失败: {exc}"
        if not str(g.get("umo", "") or ""):
            return (
                f"我还没在群 {gid} 见过有人说话，不知道往哪发。"
                "先让群里有人说一句，或核对群号是否正确。"
            )
        now = self._time()
        try:
            if self.state.is_group_blocked(bid, gid, now):
                return (
                    "这个群还在冷却："
                    + str(g.get("blocked_reason") or "发送失败退避")
                )
        except Exception:
            pass
        day = self._moment_of(bid, now).strftime("%Y-%m-%d")
        try:
            used = int(self.state.group_send_count(bid, day) or 0)
            cap = int(getattr(self.cfg, "group_daily_total_cap", 0) or 0)
            if cap > 0 and used >= cap:
                return (
                    f"这个角色今天在群里已经主动说了 {used} 条，"
                    f"到 group_daily_total_cap={cap} 了，明天再说。"
                )
        except Exception:
            pass
        # 清掉上一条拦截记录，免得把旧原因当成本次结果汇报。
        try:
            g.pop("last_block", None)
        except Exception:
            pass
        try:
            ok = await self._icebreak(bid, gid, g, now, mode=mode)
        except Exception as exc:
            logger.warning(f"[autonomous_social][{bid}] 手动触发群 {gid} 失败: {exc}")
            return f"触发失败: {exc}"
        if ok:
            _what = "破冰" if mode == "icebreak" else "起话头"
            return f"已在本群按真实主动链路发出{_what}（群 {gid}）。"
        row: Dict[str, Any] = {}
        try:
            row = self.state.last_group_block(bid, gid) or {}
        except Exception:
            row = {}
        why = str(row.get("text") or "") or "这次没发出去（原因没记下来，看日志）"
        code = str(row.get("code") or "")
        return f"没发出去：{why}" + (f"（{code}）" if code else "")

    async def group_gate_selfcheck(self, bid: str, gid: str) -> str:
        """v3.0.3：只读报出这个群每道闸的现状（不发送、不记账、不建记录）。

        心流「有人说话却没接」时，第一件事是分清被闸挡了还是本来就没到时机，
        而群状态页只留最近一条拦截，被覆盖后就成哑巴。这里逐道查一遍并给结论。
        全部只读：不调 state.group()（它会顺手建一条群记录）、不写 last_block、
        不动闸门计数。
        """
        now = self._time()
        try:
            label = str(self._bot_label(bid) or bid)
        except Exception:
            label = bid
        lines = [f"【群闸自检】{label}（{bid}）→ 群 {gid}"]
        _blocks: List[str] = []
        try:
            _on = bool(self._group_allowed())
        except Exception:
            _on = True
        lines.append(
            f"- 群聊总开关：{'开' if _on else '关（allow_group_chat=false，群侧全停）'}"
        )
        _flow_on = bool(getattr(self.cfg, "group_flow_enabled", False))
        _ice_on = bool(getattr(self.cfg, "group_icebreak_enabled", False))
        lines.append(f"- 有人说话时接话（心流）：{'开' if _flow_on else '关'}")
        lines.append(f"- 冷场主动开口（破冰/起话头）：{'开' if _ice_on else '关'}")
        # v3.0.5：说清「机制 2」。AstrBot 自己也有群主动，两边是两套触发器，
        # 这边不拦那边，也不替它解释；不然用户会以为另一条消息是本插件漏发。
        lines.append(
            "- 提醒：AstrBot 自带的群主动（机制 2）与本插件的破冰/心流是两套触发器，"
            "都可能在群里开口；这里只解释本插件的闸。"
        )
        try:
            _groups = ((self.state.data.get("bots") or {}).get(bid, {}) or {}).get("groups") or {}
            g = _groups.get(gid) if isinstance(_groups, dict) else None
        except Exception:
            g = None
        if not isinstance(g, dict):
            g = {}
        if not str(g.get("umo", "") or ""):
            lines.append("⚠ 这个群还没有记录：群里有人说话后才会出现在状态里。")
            lines.append("结论：先让群里有人说一句（或核对群号）。")
            return "\n".join(lines)
        umo = str(g.get("umo", "") or "")
        lines.append(f"- 群号：已知（{umo}）")
        _targets = getattr(self.cfg, "group_targets", None)
        if _targets:
            _pid = ""
            try:
                _pid = str(await resolve_persona_id(self.context, umo, self.cfg) or "")
            except Exception as exc:
                logger.debug(f"[autonomous_social] 群闸自检解析 persona 失败: {exc}")
            try:
                _route = identity.group_route(
                    _targets, bid=bid, persona_id=_pid,
                    instance=identity.session_instance(umo), gid=str(gid or ""),
                )
            except Exception:
                _route = "unbound"
            if _route == "owner":
                lines.append(f"- 角色绑定：命中（persona={_pid or '未解析'}）")
            else:
                _txt = {
                    "conflict": "多条 group_targets 命中同一个群，本角色不发",
                    "other": "这个群绑给了别的角色，本角色只回话不主动",
                }.get(_route, "本角色不在 group_targets 的这份群里，只回话不主动")
                lines.append(f"- 角色绑定：❌ 会拦 —— {_txt}（persona={_pid or '未解析'}）")
                _blocks.append("角色绑定")
        else:
            lines.append("- 角色绑定：未配置（任何角色都能在这个群主动）")
        # v3.0.5：把命中的规则原文念出来——「命中」两个字不能证明是凭哪条命中。
        _rules: tuple = ()
        if _targets:
            try:
                _rules = identity.describe_group_targets_for(_targets, gid)
            except Exception:
                _rules = ()
        if _rules:
            _more = f"（另有 {len(_rules) - 4} 条）" if len(_rules) > 4 else ""
            lines.append("- 命中的规则：" + "；".join(_rules[:4]) + _more)
        _blk_until = _num(g.get("blocked_until", 0) or 0)
        if _blk_until > now:
            lines.append(
                f"- 群隔离：❌ 冷却中，还剩 {int(_blk_until - now)} 秒"
                f"（{str(g.get('blocked_reason') or '发送失败退避')}）"
            )
            _blocks.append("群隔离")
        else:
            lines.append("- 群隔离：没有")
        _day = self._moment_of(bid, now).strftime("%Y-%m-%d")
        try:
            _botrow = (self.state.data.get("bots") or {}).get(bid, {}) or {}
            _used = (
                int(_botrow.get("group_send_count_day", 0) or 0)
                if str(_botrow.get("group_send_day", "") or "") == _day
                else 0
            )
            _cap = int(getattr(self.cfg, "group_daily_total_cap", 0) or 0)
        except Exception:
            _used, _cap = 0, 0
        if _cap > 0 and _used >= _cap:
            lines.append(f"- 群日上限：❌ 今天已说 {_used}/{_cap} 条，明天才恢复")
            _blocks.append("群日上限")
        elif _cap > 0:
            lines.append(f"- 群日上限：{_used}/{_cap}")
        else:
            lines.append(f"- 群日上限：今天已说 {_used} 条（不限）")
        try:
            _xgap = float(getattr(self.cfg, "group_cross_bot_gap_seconds", 0) or 0)
            _other = float(self.state.group_other_bot_spoke(bid, gid) or 0.0)
        except Exception:
            _xgap, _other = 0.0, 0.0
        if _xgap > 0 and _other > 0 and 0 <= now - _other < _xgap:
            lines.append(
                f"- 同群错峰：❌ 另一个角色 {int(now - _other)} 秒前刚说过话"
                f"（要求间隔 {int(_xgap)} 秒；心流也受这条限制）"
            )
            _blocks.append("同群错峰")
        else:
            lines.append(f"- 同群错峰：没有（要求间隔 {int(_xgap)} 秒）")
        _open_until = _num(g.get("flow_open_until", 0) or 0)
        if _open_until > now:
            lines.append(f"- 心流窗口：开着，还剩 {int(_open_until - now)} 秒")
        else:
            lines.append("- 心流窗口：没开（群里刚有人说话、或她自己刚说过才会开）")
        try:
            _ggap = float(getattr(self.cfg, "group_proactive_gap_seconds", 0) or 0)
            _last_any = float(self.state.last_any_bot_group_proactive() or 0.0)
        except Exception:
            _ggap, _last_any = 0.0, 0.0
        if _ggap > 0 and _last_any > 0 and 0 <= now - _last_any < _ggap:
            _who = ""
            try:
                _snd = self.state.last_any_bot_group_proactive_sender()
                _sgid = str(_snd.get("gid") or "")
                _who = f"（群 {_sgid}）" if _sgid else ""
            except Exception:
                _who = ""
            lines.append(
                f"- 跨群主动间隔：{int(now - _last_any)} 秒前有人在群里开过口{_who}，"
                f"还要等 {int(_ggap - (now - _last_any))} 秒破冰才放行"
                "（只管破冰/起话头，不管心流）"
            )
            _blocks.append("跨群主动间隔（仅破冰）")
        else:
            lines.append(f"- 跨群主动间隔：没有（要求 {int(_ggap)} 秒；只管破冰/起话头）")
        for _key, _name in (("last_flow_block", "心流"), ("last_block", "任何路径")):
            _row = g.get(_key)
            if not isinstance(_row, dict):
                continue
            _txt = str(_row.get("text") or "").strip()
            if not _txt:
                continue
            _at = _num(_row.get("at", 0) or 0)
            _ago = ""
            if _at > 0 and now >= _at:
                _sec = now - _at
                _ago = f"{int(_sec / 60)} 分钟前" if _sec < 3600 else f"{_sec / 3600.0:.1f} 小时前"
            lines.append(
                f"- 最近一次{_name}被拦（{_ago}）："
                f"{str(_row.get('code') or '')} {_txt[:60]}"
            )
        _hard = [b for b in _blocks if b != "跨群主动间隔（仅破冰）"]
        if not _on:
            lines.append("结论：群聊总开关关着，三道入口都不工作。")
        elif _hard:
            lines.append("结论：这个群现在发不出去 —— 被 " + "、".join(_hard) + " 挡住。")
        elif _blocks:
            lines.append(
                "结论：心流不受影响；破冰/起话头被 " + "、".join(_blocks) + " 暂时压着。"
            )
        else:
            lines.append("结论：所有闸都通过；没动静是时机没到或模型没选接，不是被挡。")
        lines.append("（只读自检：没有发送、没有记账、没有新建群记录）")

        return "\n".join(lines)

    def memory_selfcheck(self, bid: str, uid: str = "") -> str:
        """v3.0.5：只读体检记忆链路——开关、对端面板、直连桥、作用域、最近实测。

        真机上的「装了但没接上」至少有三种：ASC 自己关了、对端桥没开、对端开了
        但能力/作用域不匹配。状态页只有一行，分不出是哪一种，这里逐项摊开。
        全程只读：一次写回都不发（写能力只查签名与对端开关），也不触发模型。
        """
        try:
            label = str(self._bot_label(bid) or bid)
        except Exception:
            label = bid
        enabled = bool(getattr(self.cfg, "memory_bridge_enabled", False))
        tools_on = bool(getattr(self.cfg, "memory_tools_enabled", False))
        lines = [f"【记忆联动自检】{label}（{bid}）"]
        lines.append(
            f"- ASC 开关：memory_bridge_enabled={'开' if enabled else '关'}、"
            f"memory_tools_enabled={'开' if tools_on else '关'}"
        )

        def _mask(value: str) -> str:
            value = str(value or "")
            return value[:3] + "***" + value[-2:] if len(value) > 6 else value

        # 作用域：给一个具体对象才算得出「这次读写落到哪」。
        target = str(uid or "").strip()
        row: Optional[Dict[str, Any]] = None
        if target:
            try:
                found = self.state.find_user(bid, target)
            except Exception:
                found = None
            row = found if isinstance(found, dict) else None
            if row is None:
                lines.append(f"- 对象 {_mask(target)}：本地没有这个人的记录（读不到作用域）")
        else:
            try:
                for _b, _p, _u, _r in self.state.iter_users(bid=bid):
                    if str(_u or ""):
                        target, row = str(_u), _r
                        break
            except Exception:
                pass
            if not target:
                lines.append("- 作用域：这个账号还没有私聊记录，解析不出可探的作用域")
        if target:
            umo = str((row or {}).get("umo", "") or "")
            scope = None
            if umo:
                try:
                    scope = SocialEngine._memory_scope(self, bid, umo, target)
                except Exception:
                    scope = None
            if scope is None:
                why = (
                    "占位账号不能主动发送"
                    if not identity.usable_account(bid)
                    else "没有可用的会话实例（UMO 缺失或形状不对）"
                )
                lines.append(f"- 作用域（对象 {_mask(target)}）：不可用 —— {why}")
            else:
                lines.append(
                    f"- 作用域（对象 {_mask(target)}）：私聊可解析"
                    f"（platform={scope.platform}，session 用完整 UMO，不外显）"
                )
        lines.append("- 群聊：只读不写（ASC 只对私聊用精确作用域写回，群里不写记忆）")

        # 对端面板：读不到就说读不到，不替对端猜。
        labels = (
            ("private_companion_bridge.enabled", "桥接开关"),
            ("private_companion_bridge.accept_external_records", "接受外部记录"),
            ("private_companion_bridge.enable_p5_b1_bridge_gate", "P5 读门禁"),
            ("memory_injection.enabled", "自动注入"),
            ("scope_control.private_recall_enabled", "私聊回忆"),
        )
        panel: Dict[str, Any] = {}
        try:
            panel = memory_bridge.panel_switches(self.context) or {}
        except Exception as exc:
            logger.debug(f"[autonomous_social] 读对端面板开关失败: {exc}")
            panel = {}
        if panel:
            parts = []
            for key, name in labels:
                value = panel.get(key)
                parts.append(
                    f"{name}={'开' if value is True else '关' if value is False else '读不到'}"
                )
            lines.append("- 对端面板：" + "、".join(parts))
        else:
            lines.append("- 对端面板：读不到（没发现 Companion，或它没暴露配置）")

        states = {
            "available": "可用", "missing": "注册表里没发现插件",
            "inactive": "插件未激活", "disabled": "对端关闭了桥接",
            "incompatible": "接口不兼容", "unavailable": "暂不可用（可能在重载）",
            "no_registry": "宿主没有插件注册表接口", "registry_error": "注册表读取失败",
        }
        snap: Dict[str, Any] = {}
        try:
            snap = memory_bridge.scoped_snapshot(self.context) or {}
        except Exception as exc:
            logger.debug(f"[autonomous_social] 读直连桥快照失败: {exc}")
            snap = {}
        if snap:
            state = str(snap.get("state") or "")
            detail = str(snap.get("detail") or "")
            version = str(snap.get("version") or "")
            lines.append(
                "- 直连桥：" + states.get(state, state or "未解析")
                + (f"（{detail}）" if detail else "")
                + (f"，版本 {version}" if version else "")
            )

        body = ""
        detail_fn = getattr(memory_bridge, "memory_status_text", None)
        if callable(detail_fn):
            try:
                body = str(
                    detail_fn(self.context, enabled=enabled, tools_enabled=tools_on) or ""
                ).strip()
            except Exception as exc:
                logger.debug(f"[autonomous_social] 记忆逐项诊断失败: {exc}")
                body = ""
        if body:
            lines.append("—— 桥接逐项 ——")
            lines.extend("  " + ln for ln in body.splitlines())

        if not enabled:
            lines.append(
                "结论：ASC 自己关着记忆桥（memory_bridge_enabled=false），"
                "先打开它；关着时读不到也不写回。"
            )
        elif str(snap.get("state") or "") != "available":
            lines.append(
                "结论：桥没接上（原因见上）；照「怎么接上」那行改完重载，"
                "再回来看到「直连桥：可用」才算通。"
            )
        elif panel.get("private_companion_bridge.accept_external_records") is False:
            lines.append(
                "结论：读能通，但写回被对端关掉（accept_external_records=false）；"
                "主动消息不会进记忆。"
            )
        else:
            lines.append(
                "结论：读链路已连通；写要看真发一条主动后的「最近写=accepted」，"
                "本自检不写，所以这里永远显示未调用。"
            )
        lines.append(
            "（对端日志里若出现 provider 注册重试 no_registry，那是它对内的注册表，"
            "与这条直连桥是两回事；验收看「/自主社交状态」是否显示 ✅ 已连接）"
        )
        lines.append("（只读自检：没有真的写入、没有触发模型、没有记账）")
        return "\n".join(lines)

    def config_selfcheck(self, bid: str) -> str:
        """v3.0.5：只读把「谁在发、谁被拦」摊开——特别关心、群绑定、模型严格模式。

        这几项各自都有一票否决权，却分散在三个面板里；出问题时用户只知道
        「没动静」。这里按当前角色算一遍，每条给结论，不让他自己拼。
        """
        try:
            label = str(self._bot_label(bid) or bid)
        except Exception:
            label = bid
        cfg = self.cfg
        lines = [f"【配置自检】{label}（{bid}）"]

        def _mask(value: Any) -> str:
            value = str(value or "")
            return value[:3] + "***" + value[-2:] if len(value) > 6 else value

        lines.append("一、特别关心（私聊里谁优先）")
        care_on = bool(getattr(cfg, "special_care_enabled", True))
        lines.append(
            "- special_care_enabled："
            + ("开" if care_on else "关（定向规则与旧名单全不生效）")
        )
        raw_targets = getattr(cfg, "special_care_targets", None)
        rules: tuple = ()
        try:
            rules = identity.describe_care_targets(raw_targets) if raw_targets else ()
        except Exception:
            rules = ()
        if rules:
            lines.append(f"- 定向规则 special_care_targets：{len(rules)} 条")
            for text in rules[:8]:
                lines.append("  · " + text)
            if len(rules) > 8:
                lines.append(f"  · 另有 {len(rules) - 8} 条")
        else:
            lines.append(
                "- 定向规则 special_care_targets：未配置"
                "（任何角色都可能把这个人当特别关心）"
            )

        hits: List[tuple] = []
        others: List[str] = []
        conflicts: List[str] = []
        known = 0
        try:
            for _b, _p, _u, _r in self.state.iter_users(bid=bid):
                if not str(_u or ""):
                    continue
                known += 1
                route = SocialEngine._care_route(self, bid, _u, _r)
                if route == "owner":
                    hits.append((str(_u), _r))
                elif route == "conflict":
                    conflicts.append(str(_u))
                elif route == "other":
                    others.append(str(_u))
        except Exception as exc:
            logger.debug(f"[autonomous_social] 配置自检算特别关心失败: {exc}")
        if rules:
            if known <= 0:
                lines.append(
                    "- 命中：还没有已知的对话对象（有人私聊过之后才会算）"
                )
            else:
                lines.append(f"- 命中：{len(hits)} 个对象归本角色优先")
            for _u, _r in hits[:5]:
                _name = str((_r or {}).get("name") or "").strip()
                lines.append(
                    f"  · {_name or '（无称谓）'}（{_mask(_u)}）→ 本角色会优先开口"
                )
            if others:
                lines.append(f"- 交给别的角色：{len(others)} 个（本角色不管）")
            if conflicts:
                lines.append(
                    f"- ⚠ 冲突：{len(conflicts)} 个（同一对象被多条规则指向，谁都不发）："
                    + "、".join(_mask(x) for x in conflicts[:5])
                )
            if not hits and not conflicts and known > 0:
                lines.append(
                    "- ⚠ 一条都没命中：本角色不会因为定向规则优先，"
                    "核对规则里写的是不是这个角色/实例"
                )

        legacy: List[Any] = []
        try:
            legacy = list(cfg.special_care_entries() or ())
        except Exception:
            legacy = []
        if legacy:
            if rules:
                lines.append(
                    f"- 旧名单 special_care_uids：{len(legacy)} 条，但已被定向规则取代"
                    "（有 special_care_targets 时旧名单不参与判断）"
                )
            else:
                lines.append(
                    f"- 旧名单 special_care_uids：{len(legacy)} 条，当前生效"
                    "（没有定向规则时按它算）"
                )
        else:
            lines.append("- 旧名单 special_care_uids：空")
        auto = bool(getattr(cfg, "special_care_auto", True))
        lines.append(
            "- special_care_auto："
            + ("开（好感够了也会被当特别关心）" if auto else "关（只认上面两份名单）")
        )

        # v3.0.8：权限矩阵是新的「一票否决」，和特别关心一起看才看得懂谁在发。
        lines.append("一之二、角色联系权限矩阵（care_policy，只管主动）")
        _raw_policy = getattr(cfg, "care_policy", None)
        _policy_rules: tuple = ()
        try:
            _policy_rules = identity.parse_care_policy(_raw_policy) if _raw_policy else ()
        except Exception as exc:
            logger.debug(f"[autonomous_social] 配置自检解析权限矩阵失败: {exc}")
            _policy_rules = ()
        if _policy_rules:
            lines.append(
                f"- care_policy：{len(_policy_rules)} 条"
                "（精确实例规则优先于通用规则；不同等级同时命中按冲突处理，两侧都不发）"
            )
            for _rule in _policy_rules[:8]:
                lines.append("  · " + str(getattr(_rule, "text", "") or ""))
            if len(_policy_rules) > 8:
                lines.append(f"  · 另有 {len(_policy_rules) - 8} 条")
            lines.append(
                "- 逐人命中：/自主社交状态 的【主动链路】段按当前对话者显示等级与规则原文"
            )
        else:
            lines.append(
                "- care_policy：未配置（所有角色都可以主动；reply_only / blocked / quiet 不生效）"
            )
        lines.append(
            "- 一票否决：矩阵里命中 reply_only / blocked / quiet 时，"
            "special_care_targets 也绕不过去（它只决定「想找谁」，不决定「能不能发」）"
        )
        lines.append(
            "- 三档不是失能：reply_only / blocked / quiet 只关「主动联系」这一条，"
            "被 @、被回复、普通回复链全部照常"
        )

        lines.append("二、群绑定（哪个角色能在哪个群开口）")
        try:
            group_on = bool(self._group_allowed())
        except Exception:
            group_on = False
        ice_on = bool(getattr(cfg, "group_icebreak_enabled", False))
        flow_on = bool(getattr(cfg, "group_flow_enabled", False))
        lines.append(
            f"- allow_group_chat：{'开' if group_on else '关（群侧全停）'}；"
            f"破冰/起话头={'开' if ice_on else '关'}；心流接话={'开' if flow_on else '关'}"
        )
        raw_groups = getattr(cfg, "group_targets", None)
        gdesc: tuple = ()
        try:
            gdesc = identity.describe_group_targets(raw_groups) if raw_groups else ()
        except Exception:
            gdesc = ()
        if gdesc:
            lines.append(f"- group_targets：{len(gdesc)} 条")
            for text in gdesc[:8]:
                lines.append("  · " + text)
            if len(gdesc) > 8:
                lines.append(f"  · 另有 {len(gdesc) - 8} 条")
        else:
            lines.append(
                "- group_targets：未配置（任何角色都能在任何群开口，"
                "想限定就用 bot:id:群号 或 persona:id:群号）"
            )
        known: List[Any] = []
        try:
            known = list(
                ((self.state.data.get("bots") or {}).get(bid, {}) or {}).get("groups") or {}
            )
        except Exception:
            known = []
        if known:
            parts = []
            bad: List[str] = []
            for gid in known[:10]:
                route = "open"
                if raw_groups:
                    try:
                        route = identity.group_route_preview(
                            raw_groups, bid=bid, gid=str(gid)
                        )
                    except Exception:
                        route = "other"
                word = {
                    "open": "可开口", "owner_bot": "可开口", "persona_rule": "可开口（运行期解析）",
                    "other": "只回话", "conflict": "冲突，谁都不发",
                }.get(route, route)
                parts.append(f"{gid}={word}")
                if route == "conflict":
                    bad.append(str(gid))
            lines.append("- 已知群（本角色视角）：" + "；".join(parts))
            if bad:
                lines.append(
                    f"- ⚠ 冲突群：{len(bad)} 个（同一群被多条规则指向，谁都不发）："
                    + "、".join(bad[:5])
                )
        else:
            lines.append("- 已知群：还没有群记录（群里有人说话后才会出现）")
        if raw_groups and not group_on:
            lines.append(
                "- ⚠ 配了 group_targets 但 allow_group_chat 关着：群侧全停，绑定等于没用"
            )

        lines.append("三、模型（主动发言走哪条路）")
        health: Dict[str, Any] = {}
        try:
            health = self.generator.proactive_provider_health() or {}
        except Exception as exc:
            logger.debug(f"[autonomous_social] 配置自检读模型健康失败: {exc}")
            health = {}
        if health:
            lines.append("- " + str(health.get("detail") or "（没有说明）"))
            if health.get("strict"):
                lines.append(
                    "- 严格模式 strict_proactive_provider=true：专供全熔断就不发，"
                    "不会悄悄退回会话模型"
                )
            elif health.get("configured") and not health.get("usable"):
                lines.append(
                    "- 专供当前都不可试：没开严格模式，会退回当前会话模型"
                )
            if health.get("all_circuits_open"):
                lines.append(
                    "- ⚠ 专供全部熔断：现在主动消息发不出去（等探活或换模型）"
                )
            selected = health.get("selected_id")
            if selected:
                lines.append(
                    f"- 最近选中：{' '.join(str(selected).split())}"
                    f"（{'专供' if health.get('selected_source') == 'designated' else '会话模型'}）"
                )
        else:
            lines.append("- 模型健康：读不到（generator 未就绪）")
        lines.append("（只读自检：没有发送、没有改配置、没有记账）")
        return "\n".join(lines)

    async def _icebreak(self, bid: str, gid: str, g: Dict[str, Any], now: float,
                        *, mode: str = "icebreak") -> bool:
        """向一个冷群抛一句破冰，或（G1，mode="topic"）主动起个话头。发出返回 True。

        两种走同一套生成/验收/发送/落账，差别只在提示词的框（群已经安静了一阵 vs
        她自己想开个新话头）。
        """
        if not _group_gate(self):
            return _group_gate_block(
                self, "group_chat_off",
                "群聊主动发言已关闭（allow_group_chat=false）",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        umo = str(g.get("umo", "") or "")
        if not umo:
            return False
        silence_activity_at = _num(g.get("silence_followup_activity_at", 0) or 0)
        silence_reply_at = _num(g.get("silence_followup_reply_at", 0) or 0)

        def _silence_episode_current(done_marked: bool) -> bool:
            if mode != "silence_followup":
                return True
            try:
                current = self.state.group(bid, gid)
            except Exception:
                return False
            if (_num(current.get("silence_followup_reply_at", 0) or 0) != silence_reply_at
                    or _num(current.get("silence_followup_activity_at", 0) or 0) != silence_activity_at
                    or _num(current.get("last_human_at", 0) or 0) != silence_activity_at):
                return False
            marked_at = _num(current.get("silence_followup_done_for", 0) or 0)
            return marked_at == silence_activity_at if done_marked else marked_at != silence_activity_at

        if self.send_breaker_left(bid) > 0:
            return _group_gate_block(
                self, "send_breaker", "发送熔断还在冷却，本轮不开口",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        # v2.2.32：同一个群里，别的角色刚开过口就让她先别抢话——两个角色三秒内
        # 各说一句，别人看到的是「这号在自言自语」。只挡主动开口，不挡回人话。
        _xgap = int(getattr(self.cfg, "group_cross_bot_gap_seconds", 0) or 0)
        if _xgap > 0:
            _other_fn = getattr(self.state, "group_other_bot_spoke", None)
            _other_ts = 0.0
            try:
                if callable(_other_fn):
                    _other_ts = float(_other_fn(bid, gid) or 0.0)
            except Exception:
                _other_ts = 0.0
            if _other_ts > 0 and 0.0 <= now - _other_ts < _xgap:
                return _group_gate_block(
                    self, "group_cross_bot_gap",
                    f"另一个角色 {int(now - _other_ts)} 秒前刚在这个群说过话"
                    f"（group_cross_bot_gap_seconds={_xgap}）",
                    bid=bid, gid=gid, mode=mode, now=now,
                )
        # v3.0.2：群聊先问「这个群是不是绑给本角色的」。绑定没命中就只保留正常
        # 回话，不参与破冰/起话头/心流；多条规则冲突时两侧都不发，绝不靠猜。
        # 用类调用而不是 self.：旧用例拿 SimpleNamespace 只 bind 了 _icebreak，
        # 属性式调用会 AttributeError，这里和 _global_proactive_block 的老写法一致。
        _bind_block = await SocialEngine._group_binding_block(self, bid, gid)
        if _bind_block:
            return _group_gate_block(
                self, "group_binding", _bind_block,
                bid=bid, gid=gid, mode=mode, now=now,
            )
        # v3.0.2：群聊不再借用私聊面的 global_proactive_gap_seconds（那会让
        # 「刚跟人私聊过」压住群里的话），改成角色维度的群内错峰。
        _gap_block = SocialEngine._group_proactive_gap_block(self, now, bid)
        if _gap_block:
            return _group_gate_block(
                self, "group_proactive_gap", _gap_block,
                bid=bid, gid=gid, mode=mode, now=now,
            )
        group_ctx = self._build_group_ctx(bid, gid, g)
        group_ctx["now"] = now
        group_ctx["clock_offset"] = self._clock_offset_for(bid)
        if mode == "icebreak":
            group_ctx["reason"] = groupflow.icebreak_reason()
        weather_used = ""
        life_pool: List[str] = []
        if mode == "silence_followup":
            group_ctx["reason"] = "群里普通回复后的静默续接"
            group_ctx["context_note"] = (
                "这是给群里所有人看的自然补充。只接续最近群聊中仍相关、且不会打断的话；"
                "不提沉默时长，不猜测或点名某位成员，不@任何人。若没有自然内容，选择不发。"
            )
            group_ctx["addressed"] = ""
            group_ctx["addressed_to"] = ""
            group_ctx["members"] = []
            group_ctx["member_names"] = []
            group_ctx["topic_hint"] = ""
        else:
            # 破冰和起话头沿用现有的生活/天气素材；静默续接不读取这些素材。
            (
                group_ctx["topic_hint"],
                weather_used,
                life_pool,
            ) = self._group_topic_hint(bid, gid, g, now)
        if mode == "topic" and not str(group_ctx.get("topic_hint") or "").strip():
            # v2.1.0：素材全被「刚在别的群说过」这条闸剔光了。起话头宁可这次空着，
            # 也不要拿剩下的话硬编一句——用户说的「假」，一半就是硬编出来的。
            return _group_gate_block(
                self, "no_material", "素材都刚在别的群用过，这次不硬编",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        try:
            _persona_name, persona_prompt = await self._persona(umo, bid)
        except Exception as e:
            self.log(f"群 {gid} 解析人格失败: {e}")
            persona_prompt = ""
        if mode == "silence_followup":
            if not _silence_episode_current(done_marked=False):
                self.log(f"群 {gid} 有新活动，取消静默续接")
                return False
            current = self.state.group(bid, gid)
            current["silence_followup_done_for"] = silence_activity_at
            await self._persist_state()
            if not _silence_episode_current(done_marked=True):
                self.log(f"群 {gid} 续接生成前出现新活动，取消本轮")
                return False
        else:
            try:
                self.state.note_proactive_attempt(bid, gid, now, mode)
            except Exception as _att_exc:
                logger.debug(f"[autonomous_social] 记群 {gid} 主动尝试时间失败: {_att_exc}")
        prompt_mode = "flow" if mode == "silence_followup" else mode
        try:
            parts = await self.generator.group_message(
                umo, prompt_mode, group_ctx, persona_prompt,
                at=now, clock_offset=self._clock_offset_for(bid),
            )
        except Exception as e:
            if throttle.allow(f"{mode}.generate.{bid}"):
                logger.warning(
                    f"[autonomous_social] 群主动生成失败: {e}"
                    + throttle.summary(f"{mode}.generate.{bid}")
                )
            return False
        if not parts:
            return _group_gate_block(
                self, "generate_empty", "模型这次没写出可发的正文（也可能触发失败已被熔断）",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        segments, waits = pacing.plan_segments(
            parts, umo, self.context,
            allow_burst=bool(getattr(self.cfg, "allow_burst", False)),
        )
        if not segments:
            return _group_gate_block(
                self, "plan_empty", "分句后没有可发的段",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        # Preserve model-created segments; reject the draft if the configured cap is exceeded.
        segments, waits = _cap_group_segments(
            segments, waits,
            int(getattr(self.cfg, "group_topic_max_segments", 0) or 0),
            int(getattr(self.cfg, "max_message_length", 0) or 0),
        )
        if not segments:
            return _group_gate_block(
                self, "segment_cap",
                "主动消息的单段长度或段数超出上限，本轮不发",
                bid=bid, gid=gid, mode=mode, now=now,
            )

        try:
            bad_text, ice_why = self._verify_all_segments(
                segments,
                recent=[str(t).strip() for t in (group_ctx.get("own_recent") or []) if str(t).strip()],
                called=str(self._last_persona.get(bid, "") or ""),
                species=_species_safe(self, bid),
                max_length=int(getattr(self.cfg, "max_message_length", 0) or 0),
                peer_context=g.get("samples") or (),
                peer_context_kind="group",
                now=now,
            )
        except Exception as ice_exc:
            if throttle.allow(f"icebreak.verify_error.{bid}", window=1800.0):
                logger.warning(
                    f"[autonomous_social][{bid}] 群 {gid} 破冰验收器异常，本轮拒发: {ice_exc}"
                    + throttle.summary(f"icebreak.verify_error.{bid}")
                )
            return _group_gate_block(
                self, "verify_error", "验收器异常，本轮拒发",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        if bad_text or ice_why:
            self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
            self._m["last_rejected"] = str(bad_text)[:200]
            if throttle.allow(f"icebreak.rejected.{bid}", window=1800.0):
                logger.info(
                    f"[autonomous_social][{bid}] 群 {gid} 破冰验收不过，未发送：{ice_why}｜"
                    f"原文：{str(bad_text)[:120]!r}"
                    + throttle.summary(f"icebreak.rejected.{bid}")
                )
            return _group_gate_block(
                self, "verify_rejected",
                f"验收不过：{ice_why or '正文不合格'}",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        # v2.2.7 / issue #1 #2 #3：开头轮换 + 同群事件去重。
        # 线上 27 条破冰 15 条以「刚」开头、旧票据同一个群 15:22 说两遍 15:45 又说
        # 两遍——这两件事提示词压不住，只能在放行前按账本拦。
        evt_hours = float(getattr(self.cfg, "group_event_dedup_hours", 12.0) or 12.0)
        _used_lines: List[str] = []
        try:
            _used_lines = self.state.life_lines_used_in_group(
                bid, gid, now, hours=xgroup_hours or 6.0
            )
        except Exception as _ul_exc:
            _used_lines = []
            logger.debug(f"[autonomous_social] 取本群已用素材失败（不影响发送）: {_ul_exc}")
        _spoken: List[str] = []
        try:
            # v2.2.12：窗口内她在本群说过的正文（含心流接话与连发补发）。
            _spoken = self.state.group_self_texts(
                bid, gid, now, hours=evt_hours, limit=12
            )
        except Exception as _sp_exc:
            _spoken = []
            logger.debug(f"[autonomous_social] 取本群已说正文失败（不影响发送）: {_sp_exc}")
        _gp_issue = _group_proactive_issue(
            segments,
            used_lines=_used_lines,
            spoken=_spoken,
        )
        if _gp_issue:
            self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
            self._m["last_rejected"] = str(segments[0])[:200]
            return _group_gate_block(
                self, "dedup_rejected", f"和最近说过的话重复（{_gp_issue}）",
                bid=bid, gid=gid, mode=mode, now=now,
            )
        if mode == "silence_followup" and not _silence_episode_current(done_marked=True):
            self.log(f"群 {gid} 续接生成期间出现新活动，已取消发送")
            return False
        _send_res = await self._send_with_retry(umo, segments[0], bid)
        ok_send, err, peer_unreachable = _send_res
        if not ok_send:
            if _is_local_skip(_send_res):
                # 与心流那条同口径：本地闸不是群的错，别记 fail_count/隔离，
                # 否则安静时段结束后这个群还要被指数退避压最多 8 小时。
                self.log(f"群 {gid} 破冰/话头本轮跳过（本地闸）：{err}")
                return False
            if peer_unreachable:
                # 与心流那条同口径：被移出群聊/群已解散不会自愈 → 永久隔离。
                if self._is_permanent_dead_error(err):
                    self.state.block_group(
                        bid, gid, self._time() + _PERMANENT_DEAD_SECONDS, err
                    )
                    logger.warning(
                        f"[autonomous_social] 群 {gid}（bid={bid}）平台报告已不在群/群不存在，"
                        f"破冰/话头永久隔离（群里有人说话才恢复）：{err}"
                    )
                    return False
                self.state.block_group(bid, gid, self._time() + SEND_BLOCK_HOURS * 3600.0, err)
                logger.warning(f"[autonomous_social] 群 {gid}（bid={bid}）破冰发送失败，隔离 {SEND_BLOCK_HOURS}h：{err}")
            else:
                # 非「发不了」的失败（被禁言、群被风控、ActionFailed 1200）原来**一点
                # 退避都不记**，于是下一轮心跳又给这个群写一遍完整 LLM、又失败一次。
                # 线上实测 19:43 两个群连续 retcode=1200，就这样把角色的熔断撞开了。
                # 现在按群退避，逐次翻倍、封顶 8 小时；成功后清零。
                g = self.state.group(bid, gid)
                try:
                    n = int(g.get("fail_count", 0) or 0) + 1
                except (TypeError, ValueError):
                    n = 1
                g["fail_count"] = n
                delay = min(
                    SEND_FAIL_COOLDOWN_BASE * (2 ** min(n - 1, 6)),
                    SEND_FAIL_COOLDOWN_MAX,
                )
                self.state.block_group(
                    bid, gid, self._time() + delay, err or "发送失败"
                )
                self.log(
                    f"群 {gid} 破冰发送失败，{int(delay / 60)} 分钟后再试：{err}"
                )
            return False
        try:
            self.state.group(bid, gid)["fail_count"] = 0
        except Exception as exc:
            # P3-14：发送记账失败不致命，但静默会让「失败计数一直不清」查不出原因。
            logger.debug(f"[autonomous_social] 清群 {gid} 发送失败计数失败: {exc}")
        sent_ts = self._time()
        day = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
        if mode == "icebreak":
            self.state.note_icebreak(bid, gid, sent_ts, day)
        elif mode == "topic":
            self.state.note_group_topic(bid, gid, sent_ts, day)
        # v2.1.2：破冰 / 起话头都记进「今天在群里说了几句」的总账（见
        # `_group_daily_exhausted`）。被闸拦下的不算，只有真发出去才记。
        self.state.note_group_send(bid, sent_ts, day)
        # v3.0.3：群里的主动开口记**群聊面**令牌。v2.2.52 只有一本全局账，群里
        # 破冰会把私聊的跨角色间隔一起压住；v3.0.2 只拆了读的一侧（群聊不再读
        # 私聊令牌），写的一侧还在混。现在写也分面：群主动只写这本。
        self.state.note_any_bot_group_proactive(
            sent_ts, bid=bid,
            platform=SocialEngine._account_platform(self, bid),
            gid=gid,
        )
        if weather_used:
            # 与私聊由头同口径：真发出去了才算「说过天气」，6 小时内不再拿天气当
            # 话头。记在群状态上（`g` 随后会被 state.save() 落盘）。
            anchors.mark_weather_told(g, {"weather": {"env": weather_used}}, sent_ts)
        # 开口也是“bot 在群里说了话”：开心流关注窗口，后面有人搭话就能接
        self.state.open_flow(bid, gid, sent_ts, self.cfg.flow_window_minutes * 60.0)
        # 把内容记进她的近期发言：下一次的 prompt 靠 `own_recent`
        # 看到「前几回抛过什么话头」，否则会逐字重复。
        self.state.record_group_self_text(
            bid, gid, segments[0], sent_ts,
            sample_cap=self.cfg.group_ref_sample_size,
            store_text=self.cfg.group_store_message_text,
        )
        # v2.1.0：把这一条记进两本账——「她最近是不是老在提问」（反问频控）与
        # 「这条生活素材给哪个群用过了」（素材级跨群去重）。都只在**真发出去之后**记，
        # 被闸拦下的不算，否则被拦掉的素材会白白锁住六个小时。
        try:
            self.state.note_send_shape(bid, segments[0], sent_ts)
            if life_pool:
                # v2.2.7 / issue #2：记错素材 = 去重失效。
                # 旧实现 `next(..., life_pool[0])` 在「模型把素材改写到认不出」时
                # 一律回落记第 0 条：于是真正用过的那条永远不落账、下一轮原样再来，
                # 而第 0 条被白锁六小时。现在按相似度挑最像的那条，**都不像就不记**
                # ——宁可漏记，也不要记错（漏记最多多讲一次，记错是永久错位）。
                used_line = ""
                best_ratio = 0.0
                for ln in life_pool:
                    try:
                        ratio = _jaccard(_bigrams(str(ln)), _bigrams("".join(segments)))
                    except Exception:
                        continue
                    if ratio > best_ratio:
                        best_ratio = ratio
                        used_line = ln
                if used_line and best_ratio >= 0.3:
                    self.state.note_life_used(
                        bid, used_line, gid, sent_ts,
                        hours=xgroup_hours if xgroup_hours > 0 else 6.0,
                    )
                    # v2.2.38：把「这句用的是哪条素材」写进群样本，将来问「她为什么
                    # 突然说这个」时能自证。只加可追溯性，不改输出。
                    try:
                        self.state.annotate_last_group_sample(bid, gid, [used_line])
                    except Exception:
                        pass
                else:
                    self.log(
                        f"群 {gid} 这条没对上任何素材行（最高相似度 {best_ratio:.2f}），"
                        f"不记素材账"
                    )
        except Exception as exc:
            # 记账失败不该让已经发出去的消息变成「发送失败」。
            logger.debug(f"[autonomous_social] 群 {gid} 发送记账失败: {exc}")
        await self._persist_state()
        mode_label = {"icebreak": "破冰", "topic": "起话头", "silence_followup": "静默续接"}.get(mode, "群发言")
        self.log(f"群 {gid} {mode_label}→ {segments[0]}")
        if len(segments) > 1:
            self._schedule_group_burst(bid, gid, umo, segments[1:], waits, sent_ts)
        return True

    # ─── 她的时钟 ─────────────────────────────────────

    def _core_facade(self) -> Any:
        """取 Core 的只读门面；拿不到返回 None（调用方退回读 state.json）。

        `use_core_facade`：
        * `auto`（默认）——找到就用，找不到静默退回，**行为与旧版一致**；
        * `on`——只走门面（验证用），找不到也不退回；
        * `off`——完全不碰门面（逃生门，与 1.27.38 逐字一致）。

        P2-08：**不再有「一辈子只查一次」的永久闸**（原 `_facade_tried`）。
        `core_facade.find_core_facade` 自带 300 秒负缓存与 60 秒存活探测，Core 后装 /
        后启用都能自己接上，不用重载插件；这里只缓存拿到的门面对象，把它交给
        `_facade_alive` 校验。
        P2-09：缓存的门面若已被 Core 热重载换掉（探测失效），清缓存并
        `reset()` + 强制重查，而不是继续拿着旧对象在状态页说「已连接」。
        """
        mode = str(getattr(self.cfg, "use_core_facade", "auto") or "auto").lower()
        if mode == "off":
            return None
        facade = getattr(self, "_facade", None)
        if facade is not None:
            if SocialEngine._facade_alive(self, facade):
                return facade
            # Core 重载/卸载后旧门面还在：清掉缓存并强制重查一次。
            self._facade = None
            try:
                core_facade.reset()
            except Exception as exc:
                logger.debug(f"[autonomous_social] 重置门面缓存失败: {exc}")
            # 只在「上回还活着」时打一次：持续失效时每轮都打等于刷屏
            # （线上一天 3241 次重复就是这么来的）。
            if getattr(self, "_facade_last_alive", True):
                logger.info(
                    "[autonomous_social] 门面的 Core 实例已失效（Core 可能重载过），重新解析"
                )
        try:
            facade = core_facade.find_core_facade(self.context)
        except Exception as exc:  # 门面这一路坏掉不该影响任何既有行为
            self.log(f"门面解析失败（退回读文件）: {exc}")
            facade = None
        self._facade = facade
        return facade

    def _facade_alive(self, facade: Any) -> bool:
        """门面对象是否还属于**当前**的 Core 实例（P2-09），探测按 60 秒节流。

        判据优先交给 `core_facade.probe()`（内部：core 3.0.0 的 `is_current()`；没有就
        用 `role_ids()` 非空；两者都没有的旧门面按「无法判定 = 可用」）。探测抛异常、
        或轻量测试桩没有 `_time`，一律按「可用」处理——门面是可选上下文，它坏掉不该
        把主动消息一起停掉，更不该把旧行为改坏。
        """
        try:
            now = float(self._time())
        except Exception:
            return True
        # v4.3.9：判死之后不能每 60 秒重新探一次。
        #
        # 旧实现的节流以「上一次探测时刻」为基准：清掉 _facade 后下一轮又 find 出一个
        # 判死的门面，_facade_probe_at 刚被更新过、走缓存返回 False，于是**每一轮**
        # 都刷一次「门面的 Core 实例已失效」+「已接上 Humanoid Core 门面」。
        # 线上一天 3241 次重复，占插件日志三分之一。
        #
        # 现在失败按 DEAD_PROBE_BACKOFF 起步、逐次翻倍（上限 FACADE_PROBE_MAX），
        # 成功才恢复 60 秒节流；且日志只在「活着→死掉」那一刻打一次。
        probe_interval = FACADE_PROBE_SECONDS
        dead_since = float(getattr(self, "_facade_dead_at", 0.0) or 0.0)
        dead_streak = int(getattr(self, "_facade_dead_streak", 0) or 0)
        if dead_since > 0.0 and dead_streak > 0:
            probe_interval = min(
                FACADE_PROBE_MAX_SECONDS,
                FACADE_PROBE_SECONDS * (2 ** min(dead_streak, 8)),
            )
        last = float(getattr(self, "_facade_probe_at", 0.0) or 0.0)
        cached = getattr(self, "_facade_alive_cache", None)
        if cached is not None and now >= last and now - last < probe_interval:
            return bool(cached)
        probe = getattr(core_facade, "probe", None)
        if callable(probe):
            try:
                alive = bool(probe(facade))
            except Exception as exc:
                logger.debug(f"[autonomous_social] 门面存活探测失败（按可用处理）: {exc}")
                alive = True
        else:
            # 兼容 `probe()` 尚未落地的中间态：直接用门面自己的入口。
            is_current = getattr(facade, "is_current", None)
            role_ids = getattr(facade, "role_ids", None)
            if callable(is_current):
                try:
                    alive = bool(is_current())
                except Exception:
                    alive = True
            elif callable(role_ids):
                try:
                    alive = bool(role_ids())
                except Exception:
                    alive = True
            else:
                alive = True
        self._facade_probe_at = now
        self._facade_alive_cache = alive
        # 状态迁移才计数、才让上层打日志；持续判死不再重复刷屏。
        prev_alive = getattr(self, "_facade_last_alive", None)
        if alive:
            self._facade_dead_since = 0.0
            self._facade_dead_streak = 0
            self._facade_dead_at = 0.0
        else:
            if getattr(self, "_facade_dead_at", 0.0):
                self._facade_dead_streak = int(getattr(self, "_facade_dead_streak", 0)) + 1
            else:
                self._facade_dead_streak = 0
            self._facade_dead_at = now
        self._facade_last_alive = alive
        return alive

    @staticmethod
    def _facade_only(engine: Any) -> bool:
        """`use_core_facade=on`：主动消息只走门面、不读 Core 的 state.json（P2-12）。"""
        try:
            mode = str(getattr(getattr(engine, "cfg", None), "use_core_facade", "auto") or "auto")
        except Exception:
            mode = "auto"
        return mode.strip().lower() == "on"

    def _read_core_root(self) -> Optional[Dict[str, Any]]:
        """主动链路读 Core state.json 根的唯一入口（P2-12）：on 模式返回 None。

        on 模式的语义是「只走门面」——以前这句话只说在文档/状态页里，实际每条主动
        消息仍无条件读一遍 state.json，于是「打开 on 验证门面是否在工作」这个用途
        从一开始就是无效的。读取失败仍按旧行为降级（返回 None），只是补上限流日志。
        """
        if SocialEngine._facade_only(self):
            return None
        try:
            return self.core.read_root()
        except Exception as exc:
            if throttle.allow("core.read_root", window=600.0):
                logger.warning(
                    f"[autonomous_social] 读取 Core 状态失败: {exc}"
                    + throttle.summary("core.read_root")
                )
            return None

    def _core_persona(self, bid: str, uid: str = "") -> str:
        if uid:
            return SocialEngine._record_persona(self, bid, uid)
        state = getattr(self, "state", None)
        iter_users = getattr(state, "iter_users", None)
        if not callable(iter_users):
            return ""
        # No user specified: use an account-wide persona only when all active contacts agree.
        # In a mixed account, only individual users may supply their confirmed persona.
        instance = SocialEngine._account_platform(self, bid)
        personas = set()
        for _bid, _instance, other_uid, user in iter_users(bid=bid, platform=instance):
            personas.add(SocialEngine._record_persona(self, bid, other_uid, user))
            if len(personas) > 1:
                return ""
        return next(iter(personas), "")

    def _core_route(self, bid: str, uid: str = ""):
        get_facade = getattr(self, "_core_facade", None)
        try:
            facade = get_facade() if callable(get_facade) else None
        except Exception:
            facade = None
        role = core_facade.resolve_role(facade, bid, persona_id=SocialEngine._core_persona(self, bid, uid))
        return facade, role

    def _core_snapshot(
        self, bid: str, uid: str, *, root: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        if SocialEngine._facade_only(self):
            return None
        bridge = getattr(self, "core", None)
        if bridge is None:
            return None
        kwargs: Dict[str, Any] = {"root": root} if root is not None else {}
        if callable(getattr(bridge, "resolve_role", None)):
            _, route = SocialEngine._core_route(self, bid, uid)
            kwargs.update(persona_id=SocialEngine._core_persona(self, bid, uid),
                          allow_legacy_bid=route.allow_legacy_bid)
        return bridge.load_snapshot(bid, uid, **kwargs)

    def _body_state(
        self, bid: str, root: Optional[Dict[str, Any]] = None, *, uid: str = ""
    ) -> Optional[Dict[str, Any]]:
        """Prefer the live role in auto/on; JSON may only serve the same confirmed identity."""
        body = SocialEngine._facade_body(self, bid, uid=uid)
        if body is not None or SocialEngine._facade_only(self):
            return body
        try:
            kwargs: Dict[str, Any] = {"root": root} if root is not None else {}
            if callable(getattr(self.core, "resolve_role", None)):
                _, route = SocialEngine._core_route(self, bid, uid)
                kwargs.update(persona_id=SocialEngine._core_persona(self, bid, uid),
                              allow_legacy_bid=route.allow_legacy_bid)
            return self.core.bot_self_state(bid, **kwargs)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 读取 {bid} 身体状态失败: {exc}")
            return None

    def _facade_body(self, bid: str, *, uid: str = "") -> Optional[Dict[str, Any]]:
        """Read live self state without requesting another user's relationship."""
        facade, route = SocialEngine._core_route(self, bid, uid)
        if not route.role_id:
            return None
        brief = core_facade.brief(facade, route.role_id, "", task="proactive")
        if not isinstance(brief, dict):
            return None
        body: Dict[str, Any] = {}
        self_state = brief.get("self_state")
        if isinstance(self_state, dict):
            body.update(self_state)
        wake = brief.get("wake")
        if isinstance(wake, dict):
            # 睡眠判定只认 `_body_asleep` 那一份口径（`test_p2_desire` 钉住 engine 里
            # 不许出现第二处 asleep 真值判断），这里只补「缺这个键」的情况。
            if "asleep" not in body or body["asleep"] is None:
                body["asleep"] = wake.get("asleep")
            body["wake"] = dict(wake)
        if facade is not None:
            clock = core_facade.clock(facade, route.role_id)
            night = clock.get("night_window")
            if isinstance(night, (list, tuple)) and len(night) == 2:
                body["night_window"] = list(night)
        return body or None

    @staticmethod
    def _brief_context_lines(
        brief: Optional[Dict[str, Any]], *, include_day: bool = False
    ) -> str:
        """门面 brief 里 `compact()` 不覆盖的字段 → 「背景状态」几行（P2-13）。

        `_apply_core_brief` 早把整份 brief 存进 `u_copy["_brief"]`，但只消费了 user
        块；her / outfit / persona_framing / holiday / routine / day / weather 一直
        没有消费者。这里把它们真正拼进生成侧看到的背景状态：
        * `her.char_name` / `persona_label` / `species`：她是谁；
        * `outfit.text`：她此刻穿着；
        * `persona_framing`：Core 的「她/TA 指谁」框架句（主动消息的 system prompt
          不是普通回复那条链，缺了它模型容易把背景当旁白转述）；
        * `holiday` / `routine`：节日与作息；
        * `include_day=True`（没有 state.json 快照，如 on 模式）时再补 day 与 weather。
          有快照时 day 已由 `compact()` 给过，weather 则刻意只当由头、不摆进背景。
        """
        if not isinstance(brief, dict):
            return ""
        lines: List[str] = []
        her = brief.get("her") if isinstance(brief.get("her"), dict) else {}
        char_name = _brief_text(her.get("char_name"))
        persona_label = _brief_text(her.get("persona_label"))
        if char_name:
            label = f"（{persona_label}）" if persona_label else ""
            lines.append(f"我的名字: {char_name}{label}")
        species = _brief_text(her.get("species"))
        if species:
            lines.append(f"我的种族: {species}")
        outfit = brief.get("outfit") if isinstance(brief.get("outfit"), dict) else {}
        outfit_text = _brief_text(outfit.get("text"))
        if outfit_text and outfit.get("enabled", True) is not False:
            lines.append(f"我今天的穿着: {outfit_text}")
        holiday = _brief_text(brief.get("holiday"))
        if holiday:
            lines.append(f"节日: {holiday}")
        routine = brief.get("routine") if isinstance(brief.get("routine"), dict) else {}
        if routine:
            try:
                start = routine.get("night_start_hour")
                end = routine.get("night_end_hour")
                if start is not None and end is not None:
                    lines.append(
                        f"作息: 通常在 {int(float(start)) % 24} 点到 "
                        f"{int(float(end)) % 24} 点休息"
                    )
            except (TypeError, ValueError):
                pass
        if include_day:
            day = brief.get("day") if isinstance(brief.get("day"), dict) else {}
            if day:
                bits: List[str] = []
                if day.get("done"):
                    bits.append("刚做过 " + "、".join(
                        _brief_text(x) for x in list(day.get("done"))[:2] if _brief_text(x)
                    ))
                if day.get("doing"):
                    bits.append("正在 " + _brief_text(day.get("doing")))
                if day.get("next"):
                    bits.append("接下来 " + "、".join(
                        _brief_text(x) for x in list(day.get("next"))[:1] if _brief_text(x)
                    ))
                if bits:
                    lines.append("今天: " + "；".join(bits))
            raw_weather = brief.get("weather")
            if isinstance(raw_weather, dict):
                weather_text = _brief_text(
                    raw_weather.get("env") or raw_weather.get("weather")
                )
            else:
                weather_text = _brief_text(raw_weather)
            if weather_text:
                lines.append(f"天气: {weather_text}")
        framing = _brief_text(brief.get("persona_framing")).replace("\n", " ").strip()
        if framing:
            lines.append(framing)
        return "\n".join(line for line in lines if line)

    @staticmethod
    def _core_context_with_brief(
        core_context: str,
        brief: Optional[Dict[str, Any]],
        *,
        include_day: bool = False,
    ) -> str:
        """把 brief 派生的背景行并进 core_context（P2-13）；都是空时保持原占位。"""
        base = str(core_context or "").strip()
        extra = SocialEngine._brief_context_lines(brief, include_day=include_day)
        if not extra:
            return base or "没有可用的 Humanoid Core 状态。"
        if not base or base == "没有可用的 Humanoid Core 状态。":
            return extra
        return base + "\n" + extra

    def _core_brief(
        self,
        bid: str,
        uid: str,
        *,
        char_name: str = "",
        user_name: str = "",
    ) -> Optional[Dict[str, Any]]:
        """问 Core 门面要一份「主动消息用」的结构化情境；拿不到返回 None。

        `core_facade.brief()` 这个封装从 v1.27.40 起就存在，却只有 clock/status 在用
        ——门面直给的结构化情境（她自己的身份/穿搭、天气/节日/作息，以及**称呼与好感**）
        因此从来没进过主动消息的 prompt，那条路只能读落盘的 state.json（慢一拍、
        而且大多数用户压根没有 Core 认定的 nickname）。v1.28.9 把这条死路接上。

        失败安全是硬要求：没门面（没装 / `use_core_facade=off` / 版本太旧）、门面报错、
        返回非 dict，一律 None——调用方退回 `core_bridge` 的旧行为，绝不能因为一条
        **可选**上下文把主动消息弄得发不出去。
        """
        facade, route = SocialEngine._core_route(self, bid, uid)
        if not route.role_id:
            return None
        return core_facade.brief(
            facade, route.role_id, uid, task="proactive",
            char_name=str(char_name or ""), user_name=str(user_name or ""),
        )

    @staticmethod
    def _apply_core_brief(
        u_copy: Dict[str, Any],
        brief: Optional[Dict[str, Any]],
        user_core: Optional[Dict[str, Any]],
        u: Dict[str, Any],
        cfg: Any = None,
        uid: Any = "",
    ) -> None:
        """把门面 brief 的用户块合并进生成目标：**门面优先，state.json / 本地账本兜底**。

        只写 `_` 开头的生成侧字段，不动状态账本（`u_copy` 是副本）；任何字段读坏都只
        跳过那一个，不抛——这条路径是加分项，坏掉时必须退回 v1.28.8 的旧行为。
        `_nickname` 保持旧语义：只放 **Core 认定** 的称呼（生成侧据此区分措辞），
        可用的称呼统一放 `_call_name`，来源放 `_name_source`。
        `cfg` / `uid` 可选（老测试只传前四个参数）：给了就读特别关心名单里的专属称谓，
        写进独立的 `_pet_name`，由生成侧最高优先使用。
        """
        if isinstance(brief, dict):
            u_copy["_brief"] = brief
        snap = user_core if isinstance(user_core, dict) else {}
        local = u if isinstance(u, dict) else {}
        block = brief.get("user") if isinstance(brief, dict) else {}
        if not isinstance(block, dict):
            block = {}
        # v2.2.0：Core v3 的三态。`known=False`（还没建档）或
        # `affection_source="config_default"` 都表示「下面那些数字只是配置初始值」，
        # 不是关于这个人的事实（hc humanoid/api.py:34-35、892-897）。
        # 老 Core（v2 及更早）没有 `known` 字段 → 默认按已知处理，行为不变。
        user_known = block.get("known")
        if user_known is None:
            user_known = True
        if str(block.get("affection_source") or "") == "config_default":
            user_known = False
        # ── 称呼：门面 > state.json（nickname→display_name）> 本地账本名片名 ──
        # 门面给了空 nickname 时以门面为准：它现算，文件里的可能是几小时前的旧值。
        if "nickname" in block:
            u_copy["_nickname"] = usable_call_name(_brief_text(block.get("nickname")), uid)
        elif "nickname" in snap:
            u_copy["_nickname"] = usable_call_name(_brief_text(snap.get("nickname")), uid)
        nickname = _brief_text(u_copy.get("_nickname"))

        display_name = usable_call_name(_brief_text(block.get("display_name")), uid)
        if not display_name:
            display_name = usable_call_name(_brief_text(snap.get("display_name")), uid)
        if display_name:
            u_copy["_display_name"] = display_name

        brief_call = _usable_call_name(_brief_text(block.get("call_name")), uid)
        snap_call = _usable_call_name(_brief_text(snap.get("call_name")), uid)
        local_name = _usable_call_name(_brief_text(local.get("name")), uid)
        if brief_call:
            call_name = brief_call
            name_source = _brief_text(block.get("name_source"))
        elif snap_call:
            call_name = snap_call
            name_source = _brief_text(snap.get("name_source"))
        elif local_name:
            call_name = local_name
            name_source = "local"
        else:
            call_name, name_source = "", ""
        # 门面/文件没带 name_source 时按已知的两级反推，反推不到就按名片名处理
        # （措辞上「偶尔这么叫」比「你一直叫」安全：叫错来源不会让模型以为在复读旧称呼）。
        if call_name and not name_source:
            if nickname and nickname == call_name:
                name_source = "nickname"
            elif display_name:
                name_source = "display_name"
            else:
                name_source = "local"
        if call_name:
            u_copy["_call_name"] = call_name
            u_copy["_name_source"] = name_source
        # v2.2.5：特别关心名单里的专属称谓。单独放 `_pet_name`，不覆盖 `_nickname`
        # （那个字段的契约是「Core 认定的称呼」）；生成侧 `_bond_line` 最高优先用它。
        pet_name = SocialEngine._special_care_call_name(cfg, uid, local)
        if pet_name:
            u_copy["_pet_name"] = pet_name

        # ── 好感：门面现算，文件里的可能是几小时前落盘的 ──
        # 未建档时跳过这几项，让生成侧退回本地 interest 混合值（旧行为），
        # 而不是把配置里的 50 当「她对他有多少好感」。
        affection = _brief_float(block.get("affection")) if user_known else None
        if affection is not None:
            u_copy["_affection"] = affection
        base_affection = _brief_float(block.get("base_affection")) if user_known else None
        if base_affection is not None:
            u_copy["_affection_base"] = base_affection
        # 她对 TA 的情绪标签（Core 情绪分析出的短标签）：拿不到就不出这一句
        if "label" in block:
            label = _brief_text(block.get("label"))
            if label:
                u_copy["_label"] = label
            else:
                u_copy.pop("_label", None)

        if "mood_tag" in block:
            u_copy["_mood_tag"] = _brief_text(block.get("mood_tag"))
        elif "mood_tag" in snap:
            u_copy["_mood_tag"] = _brief_text(snap.get("mood_tag"))

        # 在意程度：老字段 `_attention` 是 care 那一个数（生成侧按 float 读），
        # 门面给的是整块 {care, focus, spare}——单值照旧写 `_attention`，整块另存。
        attention = block.get("attention") if user_known else None
        if isinstance(attention, dict):
            care = _brief_float(attention.get("care"))
            if care is not None:
                u_copy["_attention"] = care
            u_copy["_attention_block"] = dict(attention)
        else:
            care = _brief_float(attention)
            if care is not None:
                u_copy["_attention"] = care

        # 她记着对方说过的话：形状转回生成侧认的 [{"said", "at"}]
        if "said" in block:
            u_copy["_said"] = _brief_said(block.get("said"))
        elif "said" in snap:
            u_copy["_said"] = list(snap.get("said") or [])

        # 她自己的名字：优先门面 her.char_name，旧 Core 则从契约 identity 块兜底。
        her = brief.get("her") if isinstance(brief, dict) else {}
        her_name = _brief_text(her.get("char_name")) if isinstance(her, dict) else ""
        if not her_name:
            identity = snap.get("identity")
            if isinstance(identity, dict):
                her_name = _brief_text(identity.get("char_name"))
        if her_name:
            u_copy["_her_name"] = her_name

        # 简单字段：有就给，没有就保持旧逻辑算出来的值
        known_days = _brief_float(block.get("known_days")) if user_known else None
        if known_days is not None:
            u_copy["_known_days"] = known_days
        last_interaction = _brief_float(block.get("last_interaction"))
        if last_interaction is not None:
            u_copy["_last_interaction"] = last_interaction
        libido = _brief_float(block.get("libido")) if user_known else None
        if libido is not None:
            u_copy["_libido"] = libido

        # 亲密档案：门面 brief 的 user 块里本来就带着，之前整块丢掉了。
        # 生成侧只拿它拼一句事实（想不想 / 在不在场景 / 余韵），不写指令。
        try:
            intimacy = block.get("intimacy")
        except Exception:
            intimacy = None
        if isinstance(intimacy, dict) and intimacy:
            u_copy["_intimacy"] = dict(intimacy)

    def _clock_key(self, bid: str):
        instance = SocialEngine._account_platform(self, bid)
        return (str(bid), instance) if instance else str(bid or "")

    def _remember_clock(self, bid: str, body: Optional[Dict[str, Any]]) -> None:
        """从 Core 记下她所在城市的时区偏移。

        优先问门面（现算，不会旧）；门面不在时退回契约快照里的 `clock_offset_minutes`。
        两条路拿到的是同一个量，所以 `off` 模式下的行为与旧版逐字一致。
        """
        if not self.cfg.use_core_clock:
            return
        offset = None
        facade, route = SocialEngine._core_route(self, bid)
        if route.role_id:
            offset = core_facade.clock(facade, route.role_id).get("utc_offset_minutes")
        if offset is None:
            offset = (body or {}).get("clock_offset_minutes")
        key = SocialEngine._clock_key(self, bid)
        if offset is None:
            self._city_offset.pop(key, None)
            return
        try:
            value = int(offset)
        except (TypeError, ValueError):
            return
        if -24 * 60 <= value <= 24 * 60:
            self._city_offset[key] = value

    def _plugin_tz_offset(self) -> Optional[int]:
        """面板上那个「时区」（v2.1.1）折成的分钟数；None = 跟随 Core / 本机。

        配置是字符串（「UTC+8」「+8」「UTC+5:30」，或 auto），这里收成分钟。
        结果按原串缓存：心跳每轮要对每个用户问好几次，别每次都重新解析。
        """
        raw = getattr(self.cfg, "timezone_offset", "")
        cached = getattr(self, "_tz_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2 and cached[0] == raw:
            return cached[1]
        try:
            value = parse_utc_offset(raw)
        except Exception:
            value = None
        try:
            self._tz_cache = (raw, value)
        except Exception:
            pass
        return value

    def _tz_mismatch_note(self) -> str:
        """插件时区和本机时区差 ≥2 小时时，给一句能直接照做的话（v2.2.36）。

        时区是配置项，插件不替用户改；但「她的钟和你的钟差六小时」这种事必须喊出来，
        不能只活在文档里。返回空串 = 没问题（或读不到，读不到就不吵）。
        """
        try:
            offset = self._plugin_tz_offset()
        except Exception:
            return ""
        if offset is None:
            return ""  # auto：跟随 Core/本机，没有「配错」这回事
        host = host_utc_offset_minutes()
        if host is None:
            return ""
        diff = int(offset) - int(host)
        if abs(diff) < TZ_MISMATCH_MINUTES:
            return ""
        try:
            cfg_label = normalize_timezone(getattr(self.cfg, "timezone_offset", ""))
        except Exception:
            cfg_label = "?"
        try:
            host_label = format_utc_offset(int(host))
        except Exception:
            host_label = "本机"
        try:
            qs = int(getattr(self.cfg, "quiet_start", 23))
            qe = int(getattr(self.cfg, "quiet_end", 7))
            host_qs = (qs - diff // 60) % 24
            host_qe = (qe - diff // 60) % 24
            window = f"她的「{qs} 点到 {qe} 点」安静时段在你这边是 {host_qs} 点到 {host_qe} 点；"
        except Exception:
            window = ""
        hours = abs(diff) / 60.0
        hours_text = f"{hours:g}"
        return (
            f"时区配置是 {cfg_label}，本机是 {host_label}，差了 {hours_text} 小时："
            + window
            + f"她的问候、每日额度和状态页时间也都按 {cfg_label} 算。"
            + f"想让她跟你同一个钟，把插件设置里的「时区」改成 {host_label}（或 auto）。"
        )

    def _tz_label(self, bid: str = "") -> str:
        """日志/回执里那个钟叫什么：配了时区就写 UTC+8，auto 才写「本机」。

        auto 时如果 Core 给过她所在城市的偏移，写那个偏移而不是「本机」——原来一律
        写「本机」，宿主在 UTC 容器里时日志会把她的 23 点说成 15 点（审核 B-4）。
        """
        raw = getattr(self.cfg, "timezone_offset", "")
        try:
            label = normalize_timezone(raw)
        except Exception:
            label = ""
        if label and label != TIMEZONE_AUTO:
            return label
        offset = None
        try:
            if bool(getattr(self.cfg, "use_core_clock", True)):
                offset = self._city_offset.get(SocialEngine._clock_key(self, bid))
        except Exception:
            offset = None
        if offset is not None:
            try:
                return format_utc_offset(int(offset))
            except Exception:
                return "本机"
        return "本机"

    def _single_bot_id(self) -> str:
        """只有一份角色档案时返回它的 id，否则空串。

        状态页里那些全局时间戳（最后一次发出去、启动时刻）没有 bid 可传；单角色
        部署是常态，传对了才能按插件时区/她的城市显示，而不是宿主时区（审核 B-3）。
        """
        try:
            keys = [str(key) for key in self.state.data.get("bots", {})]
        except Exception:
            return ""
        return keys[0] if len(keys) == 1 else ""

    def _stamp_text(self, ts: float, bid: str = "") -> str:
        """epoch → 「MM-DD HH:MM」，按插件时区显示，不看宿主时区。

        状态页、记录页里的时间以前走 datetime.fromtimestamp()——宿主跑在 UTC
        容器里时，面板上「最后发过 08:41」其实是 16:41，对不上聊天记录。
        """
        try:
            return self._moment_of(bid, float(ts)).strftime("%m-%d %H:%M")
        except Exception:
            try:
                return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")
            except Exception:
                return "??"

    def _moment_of(self, bid: str, now: float) -> datetime:
        """她那里现在是几点。

        优先级（v2.1.1）：面板上配的时区 → Core 给的她所在城市偏移 → 本机时间。
        前两条都不受容器时区影响；注意 offset 可能为 0（如伦敦/UTC+0 城市），
        不能拿 0 当「没 Core」——只有 None 才退本机。
        """
        return city_now(now, self._clock_offset_for(bid))

    def _clock_offset_for(self, bid: str) -> Optional[int]:
        """本角色用的时区偏移（分钟）；None 表示没有可参考的时区，用本机时间。"""
        tz = self._plugin_tz_offset()
        if tz is not None:
            return tz
        if not self.cfg.use_core_clock:
            return None
        return self._city_offset.get(SocialEngine._clock_key(self, bid))

    def _refresh_clocks(self) -> None:
        """Update each account's clock; an ambiguous role has no Core clock."""
        root = SocialEngine._read_core_root(self)
        accounts = SocialEngine._account_scopes(self)
        accounts += [(str(bid), "") for bid, bot in (self.state.data.get("bots") or {}).items()
                     if isinstance(bot, dict) and bot.get("groups") and (str(bid), "") not in accounts]
        for bid, instance in accounts:
            if not identity.usable_account(bid):
                continue
            with SocialEngine._account_scope(self, bid, instance):
                try:
                    # Avoid reading the file again in facade-only mode.
                    body = SocialEngine._body_state(self, bid, root) if root else None
                    self._remember_clock(bid, body)
                except Exception as exc:
                    logger.debug(f"[autonomous_social] 刷新 {bid} 时区失败: {exc}")

    # ─── 念头结算与选人 ───────────────────────────────

    @staticmethod
    def _sync_peer_said(u: Dict[str, Any], said: Any) -> None:
        """把 Core 记的「TA 说过的一句原话」同步进用户状态，供由头派生用。

        Core 契约里 `user.said` 是 `[{"said": 原话, "at": epoch}]`（短摘录、最新在前），
        正是「想起你之前说的X」这条由头要的素材；而 `anchors._said_recent` 读的是
        本插件用户状态里的 `[{"said": …, "ts": …}]`。两边一直没接上：插件从不写
        `u["said"]`（Core 的 said 只进生成侧的 `u_copy["_said"]`），于是这条由头来源
        从来没产出过。这里按 `_said_recent` 认的形状落一份，时间键从 `at` 映射到 `ts`。
        """
        if not isinstance(said, list):
            return
        fresh: List[Dict[str, Any]] = []
        for item in said:
            if not isinstance(item, dict):
                continue
            text = str(item.get("said") or "").strip()
            if not text:
                continue
            try:
                ts = _num(item.get("at") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            fresh.append({"said": text, "ts": ts})
        if fresh != u.get("said"):
            u["said"] = fresh

    def _directed_pool(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Tuple[str, Dict[str, Any]]], List[str]]:
        """v3.1.1：显式定向目标（special_care_targets 命中本角色）的候选池。

        真机根因：special_care_uids 那份名单只是「关系够近」的标记，念头不到门槛的人
        在 settle_minds 里就被筛掉了，压根进不了候选池——于是「我明确指定这个角色主动
        联系这个人」被念头 4.00 的别人顶掉，状态页上他只排第 27/27。定向池解决的是
        **准入**，不是排序：抬 preferred 分没用，因为那个人根本不在候选名单里。

        入池钥匙只有一个：显式规则 special_care_targets 命中本角色（care_route 返回
        "owner"）。special_care_auto 自动认定的人不算——那是关系推断，把几个角色都拉
        进池子又会变成抢人；care_policy=preferred 也不单独作钥匙，它是权限表达，
        reply_only / blocked / quiet 照样一票否决。

        **定向池只是不看念头门槛，不是免打扰豁免。** 这里照常过 is_send_blocked 与
        gate_reason（care_policy、刚聊上、回避中、待回复、安静时段、冷却、额度、作息
        全在里面）；选出来的人后面还要过 decide()，她答 NO 就不发、也不换人。

        返回 (命中名单, 没进池的原因)；原因直接给状态页用，不能只报「没命中」。
        """
        hits: List[Tuple[str, Dict[str, Any]]] = []
        notes: List[str] = []
        raw_rule = getattr(self.cfg, "special_care_targets", None)
        if not raw_rule or not getattr(self.cfg, "special_care_enabled", True):
            return hits, notes
        users = self.state.bot(bid).get("users", {}) or {}
        if not isinstance(users, dict):
            return hits, notes
        for uid, u in users.items():
            _uid = str(uid or "")
            if not _uid or not isinstance(u, dict) or not u.get("umo"):
                continue
            try:
                _route = SocialEngine._care_route(self, bid, _uid, u)
            except Exception as exc:
                notes.append(f"{_uid}：定向规则读不出来（{type(exc).__name__}）")
                continue
            if _route == "other":
                notes.append(f"{_uid}：targets 指的是别的账号或角色，不是她")
                continue
            if _route == "conflict":
                notes.append(f"{_uid}：targets 有两条以上规则同时命中，冲突不发")
                continue
            if _route != "owner":
                continue
            if self.state.is_send_blocked(bid, _uid, now):
                notes.append(f"{_uid}：发送隔离中（平台不可达或上次发送失败）")
                continue
            # 定向池不看念头，但「别追着不回话的人」这条不放弃。待回复与回避中本来
            # 写在 gate_reason 的**特别关心分支之外**，而定向目标必然命中特别关心，
            # 于是在那条分支里被放宽掉了（放宽的是「对方没动静」这一类，见 gate_reason
            # 的注释）。用户明确要求定向池目标仍受这两条限制，所以在这里单独判一次，
            # 不去改特别关心的既有语义。
            if str(u.get("pending_result") or "") == "waiting":
                notes.append(f"{_uid}：上一条主动发的还没回，现在再发就是追着说")
                continue
            try:
                _avoid = SocialEngine._avoidance_note(self, u, now)
            except Exception:
                _avoid = ""
            if _avoid:
                notes.append(f"{_uid}：{_avoid}")
                continue
            try:
                _why = self.gate_reason(bid, _uid, u, now, body)
            except Exception as exc:
                _why = f"闸门判定出错（{type(exc).__name__}）"
            if _why:
                notes.append(f"{_uid}：{_why}")
                continue
            hits.append((_uid, u))
        return hits, notes

    def _directed_pool_lines(
        self,
        bid: str,
        uid: str,
        now: float,
        hits: Optional[List[Tuple[str, Dict[str, Any]]]] = None,
        notes: Optional[List[str]] = None,
    ) -> List[str]:
        """v3.1.1：状态页的「定向池」三层——命中/未命中原因、是否回落普通榜、这一位在哪。

        只读、不发送、不改任何状态。普通榜排名由调用方已有的「找对人」行给出，
        这里不重复算一遍，免得两处口径又不一致。
        """
        out: List[str] = []
        raw_rule = getattr(self.cfg, "special_care_targets", None)
        if not raw_rule or not getattr(self.cfg, "special_care_enabled", True):
            out.append(
                "- 定向池：没有配置 special_care_targets（只按念头榜挑人）"
            )
            return out
        if hits is None or notes is None:
            try:
                hits, notes = SocialEngine._directed_pool(self, bid, now)
            except Exception as exc:
                out.append(f"- 定向池：读不出来（{type(exc).__name__}）")
                return out
        hit_uids = [h[0] for h in hits]
        if hits:
            _bits = []
            for _hu, _huu in hits:
                _urg = round(_num((_huu or {}).get("urge", 0.0) or 0.0), 2)
                _gate = SocialEngine._fire_gate_for(_huu)
                _bits.append(f"{_hu}（念头 {_urg:.2f}，门槛 {_gate:.2f}，念头不当闸）")
            out.append("- 定向池：命中 " + "、".join(_bits))
            out.append("- 本轮是否回落普通榜：否（池里有人，这一轮只找她，不补发）")
        else:
            out.append("- 定向池：未命中")
            out.append("- 本轮是否回落普通榜：是（池里没人，按念头榜挑）")
        for _n in notes[:6]:
            out.append("  · " + _n)
        if len(notes) > 6:
            out.append(f"  · 另有 {len(notes) - 6} 条未命中原因（同类略）")
        _me = str(uid or "")
        if _me:
            if _me in hit_uids:
                out.append(f"- 这一位 {_me}：在定向池里（念头不当准入闸）")
            else:
                _mine = next(
                    (_n for _n in notes if _n.startswith(_me + "：")), ""
                )
                if _mine:
                    _sep = chr(65306)
                    out.append(f"- 这一位 {_me}：没进定向池 —— {_mine.split(_sep, 1)[-1]}")
                else:
                    out.append(
                        f"- 这一位 {_me}：不在 special_care_targets 里（只能走念头榜）"
                    )
        return out

    def settle_minds(
        self,
        bid: str,
        now: float,
        dt: datetime,
        core_root: Optional[Dict] = None,
        bot_state: Optional[Dict] = None,
        min_urge: float = desire.FIRE_THRESHOLD,
    ) -> List[Tuple[str, Dict[str, Any], float]]:
        """把该角色下所有用户的念头结算到现在，返回已经攒满的人（按 urge 降序）。

        这一层取代旧版的「掷骰子 + 加权随机」：不再每轮抽一个人看看能不能发，而是
        谁想说的念头真攒起来了就轮到谁。在意程度（interest）把好感度、聊过多少、对
        方接不接话、被冷落几次合到一个数里，所以不同人的节奏天然不同。
        """
        users = self.state.bot(bid).get("users", {})
        if not users:
            return []

        energy = bot_state.get("energy") if bot_state else None
        social_energy = bot_state.get("social_energy") if bot_state else None
        mood = desire.mood_multiplier(
            energy,
            social_energy,
            energy_threshold=self.cfg.energy_threshold,
            social_threshold=self.cfg.social_energy_threshold,
            body=bot_state,
        ) * self.cfg.mood_scale
        if self.cfg.weekend_boost and dt.weekday() >= 5:
            mood *= WEEKEND_MOOD_BOOST
        # 记下 Core 算出的生物钟夜：本函数的 bot_state 由 try_once 传进来，
        # 安静时段要用它判（见 _quiet_now）
        SocialEngine._remember_night(self, bid, bot_state)
        quiet = SocialEngine._quiet_at(self, bid, now)
        reply_window = self._pending_window()
        # v3.1.1：显式定向目标先算一遍（见 _directed_pool）。命中的人下面**不看念头
        # 门槛**，但硬闸一条不少：进池前已经过 is_send_blocked / gate_reason，出池后
        # 还要过 decide()——定向池不是免打扰豁免。
        _directed_pool, _directed_notes = SocialEngine._directed_pool(
            self, bid, now, bot_state
        )
        _directed_uids = {str(_du) for _du, _duu in _directed_pool}
        if not hasattr(self, "_directed_round"):
            self._directed_round = {}
        if not hasattr(self, "_directed_notes"):
            self._directed_notes = {}
        self._directed_round[bid] = []
        self._directed_notes[bid] = list(_directed_notes)

        ready: List[Tuple[str, Dict[str, Any], float]] = []
        for uid, u in users.items():
            # 一个用户坏掉不能带走这一轮里其它用户。下面的每一步都在读/写这个人的
            # 持久化字段（settle_pending / decay_streak / interest_level / settle），
            # 而 state.json 里的字段可能被手改或跨版本迁移写坏；`u` 本身甚至可能是
            # null（非 dict）。以前这里没有 try：一次 ValueError/AttributeError 直接
            # 逃出 settle_minds，整个角色这一轮**所有人**都不结算（try_once 外面那道
            # per-bot 兜底只保证别的角色照常）。
            #
            # 但不静默吞掉：记一次数、打一条限流日志——「哪个人坏了、坏在哪」必须查得到，
            # 否则表现只是「有些人永远收不到消息」，没人能排。
            try:
                if not isinstance(u, dict):
                    # state.json 里这个人被写坏了（null/字符串/数字）：这不是「没配 umo」
                    # 那种正常跳过，扔进下面的异常分支记一笔，别让这个人无声无息地永不结算。
                    raise TypeError(f"用户状态不是 dict：{type(u).__name__}")
                if not u.get("umo") or SocialEngine._route_reason(self, bid, uid, u)[0]:
                    continue
                if self.state.is_send_blocked(bid, uid, now):
                    # 发送隔离期内（非好友/不支持主动消息等）：不攒念头、不选中，避免反复撞失败
                    continue

                # 上次主动联系有没有被接住（对方再也没回的情况在这里结算）
                self.state.settle_pending(bid, uid, now, reply_window)
                # 被冷落封顶后晾了很久：把冷落计数往回退，让她「算了再找一次」，
                # 而不是从此对这个人永久静默
                desire.decay_streak(u, now)

                affection = None
                snap: Optional[Dict[str, Any]] = None
                if core_root is not None:
                    try:
                        snap = SocialEngine._core_snapshot(self, bid, uid, root=core_root)
                        if snap:
                            affection = snap.get("affection")
                            self._sync_peer_said(u, snap.get("said"))
                    except Exception as e:
                        logger.debug(f"[autonomous_social] 加载用户 {uid} Core 快照失败: {e}")
                # 特别关心：关系够近就自动认定并落盘（v1.28.17）。
                # 认定后不吃「她在睡 / 安静时段 / 社交能量低」的念头折价——
                # 那正是用户说的「明明关系好却被系统强制睡觉」。
                is_special_care = SocialEngine._special_care_effective(self, 
                    bid, uid, u, snap=snap, now=now
                )
                mood_for_user = mood
                quiet_for_user = quiet
                if is_special_care and SocialEngine._special_care_ignore_quiet_on(self):
                    mood_for_user = max(mood, 1.0)
                    quiet_for_user = False

                target = desire.interest_level(
                    u, affection, weigh_reply_rate=self.cfg.adaptive_reply_rate
                )
                desire.smooth_interest(u, target, now)

                rhythm = (
                    desire.rhythm_factor(u, dt.hour)
                    if self.cfg.respect_user_rhythm
                    else 1.0
                )
                cue = live_cue(u, now) if self.cfg.cue_followup else None
                urge = desire.settle(
                    u,
                    now,
                    refill_hours=self.cfg.urge_refill_hours,
                    recent_talk_seconds=self.cfg.recent_talk_minutes * 60,
                    mood_factor=mood_for_user,
                    rhythm=rhythm,
                    quiet=quiet_for_user,
                    live_cue=bool(cue),
                )
                # 念头天花板：只防长期不结算攒出离谱值；克制由 effective_gate 按 streak 抬门槛承担。
                # 2.0.8 起天花板 3.0→4.0，与门槛的量程拉开了：门槛最高 2.85（2.10+抖动
                # 0.65+克制 0.10），天花板 4.0 高于它，`min(gate, cap)` 不再把门槛压到
                # 天花板上，攒满一定过闸。2.0.7 时两者同值，是「攒到顶也只是勉强够」的一半。
                cap = desire.URGE_CEILING
                if urge > cap:
                    # 被冷落够了，没正事就攒不过这道坎
                    u["urge"] = round(cap, 4)
                    urge = cap
                    self.state.mark_dirty()  # cap 改了内存 urge 就落盘，否则这轮无人 ready 时不写盘
                # 到点的由头本身就是一次念头落地：「想起一件具体的事」不需要再等时候攒满
                _directed_hit = str(uid) in _directed_uids
                if cue:
                    urge = max(urge, desire.FIRE_THRESHOLD)
                    qualified = urge >= min_urge
                elif _directed_hit and min_urge >= desire.FIRE_THRESHOLD:
                    # v3.1.1：显式定向目标不看念头门槛。她要进的是「候选池」，不是
                    # 「念头榜」——念头照实结算、照实显示，只是不再当准入闸。真发不发
                    # 由后面的 gate_reason 与 decide() 说了算。
                    qualified = True
                elif min_urge >= desire.FIRE_THRESHOLD:
                    # 自动循环：随机门槛只调节节奏快慢，由 effective_gate 压在天花板之内。
                    # 不能直接拿 fire_gate 比——cap 在下、gate 在上时念头永远够不着，
                    # 而 gate 只在发送成功后重抽，等于把这个人永久锁死。
                    qualified = urge >= desire.effective_gate(u, cap)
                else:
                    # 手动触发（min_urge 降到 0）：把所有人都列出来给主人看
                    qualified = urge >= min_urge
                if qualified:
                    if _directed_hit and min_urge >= desire.FIRE_THRESHOLD:
                        _dround = getattr(self, "_directed_round", None)
                        if isinstance(_dround, dict):
                            _dround.setdefault(bid, []).append(
                                (str(uid), round(urge, 4))
                            )
                    ready.append((uid, u, urge))
            except Exception as e:
                metrics = getattr(self, "_m", None)
                if isinstance(metrics, dict):
                    metrics["settle_user_errors"] = (
                        int(_num(metrics.get("settle_user_errors"))) + 1
                    )
                if throttle.allow(f"settle.user.{bid}.{uid}"):
                    logger.warning(
                        f"[autonomous_social][{bid}] 结算用户 {uid} 的念头出错，本轮跳过"
                        f"这个人（其它用户照常）：{e}"
                        + throttle.summary(f"settle.user.{bid}.{uid}")
                    )
                continue

        if ready:
            self.state.mark_dirty()
        # v3.1.0：不再只按念头排。真机上一堆人的念头同时顶在 4.00，只按念头就等于
        # 先到先得，「念头满但在回避中」「念头满但上一句还等着对方回」会排在真正
        # 该找的人前面（用户点名的现象）。主序仍是念头（取两位小数，把 3.996 与
        # 4.00 当同分），同分时看 _candidate_score。
        def _rank(item: Tuple[str, Dict[str, Any], float]) -> Tuple[float, float, str]:
            _uid, _u, _urge = item
            try:
                _sc = SocialEngine._candidate_score(
                    self, bid, _uid, _u, _urge, now
                )[0]
            except Exception:
                _sc = 0.0
            return (-round(_num(_urge), 2), -float(_sc), str(_uid))

        ready.sort(key=_rank)
        return ready

    def _peer_silent_days(self, u: Dict[str, Any], now: float) -> float:
        """对方已经多少天没开口（v4.0.0：与 silent_giveup_days 配置无关）。

        旧写法借 silent_giveup_days 算这件事，而那个函数在配置为 0 时恒返回 0
        （配置默认值现在就是 0），于是「对方多久没说话」这个**事实**在排序里凭空
        消失了，连一句「她其实很久没等到回话」的理由都看不到。

        这两件事必须分开：silent_giveup_days 决定「要不要放慢节奏」（一个开关），
        这个函数回答「事实是多少天」（一个测量）。判据与 silent_giveup_days 的
        内部算法一致——对方开过口才计（last_seen>0），并且这段沉默真的结束过
        （silent_sent>0），否则新朋友一进池子就被当成「被冷落」。
        """
        _u = u if isinstance(u, dict) else {}
        try:
            last_seen = float(_u.get("last_seen") or 0.0)
        except Exception:
            last_seen = 0.0
        try:
            silent_sent = float(_u.get("silent_sent") or 0.0)
        except Exception:
            silent_sent = 0.0
        if last_seen <= 0 or silent_sent <= 0:
            return 0.0
        return max(0.0, (now - last_seen) / 86400.0)

    #: 亲密场景闲置多久算散了。与 Core 的 ccb.CCB_SCENE_IDLE_SECONDS 同一个 6 小时；
    #: 契约 ccb.scene_idle_minutes 也是这个数，两边改一处必须同时改另一处。
    INTIMACY_SCENE_IDLE_SECONDS = 6 * 3600.0

    def _intimacy_scene_state(
        self, u: Dict[str, Any], now: float
    ) -> Tuple[bool, bool]:
        """她现在是不是在亲密场景里 / 在不在余韵里（v4.1.0，纯本地计算）。

        为什么要有：Core 早就把「在不在场景里」算好了（门面 intimacy() 的 in_scene），
        可主动消息这边从来没读过。于是她正处在那一场里，心跳还在推「闲着闷，想找人
        说两句」——用户看到的「气氛突然被一句废话打断」就是这么来的。

        数据来源是 Core 写在 user 条目上的那几个键（ccb_stage / ccb_last_at /
        ccb_activity_at / ccb_aftercare_until）。用本地字段而不是每轮问门面：
        候选评分对每个人都算一遍，门面调用是跨插件调用，几十上百人一轮不划算。
        口径与 Core 的 ccb.scene_active 一致：**stage>0 且最后一次动作在 6 小时内**。
        缺键 = 不知道 → (False, False)，与老 Core 的行为逐字一致。

        Returns:
            (在场景里, 在余韵里)。余韵是「刚结束不久、还该轻声一点」的窗口，
            它不压制「想你 / 报备 / 收尾」，只让闲聊让路。
        """
        _u = u if isinstance(u, dict) else {}
        try:
            stage = float(_u.get("ccb_stage") or 0.0)
        except Exception:
            stage = 0.0
        now_f = float(now or 0.0)
        in_scene = False
        if stage > 0:
            touch = 0.0
            for _key in ("ccb_activity_at", "ccb_last_at"):
                try:
                    _val = float(_u.get(_key) or 0.0)
                except Exception:
                    _val = 0.0
                if _val > touch:
                    touch = _val
            # touch 为 0 说明 Core 没写时间戳（老数据）：不知道就别当成"在场景里"，
            # 宁可放行（她照常说话），也不要因为缺一个时间戳把这个人静音。
            if touch > 0 and 0 <= now_f - touch < SocialEngine.INTIMACY_SCENE_IDLE_SECONDS:
                in_scene = True
        in_aftercare = False
        try:
            until = float(_u.get("ccb_aftercare_until") or 0.0)
        except Exception:
            until = 0.0
        if until > now_f:
            in_aftercare = True
        return in_scene, in_aftercare

    def _candidate_score(
        self, bid: str, uid: str, u: Dict[str, Any], urge: float, now: float
    ) -> Tuple[float, List[str], List[str]]:
        """v3.1.0：这个人这一轮的排序分与加减分理由（只读，不调模型、不发消息）。

        用户的原话是「找对人不能只看念头 + 特别关心」。六个因子都在本地记录里，
        不需要额外请求：
        - 念头：主序（见 settle_minds 的 _rank），这里不再重复加分；
        - 回避状态：真回避（silent_giveup_days）扣 0.40——她已经在追一个不回的人，
          不该再往这个人身上加码；
        - 待回复：上一句还挂着 waiting 扣 0.30，该等对方回；
        - 权限矩阵：reply_only / blocked / quiet 扣 0.20（这几档本来会被闸门挡住，
          这里让排序先避开，状态页也能解释），preferred 加 0.10；
        - 角色定向：这个角色自己的特别关心加 0.30（按 bid/persona 判定，不共用 uid）；
        - 最近真实互动：6 小时内对方真的开过口加 0.15。

        权重的边界：总幅度不超过 ±0.7，只用来打破同分，绝不压过念头差。
        返回 (分数, 加分理由, 扣分理由)，文案只写一份，状态页直接复用。
        """
        plus: List[str] = []
        minus: List[str] = []
        score = 0.0
        _u = u if isinstance(u, dict) else {}
        try:
            days = float(SocialEngine._peer_silent_days(self, _u, now) or 0.0)
        except Exception:
            days = 0.0
        if days > 0:
            # v4.0.0：这里只是**排序降权**，不再有「回避=停发」。同一个人还是
            # 候选、还是可能被选中，只是排在刚说过话的人后面。
            score -= 0.40
            minus.append(f"对方已 {int(days)} 天没开口")
        # v4.1.0：她正在亲密场景里 / 刚结束不久时，闲聊式主动先让路。
        # 只降权不拦——报备、承诺、收尾这些"该说的事"照旧能发（它们在别的池子里，
        # 评分只决定「同时有好几个人时先找谁」）。缺 ccb 字段的人一律不受影响。
        try:
            _in_scene, _in_aftercare = SocialEngine._intimacy_scene_state(self, _u, now)
            if _in_scene:
                score -= 0.45
                minus.append("她正在亲密场景里")
            elif _in_aftercare:
                score -= 0.20
                minus.append("她刚结束，还在余韵里")
        except Exception:
            pass
        try:
            if str(_u.get("pending_result") or "") == "waiting":
                score -= 0.30
                minus.append("上一句还等着对方回")
        except Exception:
            pass
        try:
            if getattr(self.cfg, "care_policy", None):
                _pid = ""
                try:
                    _pid = SocialEngine._record_persona(self, bid, uid, _u)
                except Exception:
                    _pid = ""
                _inst = identity.session_instance(_u.get("umo")) or (
                    SocialEngine._account_platform(self, bid)
                )
                _pol = identity.care_policy_for(
                    getattr(self.cfg, "care_policy", None),
                    bid=str(bid or ""),
                    persona_id=_pid,
                    instance=_inst,
                    uid=str(uid or ""),
                )
                _lvl = str(getattr(_pol, "level", "") or "")
                if _lvl in ("reply_only", "blocked", "quiet"):
                    score -= 0.20
                    minus.append(f"矩阵 {_lvl}")
                elif _lvl == "preferred":
                    score += 0.10
                    plus.append("矩阵 preferred")
        except Exception:
            pass
        try:
            if SocialEngine._special_care_now(self, uid, _u, bid=bid):
                score += 0.30
                plus.append("这个角色的特别关心")
        except Exception:
            pass
        try:
            _last_in = 0.0
            for _row in reversed(list(_u.get("conversation") or ())):
                if str(_row.get("dir") or "") == "in":
                    _last_in = _num(_row.get("ts") or 0.0)
                    break
            if _last_in <= 0:
                _last_in = _num(_u.get("last_seen") or 0.0)
            if _last_in > 0 and 0 <= now - _last_in <= 6 * 3600.0:
                score += 0.15
                plus.append("6 小时内真的说过话")
        except Exception:
            pass
        return round(score, 4), plus, minus

    def _pick_rank_text(self, bid: str, uid: str, now: float) -> str:
        """v3.1.0：一句话说清「为什么没选她」（只读，不结算、不发消息）。

        排的是**记录里现在这个状态**，不是「本轮真的挑了谁」——状态页是只读的，
        不能为了解释去跑一轮结算。所以措辞是「在候选里排第几」，不是「本轮选了谁」。
        """
        rows: List[Tuple[str, Dict[str, Any], float]] = []
        try:
            it = list(self.state.iter_users(bid=bid))
        except Exception:
            return ""
        # iter_users 给的是 (角色, 人格, uid, 记录) 四元组，这里只取后两项。
        for _row in it:
            try:
                _uid, _u = _row[-2], _row[-1]
            except Exception:
                continue
            if not isinstance(_u, dict) or not _u.get("umo"):
                continue
            rows.append((str(_uid), _u, _num(_u.get("urge", 0.0) or 0.0)))
        if not rows:
            return ""
        rows.sort(
            key=lambda row: (
                -round(row[2], 2),
                -SocialEngine._candidate_score(self, bid, row[0], row[1], row[2], now)[0],
                row[0],
            )
        )
        n = len(rows)
        pos = 0
        for i, row in enumerate(rows, 1):
            if row[0] == str(uid):
                pos = i
                break
        if pos <= 0:
            return ""
        me = rows[pos - 1]
        my_sc, my_plus, my_minus = SocialEngine._candidate_score(
            self, bid, me[0], me[1], me[2], now
        )

        def _desc(plus: List[str], minus: List[str]) -> str:
            bits = []
            if plus:
                bits.append("加分 " + "、".join(plus))
            if minus:
                bits.append("扣分 " + "、".join(minus))
            return "；".join(bits) or "没有加减分项"

        if pos == 1:
            return (
                f"- 找对人：她在候选里排第 1/{n}"
                f"（排序分 {my_sc:+.2f}；{_desc(my_plus, my_minus)}）"
            )
        top = rows[0]
        top_sc, top_plus, top_minus = SocialEngine._candidate_score(
            self, bid, top[0], top[1], top[2], now
        )
        if round(top[2], 2) > round(me[2], 2):
            diff = f"念头更高（{top[2]:.2f} > {me[2]:.2f}）"
        elif my_minus and not top_minus:
            diff = "她这边有扣分项：" + "、".join(my_minus)
        elif top_plus and not my_plus:
            diff = "对方有加分项：" + "、".join(top_plus)
        else:
            diff = f"排序分更高（{top_sc:+.2f} vs {my_sc:+.2f}）"
        return (
            f"- 找对人：她在候选里排第 {pos}/{n}（排序分 {my_sc:+.2f}）；"
            f"为什么没选她：{top[0]} 排在她前面，{diff}"
        )

    def _heartbeat_range(self) -> Tuple[int, int]:
        """本轮心跳的等待区间（秒）。

        配置只给分钟，且下界不得大于上界——面板里两个值填反了不应该变成
        random.randint(抛 ValueError) 直接把后台循环打死。
        """
        lo = max(MIN_HEARTBEAT_SECONDS, int(self.cfg.heartbeat_min_minutes) * 60)
        hi = max(lo, int(self.cfg.heartbeat_max_minutes) * 60)
        return lo, hi

    def _cap_delay_for_quiet_end(
        self,
        delay: float,
        now: Optional[float] = None,
        jitter: Optional[int] = None,
    ) -> float:
        """把这一轮心跳的睡眠截到「安静时段结束」附近（v1.28.16）。

        背景：`run()` 每轮先睡 `random.randint(lo, hi)` 再看一眼。如果这一觉正好
        跨过静音结束点，那「终于可以开口了」要等剩下那半段随机睡眠走完才被评估——
        配置 8–30 分钟心跳时，静音结束后第一轮可能拖到 8:20 才跑。用户看到的就是
        「说好 8 点起床，8 点半还在装睡」。

        规则（只在「当前正处在安静时段」时生效）：
        睡到 `到静音结束的秒数 + 0~120 秒抖动`，但不短于 30 秒（给时钟边界一点
        余量，避免正好卡在边界上反复算 0）；如果原本的随机睡眠更短，就按原本的睡。
        也就是 `delay = min(delay, max(30, left + jitter))`。

        边界（写清楚，免得以后当成 bug 改掉）：
        - 用的是**配置里的 quiet_start/quiet_end + 本机时钟**，不是 Core 按日程算的
          生物钟夜——心跳循环是所有角色共用的，这里没有 bid 去查 Core。两者不一致时
          的后果只是**早醒一次**（下一轮评估时 `_quiet_at` 的硬闸会再把它拦下来），
          同理 `quiet_clock=core` 时这里按本机算会与闸门差几个小时，后果同样只是
          早醒/晚睡，不会发错时段（判定在 `_quiet_state` 一处收口）；
          或者晚睡一次（那一轮按原节奏走，行为与旧版一致）；
        - start == end（不启用）或当前不在安静时段时原样返回 `delay`；
        - 配置坏值、时钟读不出来一律原样返回：这是「让她早醒」的优化，不是正确性
          要求，任何异常都不该把后台循环带崩。

        `jitter` 只是给测试钉住随机量的入口；正常运行传 None 走 `random.randint(0, 120)`。
        """
        try:
            ts = self._time() if now is None else float(now)
            # 本机墙上时间：与 `SocialConfig.in_quiet_hours` 的口径一致。
            moment = city_now(ts, None)
            left = seconds_until_quiet_end(
                moment.hour, moment.minute, self.cfg.quiet_start, self.cfg.quiet_end
            )
        except Exception:
            return delay
        if left <= 0:
            return delay
        if jitter is None:
            jitter = random.randint(0, 120)
        try:
            jitter = max(0, min(120, int(jitter)))
        except (TypeError, ValueError):
            jitter = 0
        try:
            catchup = max(30.0, float(left) + float(jitter))
            return min(float(delay), catchup)
        except (TypeError, ValueError):
            return delay

    def _flow_person_state(self, bid: str, now: float) -> Tuple[bool, bool]:
        """群心流缺的两道人物侧闸：现在是不是安静时段、她是不是在睡。

        私聊侧五道闸都查了这两项，只有群心流漏了；而群心流是事件驱动的（群消息一到
        就走，不经过心跳），于是深夜群里有人说话她照样插一句。

        实现统一在模块级的 `_person_flow_state`（那里对缺失的依赖降级）。
        """
        return _person_flow_state(self, bid, now)

    def _remember_night(self, bid: str, body: Optional[Dict[str, Any]]) -> None:
        """记下 Core 算出的生物钟夜。读不到就清掉，退回插件自己的配置。"""
        window = (body or {}).get("night_window") if isinstance(body, dict) else None
        key = SocialEngine._clock_key(self, bid)
        if not key:
            return
        # 用 getattr：这个方法的调用方包含只实现了部分引擎面的替身对象（测试里的
        # `_RoundEngine` / SimpleNamespace 桩），它们没有 `_night_windows`。没有这个
        # 字典就等于「没有 Core 夜窗这条来源」，不是错误。
        windows = getattr(self, "_night_windows", None)
        if not isinstance(windows, dict):
            return
        try:
            if window and len(window) == 2:
                start, end = _num(window[0], math.nan), _num(window[1], math.nan)
                # nan 躲得过 `float()`（它不抛），却躲不过 `_quiet_now` 里的比较：
                # `nan < end`、`hour >= nan` 全假，于是这道「安静时段」硬闸静默失效、
                # 深夜照样开口。和「读不到」同等处理——清掉，退回插件自己的配置窗口。
                if math.isfinite(start) and math.isfinite(end):
                    # 收进 [0, 24]：`end == 24` 是「到午夜」，不能被 `% 24` 折成 0
                    # ——那会把 0→24（一整天）退化成 0→0（= 安静时段没开）。
                    start = start % 24.0
                    end = 24.0 if end == 24.0 else end % 24.0
                    windows[key] = (start, end)
                else:
                    windows.pop(key, None)
            else:
                windows.pop(key, None)
        except (TypeError, ValueError):
            windows.pop(key, None)

    def _core_night_quiet(self, bid: str, city_hour: int) -> bool:
        """Core 的生物钟夜盖不盖住「她那边」的这个小时（只看 Core 这一条来源）。

        `quiet_use_core_night=False` 时恒为 False；Core 给出 start==end 的退化窗口、
        或压根读不到，都按「没有这条来源」处理——v2.0.5 是把它当成「安静时段关闭」，
        一个退化窗口就能把整道闸静默拆掉。
        """
        if not bool(getattr(self.cfg, "quiet_use_core_night", True)):
            return False
        window = self._night_windows.get(SocialEngine._clock_key(self, bid))
        if not window:
            return False
        try:
            start, end = float(window[0]), float(window[1])
        except (TypeError, ValueError, IndexError):
            return False
        if not (math.isfinite(start) and math.isfinite(end)):
            return False
        if abs(start - end) < 1e-9:
            return False
        if start < end:
            return start <= city_hour < end
        return city_hour >= start or city_hour < end

    def _quiet_state(self, bid: str, now: float) -> Tuple[bool, str]:
        """这一刻算不算安静时段、为什么——**唯一**判定入口（对外这一层不抛异常）。

        判定本身出错时按「不安静」返回：把整台插件永久静音比偶尔多发一条更难查，
        而且安静时段只是「别打扰」的礼貌，不该变成能把所有通道一起掐死的单点。
        真正的判定逻辑在 `_quiet_state_inner`。
        """
        try:
            return SocialEngine._quiet_state_inner(self, bid, now)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 安静时段判定失败（按不安静处理）: {exc}")
            return False, ""
    def _quiet_state_inner(self, bid: str, now: float) -> Tuple[bool, str]:
        """这一刻算不算安静时段、为什么——**唯一**判定入口（实现）。

        v2.0.5 的判定散在八条通道各自的 pick 里，而且口径是
        `_quiet_now(bid, 她那边的小时)`：面板上写的 23→7 被当成「她所在城市的
        23→7」，同时 Core 的生物钟夜又是**顶替**这个窗口而不是叠加。issue #3 的
        凌晨 4:06 就是这么出去的：宿主在 UTC+8、她在 UTC+2，本机 04:06 她那边
        22:06，「现在是安静时段」不成立，continue_topic 就发了。

        现在两条来源取**并集**，且各自用对的时钟：
        - 面板窗口 quiet_start/quiet_end：`quiet_clock=local` 时按**插件时区**
          （v2.1.1 新增的「时区」项，默认 UTC+8；填 auto 才退回本机墙上时间），
          因为那是操作者按自己的作息填的；
        - Core 的生物钟夜：按**她那边**的小时（她几点睡是她的本地时间）。
        """
        local_label = self._tz_label(str(bid or ""))
        local_hour: Optional[int] = None
        try:
            # v4.3.7：`quiet_clock=local` 的语义是「插件所在机器的墙上时间」，
            # 而这里原来走 `_plugin_tz_offset()`（面板的 timezone_offset）。
            # 线上 timezone_offset=UTC+2 时，配置的 23–7 被整体平移到本机
            # 05:00–13:00：凌晨 0–4 点照发，13:00 一解禁瞬间补发 29 条。
            # 面板时区继续只用于 Core 的城市小时（city_hour），不再平移本机口径。
            local_hour = int(time.localtime(now).tm_hour)
        except (TypeError, ValueError, OSError, OverflowError) as exc:
            logger.debug(f"[autonomous_social] 取本机小时失败: {exc}")
        # Core 的生物钟夜是「她那边几点」，只能按 Core 给的城市偏移算：
        # 这里要是跟着 _moment_of 走（v2.1.1 起优先插件时区），她的 23–7 会被
        # 平移成操作者的 23–7，夜窗闸整条错位。
        city_hour = local_hour
        try:
            city_offset = None
            if bool(getattr(self.cfg, "use_core_clock", True)):
                city_offset = self._city_offset.get(SocialEngine._clock_key(self, bid))
            if city_offset is not None:
                city_hour = city_now(now, city_offset).hour
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取 {bid} 的城市小时失败（退回本机）: {exc}")
            city_hour = local_hour
        return quiet_decision(
            local_hour,
            city_hour,
            self.cfg.quiet_start,
            self.cfg.quiet_end,
            clock_mode=getattr(self.cfg, "quiet_clock", "local"),
            core_window=self._night_windows.get(SocialEngine._clock_key(self, bid)),
            use_core_night=bool(getattr(self.cfg, "quiet_use_core_night", True)),
            local_label=local_label,
        )

    def _quiet_at(self, bid: str, now: float) -> bool:
        """这一刻算不算安静时段（所有闸门都该问这一句）。"""
        try:
            return bool(SocialEngine._quiet_state(self, bid, now)[0])
        except Exception as exc:
            # 判定本身出错时按「不安静」处理：把整台插件永久静音比偶尔多发一条更难查。
            logger.debug(f"[autonomous_social] 安静时段判定失败（按不安静处理）: {exc}")
            return False

    def _quiet_overlap(self, bid: str, start_ts: float, end_ts: float) -> float:
        """[start_ts, end_ts) 里被安静时段吃掉了多少秒（对外这一层不抛异常）。

        用途只有一个：continue 的窗口顺延。算不出来就返回 0——窗口按原样过期，
        不会因为一个坏时钟/坏配置把续聊窗口无限延长。
        """
        try:
            return float(SocialEngine._quiet_overlap_inner(self, bid, start_ts, end_ts))
        except Exception as exc:
            logger.debug(f"[autonomous_social] 安静时段重叠计算失败（按 0 处理）: {exc}")
            return 0.0

    @staticmethod
    def _quiet_span_intervals(
        start_ts: float,
        end_ts: float,
        start_hour: float,
        end_hour: float,
        offset: Optional[int],
    ) -> List[Tuple[float, float]]:
        """把「每天 start_hour~end_hour」的窗口在 [start_ts, end_ts) 内切成绝对区间。

        P3-01 需要两个窗口的**交集**，而 quiet_overlap_seconds 只给总秒数。这里按
        本地日界切段（与它同一套 city_now/city_epoch 换算），跨零点的窗口从前一天
        起算——23–7 这种窗口不能在日界处被截成两段，否则交集会算漏。
        """
        # v2.2.0：start == end 表示**未启用**，不是「跨零点的 24 小时窗口」。缺这道
        # 守卫时 `b <= a` 分支会把窗口当成整天，于是 `_quiet_intersection_seconds` 算
        # 出的交集吞掉 Core 的整个夜窗，`_extend_continue_window` 里那句「按安静时段
        # 顺延」静默失效（`clock.quiet_overlap_seconds` 早就这么判了）。
        try:
            if abs(float(start_hour) - float(end_hour)) < 1e-9:
                return []
        except (TypeError, ValueError):
            return []
        try:
            first = city_now(start_ts, offset)
        except (TypeError, ValueError, OSError, OverflowError):
            return []
        midnight = first.replace(hour=0, minute=0, second=0, microsecond=0)
        day0 = midnight - timedelta(days=1)
        # 与 quiet_overlap_seconds 同一个上限：最多看 14 天，坏时间戳不能把心跳拖住。
        span = min(max(0.0, end_ts - start_ts), 14 * 24 * 3600.0)
        days = int(math.ceil(span / 86400.0)) + 3
        out: List[Tuple[float, float]] = []
        for i in range(days):
            base = day0 + timedelta(days=i)
            try:
                a = city_epoch(base + timedelta(hours=start_hour), offset)
                b = city_epoch(base + timedelta(hours=end_hour), offset)
                if b <= a:
                    # 窗口跨零点：结束其实在第二天的 end_hour。
                    b = city_epoch(base + timedelta(days=1, hours=end_hour), offset)
            except (TypeError, ValueError, OSError, OverflowError):
                continue
            a = max(a, start_ts)
            b = min(b, end_ts)
            if b > a:
                out.append((a, b))
        out.sort()
        return out

    @classmethod
    def _quiet_intersection_seconds(
        cls,
        start_ts: float,
        end_ts: float,
        span_a: Tuple[float, float, Optional[int]],
        span_b: Tuple[float, float, Optional[int]],
    ) -> float:
        """两个安静窗口在 [start_ts, end_ts) 里互相重叠的秒数。"""
        a_list = cls._quiet_span_intervals(start_ts, end_ts, *span_a)
        b_list = cls._quiet_span_intervals(start_ts, end_ts, *span_b)
        i = j = 0
        total = 0.0
        while i < len(a_list) and j < len(b_list):
            lo = max(a_list[i][0], b_list[j][0])
            hi = min(a_list[i][1], b_list[j][1])
            if hi > lo:
                total += hi - lo
            if a_list[i][1] < b_list[j][1]:
                i += 1
            else:
                j += 1
        return total

    def _quiet_overlap_inner(self, bid: str, start_ts: float, end_ts: float) -> float:
        """[start_ts, end_ts) 里被安静时段吃掉了多少秒（两条来源都算，实现）。

        用途只有一个：continue 的窗口顺延。一段「她回完、对方消失」的窗口如果整段
        落在夜里，它不该在 07:00 之前悄悄过期，而该把被夜吃掉的那段时间还回来
        （issue #3 的建议二）。
        """
        try:
            start_ts = float(start_ts)
            end_ts = float(end_ts)
        except (TypeError, ValueError):
            return 0.0
        if not (math.isfinite(start_ts) and math.isfinite(end_ts)) or end_ts <= start_ts:
            return 0.0
        # v2.0.7：没有对话记录就没有可顺延的窗口，别去走时区换算。
        if start_ts <= 0:
            return 0.0
        total = 0.0
        core_on = bool(getattr(self.cfg, "use_core_clock", True))
        city_offset = self._city_offset.get(SocialEngine._clock_key(self, bid)) if core_on else None
        # 配置窗口用哪个钟必须与 _quiet_state_inner 一致：
        # quiet_clock=core → 她那边；否则 → 插件时区（v2.1.1，默认 UTC+8）。
        mode = normalize_quiet_clock(getattr(self.cfg, "quiet_clock", "local"))
        cfg_offset = city_offset if mode == "core" else self._plugin_tz_offset()
        if cfg_offset is None and mode == "core":
            cfg_offset = self._plugin_tz_offset()
        cfg_span = (int(self.cfg.quiet_start), int(self.cfg.quiet_end), cfg_offset)
        try:
            total += quiet_overlap_seconds(
                start_ts, end_ts, self.cfg.quiet_start, self.cfg.quiet_end, cfg_offset
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 计算安静时段重叠失败: {exc}")
        if core_on and bool(getattr(self.cfg, "quiet_use_core_night", True)):
            window = self._night_windows.get(SocialEngine._clock_key(self, bid))
            if window:
                core_span = (float(window[0]), float(window[1]), city_offset)
                # 两个窗口完全一样时（她也在 UTC+8、也 23–7）只算一次：
                # 相加会把同一段夜算成两段，续聊窗口凭空多顺延一倍。
                if core_span != cfg_span:
                    try:
                        _core_overlap = quiet_overlap_seconds(
                            start_ts, end_ts, float(window[0]), float(window[1]), city_offset
                        )
                        # P3-01：两个窗口只是**部分**重叠时（她 22–6、配置 23–7），
                        # 各自算一遍再相加会把重叠的那段夜算两遍——续聊窗口被多
                        # 顺延一截，用户看到的是「明明聊完了，她还能隔很久接上」。
                        # 减去交集才是「落在任一窗口里」的真实秒数。完全相等时
                        # 上面已经跳过，不会重复减。
                        try:
                            _core_overlap -= SocialEngine._quiet_intersection_seconds(
                                start_ts, end_ts, cfg_span, core_span
                            )
                        except Exception as exc:
                            logger.debug(
                                f"[autonomous_social] 计算安静时段交集失败（按 0 处理）: {exc}"
                            )
                        total += max(0.0, _core_overlap)
                    except Exception as exc:
                        logger.debug(f"[autonomous_social] 计算 Core 夜间重叠失败: {exc}")
        return total

    def _quiet_now(self, bid: str, hour: int) -> bool:
        """兼容旧调用：给定小时算不算安静（配置窗口 + Core 的夜，两条都看）。

        新代码一律用 `_quiet_at(bid, now)`——它自己决定该用哪个时钟，不会再把
        「她那边的小时」当成操作者写的 23→7。
        """
        try:
            if self.cfg.in_quiet_hours(hour):
                return True
        except Exception:
            pass
        return self._core_night_quiet(bid, hour)

    def _pending_window(self) -> float:
        """多久没回算「没接话」：在回复统计窗口基础上至少给半天。"""
        return max(self.cfg.reply_window_hours, PENDING_IGNORE_MIN_HOURS) * 3600

    def _defer_anchor(self, user: Dict[str, Any], prefix: str) -> None:
        """由头/挂事这次没说成：把「最早能再试」往后推，次数用完就作废这件事。

        只写 <prefix>_retry_at 与 <prefix>_tries，锚点 <prefix>_due 和寿命
        <prefix>_expire_at 保持不动。推迟的应该是重试节奏，不是这件事能活多久——
        寿命由 expire_at 单向把守，推迟多少次都拦不住它凉掉。
        """
        try:
            tries = int(user.get(f"{prefix}_tries", 0) or 0) + 1
        except (TypeError, ValueError):
            tries = 1
        if prefix == "loop":
            self._defer_loop(user)
            return
        text = str(user.get(prefix, "") or "")
        if tries > CUE_MAX_TRIES:
            user[prefix] = ""
            user[f"{prefix}_due"] = 0.0
            user[f"{prefix}_expire_at"] = 0.0
            user[f"{prefix}_retry_at"] = 0.0
            user[f"{prefix}_tries"] = 0
            self.state.mark_dirty()
            logger.info(
                f"[autonomous_social] 「{text[:20]}」重试 {CUE_MAX_TRIES} 次仍没发成，作废不再试"
            )
            return
        user[f"{prefix}_retry_at"] = self._time() + CUE_RETRY_DELAY_SECONDS
        user[f"{prefix}_tries"] = tries
        self.state.mark_dirty()

    def _defer_loop(self, u: Dict[str, Any]) -> None:
        """回访没发成：只推**最紧要那一件**的重试节奏，别把整叠都推后。

        未完话题现在最多记 5 件（见 state._note_loop），一起推等于一次失手让五件事
        全部再等六小时。
        """
        hits = live_loops(u, self._time(), limit=1)
        if not hits:
            return
        _, _, item = hits[0]
        try:
            tries = int(_num(item.get("tries"))) + 1
        except (TypeError, ValueError):
            tries = 1
        if tries > CUE_MAX_TRIES:
            self._drop_loop(u, str(item.get("about", "")))
            logger.info(
                f"[autonomous_social] 「{str(item.get('about', ''))[:20]}」"
                f"重试 {CUE_MAX_TRIES} 次仍没问出去，这件不再问了"
            )
            return
        item["tries"] = tries
        item["retry_at"] = self._time() + CUE_RETRY_DELAY_SECONDS
        u["loops"] = loop_entries(u)
        # 平铺字段跟着最新那条走：盘上仍然是老结构的读者（以及诊断）看到的同一个值
        newest = u["loops"][0] if u["loops"] else None
        u["loop"] = str(newest.get("about", "")) if newest else ""
        u["loop_due"] = _num(newest.get("due")) if newest else 0.0
        u["loop_expire_at"] = _num(newest.get("expire_at")) if newest else 0.0
        u["loop_retry_at"] = _num(newest.get("retry_at")) if newest else 0.0
        u["loop_tries"] = int(_num(newest.get("tries"))) if newest else 0
        self.state.mark_dirty()

    @staticmethod
    def _drop_loop(u: Dict[str, Any], about: str) -> None:
        """把某一件事从未完话题里拿掉。"""
        kept = [
            i for i in loop_entries(u)
            if str(i.get("about", "")).strip() != str(about or "").strip()
        ]
        u["loops"] = kept
        newest = kept[0] if kept else None
        u["loop"] = str(newest.get("about", "")) if newest else ""
        u["loop_due"] = _num(newest.get("due")) if newest else 0.0
        u["loop_expire_at"] = _num(newest.get("expire_at")) if newest else 0.0
        u["loop_retry_at"] = 0.0
        u["loop_tries"] = 0

    def _closer_marker(self, u: Dict[str, Any], sent_ts: float) -> float:
        """记下「这条主动消息是冲谁去的」，供收场判断用。

        `threads.closer_reason` 拿这个值跟 `last_sent` **按等值**比较
        （`closer_for == sent` 就认为这条已经收过场了），所以两边必须是同一个数。
        `last_sent` 由 `state.record_outgoing` 自己取一次时钟写下，而 `sent_ts` 是
        发送前在 `_speak_inner` 里另取的一次——两次取时钟可能差一个 tick（Windows 上
        粗粒度时钟尤其容易），一差等值守卫就失效，同一条消息会被反复当成「该收场」
        的候选。所以统一以刚落盘的 `last_sent` 为准，取不到才退回 `sent_ts`。
        """
        return _num(u.get("last_sent")) or sent_ts

    @staticmethod
    def _is_unreachable_error(err: str) -> bool:
        """平台是不是明说「这个人发不了」（非好友 / 已注销）。

        只看平台抛出的错误文本，插件自己造的那句「未找到匹配的会话平台」不算——
        它对任何一种 send_message 失败都会说一遍，匹配它等于把平台故障全归给用户。
        """
        low = str(err or "").lower()
        return any(m.lower() in low for m in _PEER_UNREACHABLE_MARKERS)

    @staticmethod
    def _is_permanent_dead_error(err: str) -> bool:
        """平台是不是明说「这个目标已经不存在了」（不是好友 / 已被移出群聊）。

        与 `_is_unreachable_error` 的区别在**处置**：那个给 24 小时隔离，
        这个给永久隔离。判据本身 superset 了它——好友侧的字样两边都收。
        见 `_PERMANENT_DEAD_MARKERS` 的注释。

        静态方法、且转调模块级函数：调用点有的只装配了部分依赖
        （测试桩只塞 `_is_unreachable_error`），缺了它也不该让分类整条抛穿。
        """
        return _permanent_dead(err)

    # 拦截理由 → 稳定分类。
    #
    # 为什么要这个：以前九道闸各返回一句中文，只逐人 log 一行。跑完一轮如果一条
    # 都没发出去，从指标里看不出**是哪道防线在起作用**——只知道「否决了 4 次」，
    # 不知道是「刚聊上」「冷却没到」还是「她说此刻不该说」。于是阈值调不动：
    # 凭感觉调，改完也不知道有没有用。
    #
    # 用**子串**匹配而不是给每道闸加个 code：闸有九道、散在三个方法里，逐个加 code
    # 意味着以后新增闸的人很容易忘；集中在这里，漏了新闸只会多出一个「其它」，
    # 不会静默丢掉。
    #
    # 刻意用「包含」而不是「开头匹配」：理由文本是人话，会变。写死前缀的话
    # 「现在是安静时段」改一个字就掉进「其它」——踩过一次。
    _BLOCK_CATEGORIES = (
        ("刚聊上", "刚聊上"),
        ("不久前才说过话", "刚聊过"),
        ("还没回", "没被接住"),
        ("护栏冷却", "冷却未过"),
        ("决定不说", "刚跳过"),
        ("要去睡", "TA要睡了"),
        ("作息", "作息时间"),
        ("安静时段", "安静时段"),
        ("太累", "她太累"),
        ("正在睡", "她在睡"),
        ("没有可用的会话来源", "投不出"),
        ("发送侧熔断", "发送熔断"),
        ("没有由头", "没由头"),
        # v1.28.9 的真回避：对方连着几天没开口，她全面停发。单列一类，否则它会落进
        # 「其它」——而这条恰恰是主人最想知道的那种「她为什么突然不说话了」。
        ("没开口", "TA没开口"),
    )

    @classmethod
    def _block_category(cls, reason: str) -> str:
        text = str(reason or "").strip()
        if not text:
            return "未说明"
        # 长短语排前面：「刚想过一次决定不说」和「刚跳过」都要命中，
        # 顺序反了会被短的那个先吃掉。
        for needle, key in sorted(cls._BLOCK_CATEGORIES, key=lambda kv: -len(kv[0])):
            if needle in text:
                return key
        return "其它"

    # 关系档的分界。`interest` 是插件自己算的「这个人在我心里有多重要」
    # （好感 + 互动量 + 接不接话 + 冷落衰减），已经在 `settle_minds` 里写进
    # `u["interest"]`，所以拿它排序不额外花钱。
    #
    # 分 6 档而不是直接用连续值：直接用连续值等于「按好感精确排名」，
    # 高分那几个人会把低分的人彻底饿死——那正是要避免的。分档让**同档内**
    # 仍然是纯粹的轮转。
    _REL_BUCKETS = (0.20, 0.32, 0.45, 0.58, 0.72)

    @classmethod
    def _relation_bucket(cls, user: Dict[str, Any]) -> int:
        try:
            # 不能用 `or 0.35`：`0.0` 是个**读得出来的值**（`interest` 的正规下限是
            # 0.05，但手改/旧版迁移可能写成 0.0），而 `0.0 or 0.35` 会把它当成
            # 「没这个字段」抬到默认档——一个本该最边缘的人被排到中档，间隔反而更短。
            raw = user.get("interest")
            # 同理不能放 nan 进来：`iv < floor` 对 nan 恒假，循环走完直接落到
            # `return len(_REL_BUCKETS)`——一个读不出来的在意度被抬到**最高**档，
            # 比「缺失」还激进。nan 归到与缺失同一个默认值。
            iv = 0.35 if raw is None or raw == "" else _num(raw, 0.35)
        except (TypeError, ValueError):
            iv = 0.35
        for idx, floor in enumerate(cls._REL_BUCKETS):
            if iv < floor:
                return idx
        return len(cls._REL_BUCKETS)

    def _count_block(self, reason: str) -> None:
        """记一次「本来要发但没发」。同一轮里反复撞同一道闸会重复计——"""
        cat = self._block_category(reason)
        # 用 `blocked_reasons` 这个已有字段：它从 v1.x 就声明在初始 metrics 里、
        # 注释写着「各闸门各拦下多少」，但**从来没有代码写过它**——一个空壳。
        # 这次把它填上，不再另起一个名字。
        table = self._m.setdefault("blocked_reasons", {})
        table[cat] = int(table.get(cat, 0) or 0) + 1
        # 同一个原因再记一份「本次运行」的。两份的口径不同，面板上必须分开念：
        # 只有累计那份的话，重启后「安静时段 900 次」会一直挂在那儿，看着像今天。
        run = self._m.setdefault("blocked_reasons_run", {})
        run[cat] = int(run.get(cat, 0) or 0) + 1

    def _note_decision(self, uid: str, text: str) -> None:
        """C2：把一次决策（发了 / 没发）记进最近 24h 时间线，面板上看得到她都在想什么。"""
        try:
            now = self._time()
        except Exception:
            return
        rows = self._m.get("timeline")
        if not isinstance(rows, list):
            rows = []
        cutoff = now - 24 * 3600.0
        kept = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            try:
                if _num(r.get("t", 0) or 0) >= cutoff:
                    kept.append(r)
            except (TypeError, ValueError):
                continue
        kept.append({"t": round(now, 1), "uid": str(uid or ""), "text": str(text or "")[:80]})
        if len(kept) > 15:
            del kept[:-15]
        self._m["timeline"] = kept

    # ─── 闸门原因码（v2.1.3）─────────────────────────────
    #
    # 每个「没发出去」都要能回放：哪一刻、被哪道闸、什么码。以前只有一句中文，
    # 机器侧只能靠 `_block_category` 做子串猜分类——文案改一个字就掉进「其它」。
    # 这里给每道闸一个下划线小写英文码，与中文文案**并列**：对外元组形状与文案
    # 逐字不变（老调用方和测试不受影响），码只写进 trace 与计数。

    def _gate_day_of(self, ts: float) -> str:
        """把时刻折成自然日（插件/角色时区，不是宿主时区）。"""
        # P3-02：面板上的「今天被拦了几次」原来按宿主时区切日。服务器跑在 UTC 时，
        # 中国用户 08:00 之前看到的「今天」其实还是昨天；而安静时段、作息这些闸门
        # 都按插件时区（或 Core 城市）算，两边对不上会让人以为计数丢了。
        # bid 传空 → 走插件时区；没有插件时区时 _moment_of 会退回本机。
        try:
            return self._moment_of("", float(ts)).strftime("%Y-%m-%d")
        except (TypeError, ValueError, OSError, OverflowError):
            # 时区换算失败也不能让「跨日清零」整段停摆：退回旧口径，至少计数会掉。
            try:
                return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
            except (TypeError, ValueError, OSError, OverflowError):
                return ""

    def _gate_roll_day(self, now: float) -> None:
        """跨自然日就把计数清零。

        不清的话「今天被拦了 37 次」会一直挂在那儿、跨零点也不掉，面板上的
        「今天」就永远在撒谎。
        """
        day = self._gate_day_of(now)
        if not day:
            return
        # 只有「确实知道上一天是哪天」时才清：_gate_day 为空说明这份计数没有
        # 归属日期（刚启动、或读侧把坏数据跳过了），清掉等于把当天的账抹了。
        if self._gate_day and day != self._gate_day:
            self._gate_counts = {}
        self._gate_day = day

    def _load_gate_state(self) -> None:
        """从 state.json 顶层接回 trace 与当天计数（读侧全容错）。

        状态文件可能被手改、被旧版本写坏、被别的进程截断：任何形状不对的条目
        都直接跳过，绝不能让插件在加载时抛——那等于整个社交功能起不来。
        """
        try:
            data = getattr(self.state, "data", None)
            if not isinstance(data, dict):
                return
            raw_trace = data.get("_gate_trace")
            if isinstance(raw_trace, list):
                kept = []
                for row in raw_trace[-GATE_TRACE_PERSIST:]:
                    if not isinstance(row, dict):
                        continue
                    code = row.get("code")
                    if not isinstance(code, str) or not code:
                        continue
                    _raw_at = row.get("at")
                    # 时间戳不是数字的条目没法放进「最近 24 小时」，也不该被
                    # 悄悄当成 0（那会让它在窗口里恒久存在或恒久消失）。
                    if isinstance(_raw_at, bool) or not isinstance(_raw_at, (int, float)):
                        continue
                    at = float(_raw_at)
                    detail = row.get("detail")
                    kept.append(
                        {
                            "code": code[:40],
                            "text": str(row.get("text") or "")[:200],
                            "at": at,
                            "detail": detail if isinstance(detail, dict) else {},
                        }
                    )
                self._gate_trace.extend(kept)
            raw_counts = data.get("_gate_counts")
            if isinstance(raw_counts, dict):
                day = str(raw_counts.get("day") or "")
                today = self._gate_day_of(self._time())
                if day and day == today and isinstance(raw_counts.get("counts"), dict):
                    self._gate_day = day
                    clean: Dict[str, int] = {}
                    for key, value in raw_counts["counts"].items():
                        if not isinstance(key, str) or not key:
                            continue
                        try:
                            n = int(value)
                        except (TypeError, ValueError):
                            continue
                        if n > 0:
                            clean[key[:40]] = n
                    self._gate_counts = clean
                elif today:
                    # 昨天那份不再冒充「今天」；trace 里的明细还留着，回放仍可用。
                    self._gate_day = today
        except Exception as exc:  # pragma: no cover - 状态坏掉时按空处理
            logger.debug(f"[autonomous_social] 接回闸门原因码失败（按空处理）: {exc}")

    def _persist_gate_state(self) -> None:
        """把 trace/计数同步进 state.json 的内存数据，交给现有 flush/save 落盘。

        不在这里直接写盘：`_blocked` 跑在发送路径上，每个被拦下的候选都同步
        fsync 一次会把事件循环拖住；状态层本来就是「标脏 + 周期性 flush」。
        """
        try:
            data = getattr(self.state, "data", None)
            if not isinstance(data, dict):
                return
            rows = list(self._gate_trace)
            if len(rows) > GATE_TRACE_PERSIST:
                rows = rows[-GATE_TRACE_PERSIST:]
            data["_gate_trace"] = rows
            data["_gate_counts"] = {"day": self._gate_day, "counts": dict(self._gate_counts)}
            self.state.mark_dirty()
        except Exception as exc:  # pragma: no cover - 记账失败不影响发送判定
            logger.debug(f"[autonomous_social] 记录闸门原因码失败: {exc}")

    def _record_gate(
        self, code: str, text: str, detail: Optional[Dict[str, Any]] = None
    ) -> None:
        """记一次「被这道闸拦下」。**永不抛**：拦下这件事本身比记账重要。"""
        try:
            now = self._time()
            self._gate_roll_day(now)
            _code = str(code or "").strip()[:40] or "unspecified"
            self._gate_trace.append(
                {
                    "code": _code,
                    "text": str(text or "")[:200],
                    "at": now,
                    "detail": dict(detail or {}),
                }
            )
            self._gate_counts[_code] = int(self._gate_counts.get(_code, 0) or 0) + 1
            self._persist_gate_state()
            # v4.1.0：拦下的同时落一条人话裁决（/asc 为什么 读它）。
            # 写在这里而不是每个调用点：所有闸门都经过 _record_gate，以后新加的
            # 闸门自动有记录，不会再出现「新加一道闸，它拦人的理由查不到」。
            # 这一步失败只丢一条记录，不影响「已经拦下」这个事实。
            SocialEngine._intent_trace(self, "blocked", code=_code, detail=str(text or ""))
        except Exception as exc:  # pragma: no cover - fail-open
            logger.debug(f"[autonomous_social] 记录闸门原因失败: {exc}")

    def _intent_trace(
        self,
        action: str,
        *,
        code: str = "",
        detail: str = "",
        text: str = "",
        intent: Optional[str] = None,
        category: Optional[str] = None,
        score: Optional[float] = None,
        bid: str = "",
        uid: str = "",
        umo: str = "",
    ) -> None:
        """把这一次裁决写进中文记录表。**永不抛**，也永不改变判定。

        v4.1.0：`_gate_trace` 只够机器看（64 条、只有码和内部文案），
        用户要的是「最近 20 条，每条一句人话」。这里把当时的主体（bid/uid/umo/
        由头）一并落下去，查询时才能按人过滤。
        """
        try:
            ctx = getattr(self, "_intent_ctx", None) or {}
            _bid = bid or str(ctx.get("bid") or "")
            _uid = uid or str(ctx.get("uid") or "")
            # 没有对象就没有「对谁发的」这件事：群聊路径与探针不记，
            # 否则记录表会被一串没有 uid 的空行冲满，真正要看的 20 条被挤掉。
            if not _uid:
                return
            intent_record.record(
                self.state,
                action=action,
                bid=_bid,
                uid=_uid,
                umo=umo or str(ctx.get("umo") or ""),
                intent=(str(ctx.get("intent") or "") if intent is None else str(intent)),
                category=(
                    str(ctx.get("category") or "") if category is None else str(category)
                ),
                score=(ctx.get("score") if score is None else score),
                code=code,
                detail=detail,
                text=text,
            )
        except Exception as exc:  # pragma: no cover - 记账失败不影响发送
            logger.debug(f"[autonomous_social] 记录裁决失败: {exc}")

    def _blocked(self, code: str, text: str, **detail: Any) -> Tuple[bool, str]:
        """记一道闸并返回 `(False, 原文案)`。

        对外契约**一个字都不改**：调用点原来是 `return False, "..."`，换成
        `return _gate_blocked(self, "码", "...")` 后返回值逐字相同，上层 `if not ok`
        与老测试完全不受影响；码只给机器看。
        """
        self._record_gate(code, text, detail)
        return False, text

    def _note_blocked(self, code: str, text: str, **detail: Any) -> None:
        """只记账、不改变返回值——给返回三元组的路径用（形状不能改）。"""
        self._record_gate(code, text, detail)

    def gate_report(self, hours: float = GATE_REPORT_HOURS) -> Dict[str, Any]:
        """最近 N 小时「没发出去」的原因码排行（状态页/容器侧直接读）。

        口径：窗口内的排行从 `_gate_trace` 数——环形缓冲只有 64 条，是**样本**
        不是全量；`counts_today` 是当天全量计数。trace 被冲掉（刚重启、被别的
        事件挤掉）时退回当天计数，至少不会显示成「一道闸都没拦过」。
        """
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            hours = GATE_REPORT_HOURS
        if not math.isfinite(hours) or hours <= 0:
            hours = GATE_REPORT_HOURS
        try:
            now = self._time()
        except Exception:  # pragma: no cover - 时间源坏掉时按 0 算窗口
            now = 0.0
        self._gate_roll_day(now)
        cutoff = now - hours * 3600.0
        top: Dict[str, int] = {}
        window_rows: List[Dict[str, Any]] = []
        for row in self._gate_trace:
            try:
                at = float(row.get("at", 0) or 0)
            except (TypeError, ValueError):
                continue
            # 未来时间（墙钟回拨）不算进窗口，否则「最近 24 小时」会被一条脏数据撑满。
            if at < cutoff or at > now + 300.0:
                continue
            code = str(row.get("code") or "")
            if not code:
                continue
            top[code] = top.get(code, 0) + 1
            window_rows.append(row)
        ranked = sorted(top.items(), key=lambda kv: (-kv[1], kv[0]))
        # v3.1.0：同目标撞车单独成行（用户要求），不参与前 8 排行——它是多角色
        # 机制的核心验收指标，不能靠「挤进前 8」才被看见。
        _st_code = "private_same_target_gap"
        ranked = [(k, v) for k, v in ranked if str(k) != _st_code]
        # 只有 trace 一条都没有（刚重启、缓冲被清）时才退回当天计数；trace 里有
        # 数据但都落在窗口外，说明「最近 N 小时确实没被拦过」，不能拿旧账充数。
        if not ranked and not self._gate_trace and self._gate_counts:
            ranked = sorted(
                ((k, int(v or 0)) for k, v in self._gate_counts.items()),
                key=lambda kv: (-kv[1], kv[0]),
            )
        # v3.0.2：群聊侧现在也记账（码统一带 group. 前缀），单列一份给群状态页，
        # 免得「群为什么没说话」被私聊面的几百次拦截淹掉。
        group_ranked = [(k, v) for k, v in ranked if str(k).startswith("group.")]
        group_today = {
            k: int(v or 0)
            for k, v in self._gate_counts.items()
            if str(k).startswith("group.")
        }
        # v3.0.3：心流接话单独一档。心流被拦的码是 group.flow_binding /
        # group.flow_isolated / group.flow_cross_bot_gap / group.flow_quota，
        # 不单列就会混进破冰的 group.binding 里，看不出「有人说话时她为什么没接」。
        flow_ranked = [(k, v) for k, v in ranked if str(k).startswith("group.flow_")]
        flow_today = {
            k: int(v or 0)
            for k, v in self._gate_counts.items()
            if str(k).startswith("group.flow_")
        }
        return {
            "window_hours": round(hours, 1),
            "day": self._gate_day,
            "top": [[code, int(cnt)] for code, cnt in ranked[:8]],
            "top_group": [[code, int(cnt)] for code, cnt in group_ranked[:8]],
            "counts_today": {k: int(v or 0) for k, v in self._gate_counts.items()},
            "counts_today_group": group_today,
            "total_today": sum(int(v or 0) for v in self._gate_counts.values()),
            "total_today_group": sum(group_today.values()),
            "top_flow": [[code, int(cnt)] for code, cnt in flow_ranked[:8]],
            "counts_today_flow": flow_today,
            "total_today_flow": sum(flow_today.values()),
            "same_target": self._same_target_snapshot(),
            "trace_size": len(self._gate_trace),
            "recent": [dict(r) for r in window_rows[-8:]],
        }

    def _same_target_snapshot(self) -> Dict[str, Any]:
        """v3.1.0：同目标撞车（private_same_target_gap）单独一档的快照。

        为什么不并进前 8 排行：这是多角色机制的核心验收指标，60 秒窗口里本来
        就少，碰上 awaiting_reply 这类大户就会被挤出去，于是「发生了但没被解释」
        和「根本没发生」在页面上长得一模一样。单列以后两者能分开。

        只读：只读 _gate_counts / _gate_trace 与配置，不改任何状态。
        """
        code = "private_same_target_gap"
        try:
            today = int(self._gate_counts.get(code, 0) or 0)
        except (TypeError, ValueError):
            today = 0
        try:
            gap = int(getattr(self.cfg, "private_same_target_gap_seconds", 0) or 0)
        except (TypeError, ValueError):
            gap = 0
        last: Dict[str, Any] = {}
        for row in reversed(list(self._gate_trace)):
            if str(row.get("code") or "") != code:
                continue
            last = dict(row)
            break
        return {"today": today, "gap_seconds": gap, "last": last}

    def _same_target_lines(self, gr: Optional[Dict[str, Any]] = None) -> List[str]:
        """v3.1.0：状态页里「同目标撞车」那几行（单列，不参与前 8 排行）。

        三种状态必须分得开，否则又回到「看不出来是没发生还是没这功能」：
        - 关着（private_same_target_gap_seconds = 0）→ 明说已关闭；
        - 开着但今天 0 次 → 明说「今天还没有」，并解释这意味着没发生同目标竞争；
        - 有过 → 计数 + 最近一次的原文与目标 uid。
        """
        snap: Dict[str, Any] = {}
        if isinstance(gr, dict) and isinstance(gr.get("same_target"), dict):
            snap = gr.get("same_target") or {}
        else:
            snap = self._same_target_snapshot()
        try:
            gap = int(snap.get("gap_seconds", 0) or 0)
            today = int(snap.get("today", 0) or 0)
        except (TypeError, ValueError):
            gap, today = 0, 0
        head = "  同目标撞车（private_same_target_gap）："
        if gap <= 0:
            return [head + "已关闭（0 = 不防撞车）"]
        if today <= 0:
            return [head + "今天还没有（没发生两个角色同时找同一个人）"]
        lines = [head + f"今日 {today} 次（单列，不参与上面的排行）"]
        last = snap.get("last") or {}
        if isinstance(last, dict) and last:
            txt = SocialEngine._squash(last.get("text"), 80)
            at = _num(last.get("at") or 0.0)
            ago = ""
            try:
                now = self._time()
                if at > 0 and now >= at:
                    _s = now - at
                    if _s < 60:
                        ago = "刚刚"
                    elif _s < 3600:
                        ago = f"{int(_s / 60)} 分钟前"
                    else:
                        ago = f"{_s / 3600.0:.1f} 小时前"
            except Exception:  # pragma: no cover - 时间源坏掉时不显示时间
                ago = ""
            lines.append(f"    最近一次（{ago}）：{txt}" if ago else f"    最近一次：{txt}")
            detail = last.get("detail") if isinstance(last.get("detail"), dict) else {}
            tuid = str((detail or {}).get("uid") or "")
            if tuid:
                lines.append(f"    目标：{tuid}")
        return lines

    def timeline_text(self) -> str:
        """C2：最近 24h 的决策时间线（最新在后，只取最后 10 条）。"""
        rows = self._m.get("timeline")
        if not isinstance(rows, list) or not rows:
            return "  最近 24 小时还没有决策记录"
        now = self._time()
        lines = ["  最近 24 小时："]
        for r in rows[-10:]:
            if not isinstance(r, dict):
                continue
            try:
                ago = max(0, int((now - _num(r.get("t", now) or now)) / 60))
            except (TypeError, ValueError):
                ago = 0
            lines.append(f"    {ago} 分钟前 · {r.get('text', '')}")
        return "\n".join(lines)

    def _account_scope(self, bid: str, instance: str, **kwargs: Any):
        """Task-local state address; awaiting a provider never changes it."""
        scope = getattr(getattr(self, "state", None), "user_scope", None)
        return scope(bid, instance, **kwargs) if callable(scope) else nullcontext()

    def command_scope(self, event: Any, bid: str, **kwargs: Any):
        return SocialEngine._account_scope(self, bid, identity.session_instance(_event_umo(event)), **kwargs)

    def _account_platform(self, bid: str) -> str:
        platform = getattr(getattr(self, "state", None), "current_platform", None)
        return str(platform(bid) or "") if callable(platform) else ""

    def _account_scopes(self) -> List[Tuple[str, str]]:
        scopes = getattr(self.state, "iter_account_scopes", None)
        if callable(scopes):
            return list(scopes())
        bots = self.state.data.get("bots", {}) or {}
        return [(str(bid), "") for bid, row in bots.items() if isinstance(row, dict)]

    def _record_persona(self, bid: str, uid: str, u: Optional[Dict[str, Any]] = None) -> str:
        if isinstance(u, dict) and "__persona_id" in u:
            return str(u.get("__persona_id") or "")
        get_id = getattr(getattr(self, "state", None), "persona_id_for_user", None)
        return str(get_id(bid, uid) or "") if callable(get_id) else ""

    def _care_route(self, bid: str, uid: Any, u: Optional[Dict[str, Any]]) -> str:
        cfg = getattr(self, "cfg", None)
        raw = getattr(cfg, "special_care_targets", None)
        if not raw or not getattr(cfg, "special_care_enabled", True):
            return "unbound"
        if not isinstance(u, dict):
            u = {}
        instance = identity.session_instance(u.get("umo")) or SocialEngine._account_platform(self, bid)
        return identity.care_route(raw, bid=str(bid or ""), uid=str(uid or ""), instance=instance,
                                   persona_id=SocialEngine._record_persona(self, bid, str(uid), u))

    def _route_reason(self, bid: str, uid: str, u: Dict[str, Any]) -> Tuple[str, str]:
        if not identity.usable_account(bid):
            return "unconfirmed_account", "历史占位账号不能主动发送"
        route = SocialEngine._care_route(self, bid, uid, u)
        if route == "conflict":
            return "care_target_conflict", "定向特别关心配置冲突，不猜由哪个角色开口"
        if route == "other":
            return "care_target_other", "定向特别关心由其他账号或人格负责"
        return "", ""

    def _live_private_user(self, bid: str, uid: str) -> Optional[Dict[str, Any]]:
        lookup = getattr(self.state, "find_user", None)
        row = lookup(bid, uid) if callable(lookup) else self.state.user(bid, uid)
        return row if isinstance(row, dict) else None

    def _user_lock(self, bid: str, uid: str) -> asyncio.Lock:
        # 同账号同实例的入站、回复、发送共享一把短锁；不同实例互不阻塞。
        key = (str(bid or ""), SocialEngine._account_platform(self, bid), str(uid or ""))
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    @staticmethod
    def _platform_problem(err: str) -> bool:
        """错误是不是平台/配置层面的（不支持主动消息、适配器未就绪等）。"""
        low = str(err or "").lower()
        return any(m.lower() in low for m in _PLATFORM_UNAVAILABLE_MARKERS)

    def gate_reason(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        body: Optional[Dict[str, Any]] = None,
    ) -> str:
        """规则闸门：这些情况下就算念头攒满了也不该发。返回原因，空串表示可以发。

        只把「用常识就能看出来不对」的情况拦掉（便宜又快）；真正需要品味的「现在说
        这句到底合不合适」交给模型的 decide()。
        """
        # v3.0.8：角色联系权限矩阵放在所有关系闸之前——主人明说「这个角色不许主动
        # 找这个人」时，后面那些「特别关心放宽」「作息允许」都不该把它翻回来。
        _care_code, _care_text = SocialEngine._care_policy_gate(self, bid, uid, u)
        if _care_text:
            return _care_text
        _route_code, route_text = SocialEngine._route_reason(self, bid, uid, u)
        if _route_code:
            return route_text
        # 特别关心（v1.28.17）：这些闸门是给「普通关系」防打扰的；名单里的人已经
        # 被主人点名「多找 TA」，睡眠/静音/冷落等待/冷却都该让路。只保留对方侧的
        # 硬事实：TA 自己的作息明确说这个点不玩手机。
        #
        # P2-01：`special_care_ignore_quiet=False` 时**不**豁免睡眠/安静时段——
        # README 承诺「关掉则只放宽间隔与追问」，深夜把她爱的人叫醒不是「放宽间隔」。
        if SocialEngine._special_care_now(self, uid, u, bid=bid):
            _waive_quiet = SocialEngine._special_care_ignore_quiet_on(self)
            try:
                hour = self._moment_of(bid, now).hour
            except Exception as exc:
                hour = 0
                logger.debug(f"[autonomous_social] gate_reason 取本地小时失败: {exc}")
            if not _waive_quiet and _body_asleep(body):
                return "她正在睡觉"
            # v4.0.0：作息不再是「这个点不能说话」的硬闸（见普通分支同处的说明）。
            # 这里只留一行排障日志，把 hour 用掉。
            logger.debug(f"[autonomous_social] 特别关心 gate 参考小时 {hour}（作息不拦）")
            # 放宽的是「对方没动静 / 她在睡 / 安静时段」，**不是**「你刚说完她插一句」。
            # 线上反馈的「接不上话、纯瞎发」有一半是这条：人还在聊，新话题就顶上来了。
            seen = _num(u.get("last_seen", 0) or 0)
            if seen > 0 and now - seen < HOT_CHAT_THRESHOLD:
                return "刚聊上，不插话"
            if now - seen < self.cfg.recent_talk_minutes * 60:
                return "不久前才说过话，再另起一句很突兀"
            if sleep_signal(u, now):
                return "TA 说过要去睡了，这时发过去不合适"
            if not _waive_quiet and SocialEngine._quiet_at(self, bid, now):
                return "现在是安静时段"
            return ""
        # 身体在睡就不是「概率打折」的问题：把人从睡梦中叫醒闲聊不是拟人，是打扰。
        # 作息与安静时段同样的教训：这类东西做成权重会漏，必须是闸。
        if _body_asleep(body):
            return "她正在睡觉"
        # 对方连着几天没开口、她这期间还在主动发 → 全面停发，等对方先开口。
        # 与下面「刚聊上 / 不久前才说过话」是两回事：那些是节奏护栏（别打断），
        # 这一条是「人家压根不理你」——再发就是追着一个不回话的人。
        _avoid = SocialEngine._avoidance_note(self, u, now)
        if _avoid:
            return _avoid
        # C5/D4：Core 那边的情绪也参与——她正在冷静期就不找这个人；
        # 对这个人的气还没消（攻击性远高于基线）也不找。
        snap = None
        if not SocialEngine._facade_only(self):
            try:
                snap = SocialEngine._core_snapshot(self, bid, uid)
            except Exception as exc:
                logger.debug(f"[autonomous_social] gate_reason 读 Core 快照失败: {exc}")
        if isinstance(snap, dict):
            mood = snap.get("mood") if isinstance(snap.get("mood"), dict) else {}
            try:
                cool_until = _num(mood.get("cool_no_proactive_until", 0.0) or 0.0)
            except (TypeError, ValueError):
                cool_until = 0.0
            if cool_until > now:
                return "她还在为之前的事生这个人的气"
            try:
                aggr = _num(mood.get("aggression", 0.0) or 0.0)
                # 基线不能写成 `mood.get(...) or aggr`：基线**正常就是 0**（她平时没在生谁
                # 的气），而 `0.0 or aggr` 会把它当成「Core 没报基线」，于是 base 变成当前值、
                # 差值恒为 0——「气还没消」这道闸永远不会成立。同 `_relation_bucket` 的老账：
                # 只有「缺失」才回退，`0.0` 是个读得出来的值。
                raw_base = mood.get("base_aggression")
                base_aggr = aggr if raw_base is None or raw_base == "" else _num(raw_base, aggr)
            except (TypeError, ValueError):
                aggr = base_aggr = 0.0
            if aggr - base_aggr >= 10.0:
                return "她这会儿对这个人的气还没消"
        # 「累」的闸不在这里，而在 `_speak`：那里才是所有开口的唯一收口。
        # 放这儿只挡住了有由头的那一路（实测 61 条里过了 57 条）。
        seen = _num(u.get("last_seen", 0) or 0)
        if now - seen < HOT_CHAT_THRESHOLD:
            return "刚聊上，不插话"
        if now - seen < self.cfg.recent_talk_minutes * 60:
            return "不久前才说过话，再另起一句很突兀"
        if str(u.get("pending_result", "") or "") == "waiting":
            return "上一条主动发的还没回，现在再发就是追着说"
        if now - _num(u.get("last_sent", 0) or 0) < self.cfg.user_cooldown_minutes * 60:
            return "护栏冷却未过"
        if now - _num(u.get("last_skip_at", 0) or 0) < self.cfg.skip_cooldown_minutes * 60:
            return "刚想过一次决定不说，缓缓"
        if sleep_signal(u, now):
            return "TA 说过要去睡了，这时发过去不合适"
        # 念头攒满了也得看一眼表：这个点对方多半不在线，那就把话留着，等到合适的点再说
        # P3-03：同一个函数上半段（特别关心分支）早就用 try/except 兜住了 _moment_of，
        # 普通分支却是裸调用——时钟/时区配置坏掉时这里会把「不该发」的判定整个抛穿，
        # 冒到 speak() 的 except BaseException，变成一条「发送任务异常」。兜住后按
        # 「不知道几点」处理：宁可少拦这一条（作息闸不生效），也别让整轮任务炸掉。
        try:
            hour = self._moment_of(bid, now).hour
        except Exception as exc:
            hour = 0
            logger.debug(f"[autonomous_social] gate_reason 取本地小时失败: {exc}")
        # v4.0.0：作息画像不再是一道硬闸。
        #
        # 原来这里命中 RHYTHM_OFF 就 return，一条都不发——可样本只有 4 条时，
        # 「对方只在晚上回我」会被当成「白天绝对不在线」，白天全部拦掉；
        # 而用户看到的只是「她白天从来不说话」，还会以为插件坏了。
        # 作息仍然有用，但它该影响的是**念头攒多快**（desire.settle 的 rhythm 系数，
        # OFF=0.48，等于把冲动压到一半），不是「能不能说」。
        logger.debug(f"[autonomous_social] gate 参考小时 {hour}（作息不拦）")
        if SocialEngine._quiet_at(self, bid, now):
            return "现在是安静时段"
        return ""

    def thread_gate(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        body: Optional[Dict[str, Any]] = None,
        kind: str = "",
    ) -> str:
        """接话的闸门。与 gate_reason 的区别只有一处：不管 recent_talk。

        真人追问恰恰发生在「刚聊完」之后，拿「不久前才说过话」去挡它，等于把
        这条路径永远堵死。同理不查对方作息：TA 几分钟前还在说话，这个点肯定醒着。

        `kind` 只有 continue 一个特例：**它也不查 recent_talk**。理由不是「追问特殊」，
        而是 continue 的定义就是「她回完、对方消失」——它本来就发生在一次对话之后；
        而 recent_talk 的上限能配到 12 小时（RECENT_TALK_MAX=720），拿它挡 continue
        等于让这条路径在那种配置下永远不成立（默认 0 分钟配 continue 起点 2 分钟，
        平时碰不到，但不能靠默认值活着）。
        """
        _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
        # P2-01：特别关心只在 `special_care_ignore_quiet=True` 时豁免睡眠/安静时段；
        # 关掉时只放宽间隔与追问，硬闸照常生效。
        _waive_quiet = _sc and SocialEngine._special_care_ignore_quiet_on(self)
        if not _waive_quiet:
            if _body_asleep(body):
                return "她正在睡觉"
        if not _sc:
            _avoid = SocialEngine._avoidance_note(self, u, now)
            if _avoid:
                return _avoid
            # 「刚聊过」也要拦。追问与「在吗」都是**接续型**——对方刚说完话就追一句
            # 是打断。对方一小时一条「在吗」，她每两小时（最小间隔一过）追问一次，
            # 7 天 44 次。
            if kind != "continue" and now - _num(u.get("last_seen", 0) or 0) < self.cfg.recent_talk_minutes * 60:
                return "刚聊过，不追"
        last_said = self._last_said(u)
        if last_said > 0 and _num(u.get("thread_for", 0) or 0) == last_said:
            return "这段沉默已经接过一回了，再问就是催"
        if now - _num(u.get("thread_at", 0) or 0) < self.cfg.followup_cooldown_minutes * 60:
            return "刚接过一次，给 TA 点时间"
        if not _waive_quiet and SocialEngine._quiet_at(self, bid, now):
            return "现在是安静时段"
        return ""

    @staticmethod
    def _special_care_ignore_quiet_on(engine: Any) -> bool:
        """`special_care_ignore_quiet` 开关（P2-01）：特别关心是否豁免睡眠/安静时段。

        与 `_special_care_now` 配合使用：名单内 **且** 本开关为 True 才豁免。关掉时，
        README 的承诺是「只放宽间隔与追问」——睡眠/安静时段这两道硬闸必须留下，
        否则「关掉静音豁免」只是个骗人的开关（深夜照样把 TA 叫醒）。
        """
        return bool(getattr(getattr(engine, "cfg", None), "special_care_ignore_quiet", False))

    @staticmethod
    def _last_said(u: Dict[str, Any]) -> float:
        """这一段对话里最后一个人说话的时刻。沉默从这一刻算起。"""
        return max(_num(u.get("last_seen", 0) or 0), _num(u.get("last_spoken", 0) or 0))

    def _own_style_texts(self, bid: str, uid: str, now: float, limit: int = 6) -> List[str]:
        """她最近几条**真实出站原话**（conversation 里 dir=="out" + 真发出去的主动消息），供生成侧对齐口吻。

        v2.1.8「声音统一」：人格设定回答的是「她是谁」，但像不像她还取决于最近几条
        回复的句长、语气词、标点习惯。主动消息与正常聊天用的是同一个模型，却经常
        串味（聊天里短短一句，主动消息里一段排比）。这里给她最近几条出站原话当锚。

        v2.2.52「越用越像自己」：limit 4→6，与 generator.OWN_STYLE_SAMPLES 对齐
        （2.2.51 改了那个常量却没同步这里，实际一直只喂 4 条）。样本来自她真实的
        被动回复——那才是「像她本人」的声音；主动消息里的模板腔（一水儿「小雪了…
        亲爱的💕」）不能当学习源，否则越学越腻。真实回复攒得越多，这里喂得越足，
        画像越贴本人，这就是「越用越像自己」。
        """
        try:
            u = self.state.user(bid, uid)
            conv = u.get("conversation") if isinstance(u, dict) else None
        except Exception:
            return []
        if not isinstance(conv, list):
            return []
        try:
            proactive = {
                str(e.get("text", "") or "").strip()
                for e in self.state.recent_proactive(bid, uid, now)
                if isinstance(e, dict)
            }
        except Exception:
            proactive = set()
        out: List[str] = []
        for item in reversed(conv):
            if not isinstance(item, dict):
                continue
            if str(item.get("dir", "") or "") != "out":
                continue
            text = str(item.get("text", "") or "").strip()
            if not text or text in proactive or text in out:
                continue
            out.append(text)
            if len(out) >= max(1, int(limit)):
                break
        return out

    def _thread_windows(self) -> Tuple[float, float, float, float, float, float]:
        """六个时间窗：(能追问, 能问在吗, 最长追到多久, 之前多久内得有过话,
        接话起点, 接话窗口)。

        「得先聊起来」这一条以前取 presence 的三倍（默认 18 分钟）：两个人你一句我一句
        但每句隔半小时，就被判成「没在聊」，追问永远不成立。它该跟「最长追到多久」同量级
        ——要的是「刚才确实在来往」，不是「聊得密」。

        后两个是 v1.28.9 的接话窗口：`continue_enabled` 关掉时都给 0（= 关闭），
        `thread_reason` 拿到 0 就走老路径，与 v1.28.9 逐字一致。
        """
        presence = self.cfg.followup_after_minutes * 60
        probe = min(presence, self.cfg.probe_after_minutes * 60)
        ceiling = self.cfg.followup_max_minutes * 60
        context = max(1800.0, ceiling)
        # `getattr` 兜底：轻量测试桩的 cfg 可能是 SimpleNamespace（没有这两个新键），
        # 缺键时按「关闭」处理，老路径照常跑。
        continue_on = bool(getattr(self.cfg, "continue_enabled", False))
        if continue_on:
            continue_after = max(
                0.0, float(getattr(self.cfg, "continue_after_minutes", 0) or 0) * 60.0
            )
            continue_max = max(
                0.0, float(getattr(self.cfg, "continue_window_hours", 0) or 0) * 3600.0
            )
        else:
            continue_after = continue_max = 0.0
        return probe, presence, ceiling, context, continue_after, continue_max

    @staticmethod
    def _continue_topic(u: Dict[str, Any]) -> str:
        """continue 的「上一次聊到的事」：优先对方最后一句，没有就用她最后一句。

        以前 `about` 一律取 `last_message`；对方没留过话（或只有一条「嗯」）时
        动机是空的，模型只能泛泛来一句「在吗」。换成两句里更具体的那句。
        """
        if not isinstance(u, dict):
            return ""
        peer = str(u.get("last_message", "") or "").strip()
        if peer:
            return peer[:200]
        her = str(u.get("last_spoken_text", "") or "").strip()
        return her[:200]

    def _thread_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[str, Dict[str, Any], str, str, float]]:
        """这个角色名下，谁的那场对话正说断了。返回 (uid, u, 种类, 动机, 沉默秒)。

        挑刚断的那一个：离得越近越像同一场话，隔了两小时再问「在吗」就不成立了。

        `continue_enabled` 是**独立开关**：followup 关掉只是不再追问/问在不在，
        不该把「她回完、对方消失」这条也一起关掉（那是另一件事，用户可能只想关前者）。
        """
        continue_on = bool(getattr(self.cfg, "continue_enabled", False))
        if not self.cfg.followup_enabled and not continue_on:
            return None
        probe, presence, ceiling, context, continue_after, continue_max = self._thread_windows()
        best: Optional[Tuple[float, str, Dict[str, Any], str, str]] = None
        # v2.0.7（卡顿报告 ④）：整轮一个时间预算。安静时段顺延是锦上添花，不该让它
        # 把事件循环占住；超预算就按原窗口判，本轮不再算顺延（logger.debug 记一次）。
        deadline = time.monotonic() + _THREAD_PICK_BUDGET
        budget_warned = False
        for uid, u in self.state.bot(bid).get("users", {}).items():
            if not u.get("umo"):
                continue
            if self.state.is_send_blocked(bid, uid, now):
                continue
            # 先用原窗口判一次：绝大多数人连候选都不是，这一步就够了。
            kind, reason = thread_reason(
                u,
                now,
                probe_after_seconds=probe,
                presence_after_seconds=presence,
                max_seconds=ceiling,
                context_seconds=context,
                presence_floor_seconds=presence,
                continue_after_seconds=continue_after,
                continue_max_seconds=continue_max,
            )
            # v2.0.6（issue #3 建议二）：continue 的窗口被安静时段吃掉多久就还回多久。
            # 一段「她回完、对方消失」的窗口整段落在夜里时，它会在 07:00 之前悄悄
            # 过期，那句该接的话就永远接不上了。把被夜吃掉的时间补进上限，窗口于是
            # 顺延到安静时段结束之后——而不是在凌晨把这条消息发出去。
            #
            # v2.0.7（2026-11-04 卡顿报告 ②③）：旧写法是**先**给每个用户算一次重叠
            # 再判，468 个用户里 302 个 last_said 超过 14 天，每次都要走满 20160 次
            # 循环，一轮心跳纯 CPU 33–89 秒。现在先用**原窗口**判（绝大多数人连候选
            # 都不是，这一步就结束了），只有基准窗口差一点够不着的人，才去算重叠并
            # 重判一次——判据的三道短路都在 _continue_max_with_quiet 里。
            if continue_max > 0 and kind != "continue":
                _extended, budget_warned = SocialEngine._continue_max_with_quiet(
                    self, bid, u, now, continue_max, deadline, budget_warned
                )
                if _extended > continue_max:
                    kind, reason = thread_reason(
                        u,
                        now,
                        probe_after_seconds=probe,
                        presence_after_seconds=presence,
                        max_seconds=ceiling,
                        context_seconds=context,
                        presence_floor_seconds=presence,
                        continue_after_seconds=continue_after,
                        continue_max_seconds=_extended,
                    )
            if not kind:
                continue
            if not self.cfg.followup_enabled and kind != "continue":
                continue
            if self.thread_gate(bid, uid, u, now, body, kind=kind):
                continue
            gap = now - self._last_said(u)
            if best is None or gap < best[0]:
                best = (gap, uid, u, kind, reason)
        if best is None:
            return None
        return best[1], best[2], best[3], best[4], best[0]

    def _continue_max_with_quiet(
        self,
        bid: str,
        u: Dict[str, Any],
        now: float,
        continue_max: float,
        deadline: Optional[float] = None,
        warned: bool = False,
    ) -> Tuple[float, bool]:
        """接话窗口 + 「被安静时段吃掉的秒数」；不值得算就原样返回。

        返回 (窗口上限, 是否已经为时间预算告过警)。

        v2.0.7（2026-11-04 事件循环卡顿）：v2.0.6 对**每个**有 umo 的用户先算一次
        重叠再判，468 个用户里 302 个 last_said 超过 14 天，每次都要走满 20160 次
        循环，一轮心跳 33–89 秒纯 CPU，asyncio 事件循环被独占。这里三道短路把它
        收敛到「真的差一点够不着」的少数人：

        1. 没有可接的沉默（没说过话 / 最后一句是对方说的）→ 原窗口；
        2. 沉默没超出原窗口 → 本来就接得上，顺延不改变结果 → 原窗口；
        3. 沉默超出原窗口 14 天以上 → 顺延也够不着 → 原窗口。

        剩下的才去算重叠，且只算一次（结果要么让窗口变宽、要么不变）。
        """
        if continue_max <= 0:
            return continue_max, warned
        seen = _num(u.get("last_seen", 0) or 0)
        spoken = _num(u.get("last_spoken", 0) or 0)
        if seen <= 0 or spoken <= 0:
            return continue_max, warned
        if spoken < seen:
            # 最后一句是对方说的：thread_reason 的 continue 分支要求 spoken >= seen，
            # 这一条本来就不成立，顺延没有意义。
            return continue_max, warned
        gap = now - min(seen, spoken)
        if gap <= continue_max:
            return continue_max, warned
        if gap > continue_max + _QUIET_DEFER_MAX_SPAN:
            return continue_max, warned
        if deadline is not None and time.monotonic() > deadline:
            if not warned:
                logger.debug(
                    f"[autonomous_social] {bid} 接话挑人超过 "
                    f"{_THREAD_PICK_BUDGET:.1f}s 预算，本轮不再计算安静时段顺延"
                )
            return continue_max, True
        overlap = SocialEngine._quiet_overlap(self, bid, self._last_said(u), now)
        if overlap <= 0:
            return continue_max, warned
        return continue_max + overlap, warned

    def greet_gate(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        body: Optional[Dict[str, Any]] = None,
        kind: str = "morning",
    ) -> str:
        """问候的闸门。跟另起话题的区别：

        - 不查 recent_talk：早上第一句话往往就在昨晚那句之后没几小时，问候本来就是时间性触发；
        - 不查「上一条没人回」：真人说完晚安没人理，早上照样道早安，那不算追着说；
        - 不查对方作息：问候窗口本身就是「该说这句的时候」，画像里没早上样本的人也该收到早安。

        但会查「TA 说过要去睡」：以前这条只有另起话题查，于是 22:50 对方说「困了先睡了」，
        22:52 就收到一句「晚安，今天过得怎么样呀」。晚安本身豁免——对方要睡了，回一句
        晚安是合理的。

        还会查「对方是不是连着几天没开口」：问候是唯一**绕过** pending / 冷落计数 /
        `COLD_SILENCE_SENT` 的路径，所以它必须自己认这一条——否则「一句不回的人每天
        照样收早安」，而面板上还写着「回避：开」。
        """
        _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
        # P2-01：关掉静音豁免后，特别关心也不豁免睡眠/安静时段（问候同样会把人吵醒）。
        _waive_quiet = _sc and SocialEngine._special_care_ignore_quiet_on(self)
        if not _waive_quiet:
            if _body_asleep(body):
                return "她正在睡觉"
            if kind != "night" and sleep_signal(u, now):
                return "TA 说过要去睡了，这时发过去不合适"
            if SocialEngine._quiet_at(self, bid, now):
                return "现在是安静时段"
        if not _sc:
            _avoid = SocialEngine._avoidance_note(self, u, now)
            if _avoid:
                return _avoid
        return ""



    # ─── 特别关心（v1.28.17）──────────────────────────────────────
    #
    # 用户提出的需求：名单里的人不该被「档位间隔 24 小时 / 她在睡 / 安静时段 /
    # 对方没开口就永远不发」这些规则挡死——那会变成「两个插件互相拆台」：
    # Core 明明说关系很好，社交层却按生人档给她排 24 小时。这里把「特别关心」
    # 做成**配置项 + 自动认定**（Core 关系数据够近就自动记），而不是给某个人
    # 开特例；认定结果落在用户状态里，后续所有闸门都读同一份标记。

    def _special_care_manual(self, uid: Any, u: Optional[Dict[str, Any]], *, bid: str = "") -> bool:
        """优先用定向规则，没有定向规则才读旧 UID/平台名单。"""
        if not getattr(self.cfg, "special_care_enabled", True):
            return False
        route = SocialEngine._care_route(self, bid, uid, u)
        if route != "unbound":
            return route == "owner"
        try:
            entries = self.cfg.special_care_entries()
        except Exception:
            return False
        if not entries:
            return False
        target = str(uid or "").strip()
        if not target:
            return False
        if target in entries:
            return True
        umo = str((u or {}).get("umo", "") or "")
        for item in entries:
            if ":" not in item and "：" not in item:
                continue
            plat, _, puid = item.replace("：", ":").partition(":")
            if puid.strip() == target and plat.strip() and umo.startswith(plat.strip() + ":"):
                return True
        return False

    @staticmethod
    def _special_care_call_name(
        cfg: Any, uid: Any, u: Optional[Dict[str, Any]]
    ) -> str:
        """配置里给这个人配的专属称谓；群聊 / 关总开关 / 配置读坏时一律不生效。

        群聊隔离是显式判断，不依赖调用点：这条链路目前只跑私聊主动消息，但以后
        若有人复用 `_apply_core_brief`，也不能把「只该私下叫的称谓」带进群里。
        """
        try:
            if cfg is None or not getattr(cfg, "special_care_enabled", True):
                return ""
            umo = str((u or {}).get("umo", "") or "")
            if "groupmessage" in umo.lower():
                return ""
            plat = umo.split(":", 1)[0] if umo else ""
            name = cfg.special_care_call_name(uid, plat)
            return str(name or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _snapshot_turns(snap: Optional[Dict[str, Any]]) -> int:
        """Core 记的对话轮数（mood.turn_count）；拿不到返回 0。"""
        if not isinstance(snap, dict):
            return 0
        mood = snap.get("mood")
        if not isinstance(mood, dict):
            return 0
        try:
            return int(max(0.0, _num(mood.get("turn_count"), 0.0)))
        except (TypeError, ValueError):
            return 0

    def _special_care_effective(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        snap: Optional[Dict[str, Any]] = None,
        now: Optional[float] = None,
    ) -> bool:
        """这个人算不算「特别关心」，并把认定结果记进用户状态。

        手动名单优先；否则按 Core 的关系数据自动认定：好感够高 + 对话轮数够多
        （老 Core 没有轮数时退回社交层自己数的消息条数）。认定是一次性的，记下
        就不再重算——关系掉下来也不撤销，避免同一人一天里忽冷忽热。
        """
        if not getattr(self.cfg, "special_care_enabled", True):
            return False
        route = SocialEngine._care_route(self, bid, uid, u)
        if route != "unbound":
            return route == "owner"
        if u.get("special_care"):
            return True
        try:
            ts = self._time() if now is None else float(now)
        except Exception:
            ts = 0.0
        if SocialEngine._special_care_manual(self, uid, u):
            u["special_care"] = True
            u["special_care_source"] = "manual"
            u["special_care_at"] = ts
            try:
                self.state.mark_dirty()
            except Exception:
                pass
            return True
        if not getattr(self.cfg, "special_care_auto", True):
            return False
        if not isinstance(snap, dict):
            return False
        try:
            aff = _num(snap.get("affection"), -1.0)
        except (TypeError, ValueError):
            return False
        # P2-10：同样把 0 当「不设好感门槛」，别用 `or 默认值` 把关闭变成 55。
        try:
            need_aff = float(
                getattr(
                    self.cfg,
                    "special_care_min_affection",
                    SPECIAL_CARE_MIN_AFFECTION_DEFAULT,
                )
                or 0
            )
        except (TypeError, ValueError):
            need_aff = float(SPECIAL_CARE_MIN_AFFECTION_DEFAULT)
        if need_aff > 0 and aff < need_aff:
            return False
        turns = SocialEngine._snapshot_turns(snap)
        if turns <= 0:
            # 老 Core 的契约里没有 mood.turn_count（这正是 special_care_min_messages
            # 存在的场景）：退回社交层自己数的消息条数，并且兜底门槛用**消息条数**
            # 那一项。以前这里仍取 min_turns=100，于是 60 条的门槛形同虚设——
            # 用户按文档调 special_care_min_messages=60，70 条却不会被认定（P2-02）。
            try:
                turns = int(_num(u.get("message_count", 0) or 0))
            except (TypeError, ValueError):
                turns = 0
            # P2-10：0 = 这道门槛关掉（旧写法把 0 变回 60/100）。
            try:
                need = int(getattr(self.cfg, "special_care_min_messages", 60) or 0)
            except (TypeError, ValueError):
                need = 60
        else:
            try:
                need = int(getattr(self.cfg, "special_care_min_turns", 100) or 0)
            except (TypeError, ValueError):
                need = 100
        if need > 0 and turns < need:
            return False
        u["special_care"] = True
        u["special_care_source"] = "auto"
        u["special_care_at"] = ts
        try:
            self.state.mark_dirty()
        except Exception:
            pass
        try:
            self.log(f"{uid} 关系够近（好感 {aff:.0f}、{turns} 轮），记为特别关心")
        except Exception:
            pass
        return True

    def _special_care_now(self, uid: Any, u: Optional[Dict[str, Any]], *, bid: str = "") -> bool:
        """定向规则不继承其它角色留下的旧特别关心标记。"""
        if not getattr(self.cfg, "special_care_enabled", True):
            return False
        route = SocialEngine._care_route(self, bid, uid, u)
        if route != "unbound":
            return route == "owner"
        return SocialEngine._special_care_manual(self, uid, u) or bool((u or {}).get("special_care"))

    def _tier_of(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        core_root: Optional[Dict[str, Any]],
        now: float,
    ) -> Tuple[str, Optional[float], Optional[float]]:
        """这个人跟她的关系有多热。返回 (档位, 好感, 涨幅)。

        靠**涨幅**和互动量分档，不看好感度绝对值——有的运营会把初始好感度设成 40
        之类让人更好攻略，聊完直接到 80；只看绝对值的话，那种人和「一直停在 80 但
        从不回话」的人是同一档，而该被多找的恰恰是前者。
        """
        aff = base = first_met = None
        try:
            snap = SocialEngine._core_snapshot(self, bid, uid, root=core_root) if core_root else None
        except Exception:
            snap = None
        if snap:
            aff = snap.get("affection")
            base = snap.get("base_affection")
            first_met = snap.get("first_met")
        try:
            aff = float(aff) if aff is not None else None
        except (TypeError, ValueError):
            aff = None
        try:
            base = float(base) if base is not None else None
        except (TypeError, ValueError):
            base = None
        try:
            first_met = float(first_met) if first_met is not None else None
        except (TypeError, ValueError):
            first_met = None
        if aff is None:
            try:
                # 同 `_relation_bucket`：`0.0 or 0.35` 会把「读出来的 0.0」当成
                # 「没有这个字段」。这里的后果更重——`aff = 35.0` 越过了
                # `anchors.TIER_AFFECTION_FLOOR = 25.0`，一个在意度为 0 的人不会
                # 被判成 TIER_LOW，于是 `_note_giveup` 永远不会让他静默下来。
                raw_interest = u.get("interest")
                if raw_interest is None or raw_interest == "":
                    raw_interest = 0.35
                aff = float(raw_interest) * 100.0
            except (TypeError, ValueError):
                aff = None
        tier = anchors.relation_tier(
            u, affection=aff, base_affection=base, first_met=first_met, now=now
        )
        # 手动覆盖：主人明确指定的档位优先于按涨幅/互动的推算。
        try:
            override = self.cfg.tier_override_for(uid)
        except Exception:
            override = ""
        if override:
            tier = override
        # 特别关心：不论涨幅算出来是什么，都按最高档排节奏——这是用户
        # 明确点名的「关系好的人」；涨幅 0（好感被 override 钉在 100）不该
        # 反过来把 TA 分到生人档。
        if SocialEngine._special_care_now(self, uid, u, bid=bid):
            tier = anchors.TIER_HIGH
        warmth = (aff - base) if (aff is not None and base is not None) else None
        return tier, aff, warmth

    def _gap_jitter(self, u: Dict[str, Any], tier: str, special_care: bool) -> float:
        """这一轮的间隔抖动系数。实现见模块级 `_gap_jitter_factor`。"""
        return _gap_jitter_factor(self.cfg, u, tier, special_care)

    def _gap_left(
        self,
        u: Dict[str, Any],
        tier: str,
        now: float,
        *,
        special_care: bool = False,
    ) -> float:
        """按关系档位的最小间隔。档位越高近得越理所当然——她常聊那个人。

        `min_gap_minutes` 是**中档**的最小间隔（见配置说明）；高/低档按档位表的比例
        跟着它缩放，这样主人调这一项就能整体收紧或放松节奏（不调就与表一致）。

        `special_care=True` 时用 `special_care_gap_minutes`（默认 20 分钟）：
        特别关心的人不该被生人档的间隔挡住（v4.0.0 之前是 240 分钟起、再乘冷落
        系数，实际接近半天），这是这个功能的**核心**——
        否则「关系好」只是面板上好看，实际还是收不到消息。
        """
        try:
            last = _num(u.get("last_sent", 0) or 0)
            if last <= 0:
                return 0.0
            if special_care:
                try:
                    minutes = float(self.cfg.special_care_gap_minutes)
                except (TypeError, ValueError):
                    minutes = 20.0
                minutes = min(max(minutes, 1.0), 1440.0)
                minutes *= _gap_jitter_factor(self.cfg, u, tier, True)
                minutes = min(max(minutes, 1.0), 1440.0)
                return max(0.0, minutes * 60.0 - (now - last))
            try:
                base = float(self.cfg.min_gap_minutes)
            except (TypeError, ValueError):
                base = 60.0
            table = anchors.TIER_MIN_GAP_MINUTES
            mid = float(table.get(anchors.TIER_MID, 60.0)) or 60.0
            minutes = float(table.get(tier, mid)) * (max(0.0, base) / mid)
            # v2.1.8（issue #9）：间隔按「这一轮」抖一次，避免整点闹钟感。
            # 抖动放在上限夹取之前，`max_gap_minutes` 仍然是硬上限。
            minutes *= _gap_jitter_factor(self.cfg, u, tier, False)
            # 上限可配（v2.0.5）：LOW 档缩放后是 90 分钟（v4.0.0 之前是 240），
            # 写死的 1440（一天）以前几乎总把它夹住，等于用户根本调不动「关系淡的
            # 人隔多久」；这条上限仍然是硬上限。
            try:
                cap = float(getattr(self.cfg, "max_gap_minutes", 1440))
            except (TypeError, ValueError):
                cap = 1440.0
            if not math.isfinite(cap) or cap <= 0:
                cap = 1440.0
            cap = max(60.0, min(10080.0, cap))
            minutes = min(max(minutes, 1.0), cap)
            try:
                streak = max(0, int(_num(u.get("no_reply_streak", 0) or 0)))
            except (TypeError, ValueError):
                streak = 0
            # 被冷落过就再拉远一点：真人不会一直追一个不回话的人。
            # 特别关心不走这条：用户要的是「对方没动静去问一下」，不是越冷越远。
            # v4.0.0：上限 3 倍改成 2 倍。3 倍是压在低档 240 分钟上的，两级相乘
            # 等于一天一条；改成 90 分钟起步后，2 倍封顶（180 分钟）已经足够表达
            # 「他连着几条没回」，再乘就回到旧手感了。
            minutes *= min(2.0, 1.0 + 0.4 * streak)
            # v4.0.0：沉默超过 silent_giveup_days 不再是「全面停发」，而是「放慢」。
            # 乘在间隔上而不是砍掉念头——她的「想说」还在，只是节奏慢了。
            # 特别关心同样不走这条：那个人沉默多久都该被找。
            try:
                if SocialEngine.silent_giveup_days(self, u, now) > 0:
                    minutes *= SILENT_PRESSURE_FACTOR
            except Exception:
                pass
            return max(0.0, minutes * 60.0 - (now - last))
        except Exception:
            return 0.0

    def _hard_gap_left(self, u: Dict[str, Any], now: float) -> float:
        """所有主动主发共用的**硬**最小间隔（v2.2.6）。

        `_gap_left` 的结果会被 `has_cue` / `_urge_is_eager` 整条豁免——实测同一人
        7 秒内收到两条主动消息（2026-11-10 03:36 日志：3668864235 间隔 10.7 秒、
        1746126258 间隔 7.3 秒）。这条闸不看由头、不看「多想说」，只看上一次
        主动主发：刚发过就得等。补发（count_proactive=False）不更新 `last_sent`，
        所以不会自己挡住自己。
        """
        try:
            last = _num(u.get("last_sent", 0) or 0)
            if last <= 0:
                return 0.0
            try:
                minutes = float(getattr(self.cfg, "proactive_min_gap_minutes", 5))
            except (TypeError, ValueError):
                minutes = 5.0
            if not math.isfinite(minutes):
                minutes = 5.0
            minutes = min(max(minutes, 1.0), 1440.0)
            return max(0.0, minutes * 60.0 - (now - last))
        except Exception:
            return 0.0

    def _greet_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
        core_root: Optional[Dict[str, Any]],
    ) -> List[Tuple[str, Dict[str, Any], str]]:
        """问候：到早/午/晚的窗口时道一句，看 TA 回不回。

        **总开关 `greeting_enabled`**：以前这个开关只在状态文本里出现过，
        `_greet_pick` 从不检查它——关掉早晚问候照样发（用户在面板上关了没用）。

        **窗口判定与「每天各一次」用现成的 `reasoning.greeting_window_kind` /
        `greeting_due`**：这两个函数早就写好、也早被 import，却从来没被调用过——
        引擎里另写了一份内联判断，于是「每人每天每窗口各一次」从未生效。

        「她有多长时间没回我」记在 ``reply_gap_hours`` 里，每轮刷新，写进运行指标。
        """
        if not self.cfg.greeting_enabled:
            return []
        out: List[Tuple[str, Dict[str, Any], str]] = []
        dt = self._moment_of(bid, now)
        hour = dt.hour
        today = dt.strftime("%Y-%m-%d")
        morning, midday, night = self.cfg.greeting_windows()
        for uid, u in list(self.state.bot(bid).get("users", {}).items()):
            if not u.get("umo") or self.state.is_send_blocked(bid, uid, now):
                continue
            # 特别关心：静音/睡意/「很久没来往」都不挡问候（v1.28.17）
            # P2-01：`special_care_ignore_quiet=False` 时只放宽「很久没来往」，
            # 安静时段/她在睡仍是硬闸（README：关掉则只放宽间隔与追问）。
            _sc_here = SocialEngine._special_care_now(self, uid, u, bid=bid)
            _waive_quiet = _sc_here and SocialEngine._special_care_ignore_quiet_on(self)
            if not _waive_quiet and SocialEngine._quiet_at(self, bid, now):
                continue
            if not _waive_quiet and _body_asleep(body):
                continue
            # 只问候最近有来往的人：对素未谋面或早就不聊的人道早安，像定时群发
            if not _sc_here and now - self._last_said(u) > GREET_FRESH_SECONDS:
                continue
            kind = greeting_window_kind(hour, morning, night, midday)
            if not kind:
                continue  # 不落在任何问候窗口：这不是该问候的时候
            if not greeting_due(u, today, kind):
                continue  # 今天这个窗口已问候过（午间还额外受「先有早安」约束）
            tier, _aff, _warmth = self._tier_of(bid, uid, u, core_root, now)
            if self._gap_left(u, tier, now) > 0:
                continue
            if self.greet_gate(bid, uid, u, now, body, kind=kind):
                continue
            if self._quiesced(u):
                continue
            out.append((uid, u, kind))
        return out

    @staticmethod
    def _quiesced(u: Dict[str, Any]) -> bool:
        """停发：连着几次没发出去就算了，除非 TA 主动说话。

        真人不会一直追一个不回话的人。解除条件只有一个——对方先开口。
        """
        try:
            seen = _num(u.get("last_seen", 0) or 0)
            stopped = _num(u.get("quiesced_at", 0) or 0)
        except (TypeError, ValueError):
            return False
        return stopped > 0 and seen <= stopped

    def silent_giveup_days(self, u: Dict[str, Any], now: float) -> float:
        """对方连续这么多天没开口、她这期间还在主动发 → 返回天数；否则 0。

        这是「真回避」的**唯一**判据，`gate_reason` / `greet_gate` / `thread_gate`
        与 `_speak_inner` 的唯一收口全都调它，绝不各写一份——同一条判断散在几处，
        改一处忘一处，表现就是「面板说在回避，消息照样发」。

        为什么必须单独有这一条：问候走 `expect_reply=False`，不进 pending /
        `no_reply_streak`；`COLD_SILENCE_SENT` 又只挡非 greet 类。于是「一句不回的
        人每天照样收早安」——线上真实记录：某人最后一次开口 10-18，之后 10-19/21/22/
        23/25 各收到一条问候，而现有九道闸没有一道看得见（silent_sent=5、
        proactive_sent=0、no_reply_streak=0）。

        两个「留一次机会」的兜底：
        * `last_seen <= 0`：从没记录过对方开口（播种进来/老数据），不据此判死；
        * `silent_sent <= 0`：她这期间**一条都没发过**，那还谈不上「追着一个不回的人」，
          先让她正常开口一次。
        """
        # `getattr` 兜底：`_speak_inner` 会被只挂少数依赖的轻量引擎桩直接调用
        # （桩上的 cfg 是 SimpleNamespace，没有这一项）。缺键时按「关闭」处理——
        # 新增的闸不该让一条老路径崩掉。
        try:
            limit = float(getattr(self.cfg, "silent_giveup_days", 5) or 0)
        except (TypeError, ValueError):
            return 0.0
        if limit <= 0:
            return 0.0
        seen = _num(u.get("last_seen", 0) or 0)
        if seen <= 0:
            return 0.0
        silent_sent = int(_num(u.get("silent_sent", 0) or 0))
        if silent_sent <= 0:
            return 0.0
        days = max(0.0, now - seen) / 86400.0
        return days if days >= limit else 0.0

    def _avoidance_note(self, u: Dict[str, Any], now: float) -> str:
        """（v4.0.0 起恒为空串）沉默超阈值的**说明**，不再用于拦截。

        以前这里返回「TA 已经 N 天没开口，先不主动了（等 TA 先开口）」，五个闸门
        拿到非空就整条拦下——于是「对方最近忙」被永久判成「对方不要我了」，
        只有对方先开口才能解开，而真忙的人恰恰不会先开口。用户要的是「她有自己的
        生活，也还惦记着你」，不是「她安静地消失」。

        现在沉默只做两件事，都不在这里：
        * `_gap_left` 把最小间隔乘 `SILENT_PRESSURE_FACTOR`（变慢，不停）；
        * `_silence_checkin_text` 在满 `SILENT_CHECKIN_DAYS` 天时发一句「我在，你忙你的」。

        保留方法名并返回空串，是为了让五个调用点的 `if note: ...` 自然失效：
        少改一处调用结构，就少一个漏网的硬闸。
        """
        return ""

    def _silence_checkin_text(self, u: Dict[str, Any], now: float) -> str:
        """沉默满 SILENT_CHECKIN_DAYS 天时那一句「我在，你忙你的」；不满足返回空串。

        为什么需要它：降频之后她仍然会开口，但**沉默本身**需要一个出口。一个人连着
        几周没回你，你还惦记着她，真人会发一句「我在，你忙你的」然后不再追。
        这句话不提问、不要回复，所以不会把对方逼到必须给个说法。

        判据（缺一不发）：
        * 对方沉默 ≥ SILENT_CHECKIN_DAYS 天，且 `last_seen` 真的存在（播种数据不算）；
        * 她在这段沉默里发过至少一条（`silent_sent > 0`），否则谈不上「我还在」；
        * 本段沉默还没发过（`silence_checkin_at` 早于 `last_seen`）——
          每段沉默只发一次，对方一开口就重新计。
        """
        try:
            seen = _num(u.get("last_seen", 0) or 0)
            if seen <= 0:
                return ""
            if int(_num(u.get("silent_sent", 0) or 0)) <= 0:
                return ""
            if (now - seen) / 86400.0 < float(SILENT_CHECKIN_DAYS):
                return ""
            last = _num(u.get("silence_checkin_at", 0) or 0)
            if last > 0 and last >= seen:
                return ""
            # v4.3.7：两道全局节流（理由见 SILENCE_CHECKIN_TEXT 上方常量）。
            if last > 0 and (now - last) < SILENCE_CHECKIN_MIN_DAYS * 86400.0:
                return ""
            try:
                global_last = _num(self._m.get("silence_checkin_global_at", 0) or 0)
            except Exception:
                global_last = 0.0
            if global_last > 0 and (now - global_last) < SILENCE_CHECKIN_GLOBAL_GAP_DAYS * 86400.0:
                return ""
            return SILENCE_CHECKIN_TEXT
        except Exception:
            return ""

    def _providers_all_backoff(self) -> float:
        """所有候选 provider 都在退避时返回**最早**恢复的剩余秒数；否则 0。

        v4.3.7：为什么不是「取所有 scope 里最长的那个」——一个 provider 报一次
        fatal（quota / 额度也算 fatal，`_FATAL_LLM_MARKERS`）就进 2700 秒起步、
        21600 秒封顶的退避，而空参调用把**别的还能用的模型**一起锁死。线上
        12-07 之后一条没发，日志就是「还剩 12608 秒，293 个候选全部跳过」。

        只有「一条路都没了」才值得整轮跳过；还剩一条就照常试。
        """
        try:
            gen = getattr(self, "generator", None)
            if gen is None:
                return 0.0
            ids = [
                str(x) for x in (getattr(self.cfg, "proactive_provider_ids", None) or [])
                if str(x).strip()
            ]
            if not ids:
                return float(gen.llm_backoff_remaining() or 0.0)
            lefts = [float(gen.llm_backoff_remaining(pid) or 0.0) for pid in ids]
            if lefts and all(left > 0 for left in lefts):
                return min(lefts)
            return 0.0
        except Exception:
            return 0.0

    def loop_gate(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        body: Optional[Dict[str, Any]] = None,
    ) -> str:
        """回访那件事的闸门：不看 recent_talk（那件事本来就是聊出来的），但要等这场话凉下来。"""
        _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
        # P2-01：关掉静音豁免后，特别关心也不再豁免睡眠/安静时段；间隔与「还没回」
        # 仍然按特别关心的语义放宽（只看 `_sc`，不看这个开关）。
        _waive_quiet = _sc and SocialEngine._special_care_ignore_quiet_on(self)
        if not _waive_quiet:
            if _body_asleep(body):
                return "她正在睡觉"
            # 以前只有另起话题查「TA 说过要去睡」，于是 09:00 说完「我出门了」，
            # 09:20 就收到「你上次说的那个体检后来咋样」。
            if sleep_signal(u, now):
                return "TA 说过要去睡了，这时发过去不合适"
            if SocialEngine._quiet_at(self, bid, now):
                return "现在是安静时段"
        if not _sc:
            if now - self._last_said(u) < LOOP_QUIET_GAP_SECONDS:
                return "还在聊，这会儿问「后来呢」太急"
            if str(u.get("pending_result", "") or "") == "waiting":
                return "上一条主动发的还没回"
        return ""

    def _core_last_interaction(
        self, core_root: Optional[Dict[str, Any]], bid: str, uid: str
    ) -> Optional[float]:
        if not core_root:
            return None
        try:
            _, route = SocialEngine._core_route(self, bid, uid)
            disk = CoreBridge.resolve_role(bid, core_root, persona_id=SocialEngine._core_persona(self, bid, uid),
                                           allow_legacy_bid=route.allow_legacy_bid)
            users = CoreBridge.role_users(core_root, disk.role_id) if disk.role_id else {}
            ts = _num((users.get(str(uid)) or {}).get("last_interaction"))
        except (TypeError, ValueError, AttributeError):
            return None
        return ts if ts > 0 else None

    def _anchor_pick(
        self,
        u: Dict[str, Any],
        body: Optional[Dict[str, Any]],
        now: float,
        *,
        limit: int = 2,
        tier: str = "",
        affection: Optional[float] = None,
        warmth: Optional[float] = None,
        last_talk: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """这个人本轮可以用的由头。

        优先读她身上已经挂着的（cue/loop/thread/promise，以及从账本挖出来的）；
        存量不够时**当场从她的真实状态派生**一件，派生即消费——同一件事一辈子只出现
        一次。真实记录里某一个晚上 23 条全是「窝在沙发追剧…困了…晚安」，就是因为
        问候的由头是固定句池、每天抽一句、池子不消耗。

        v1.28.6：**默认给 2 条而不是 1 条**。用户原话「事件少 每次只有那几个」——
        由头来源扩了之后（wake / 体感 / feelings / next 四条新来源），一个人手上
        常常同时挂着两三件具体的事，而原来只取第一条：于是派生出来的第二条、第三条
        当晚就过期作废，下一轮重新派生、又只发第一条。给 2 条，同一个人可以在一轮里
        说两件不同的事（预算允许时），而**同一条由头一辈子只说一次**的性质不变。
        """
        try:
            picks = prepare_round_anchors(
                u, body or {}, now, limit=limit,
                tier=tier, affection=affection, warmth=warmth, last_talk=last_talk,
            )
        except Exception as exc:
            self.log(f"准备由头失败（{u.get('umo','')}）: {exc}")
            return []
        if not picks:
            return []
        # 第一个记成「用掉了」，但要等真发出去才真正消费（见 _speak）
        return list(picks[:max(1, int(limit))])

    def _impulse_quota(self, bid: str) -> Dict[str, Any]:
        """她的冲动额度（bot 级，多个对象共享）。

        v4.3.0 之前挂在每个 `u` 上：10 个对象就是 10×`impulse_daily_max` 次，
        而日志写的是「她今天」。额度是她的，不是某个 TA 的；读不到状态时返回
        一个临时 dict（这一轮照常判、只是记不住，不影响别的通道）。
        """
        try:
            bot = self.state.bot(bid)
            quota = bot.get("impulse")
            if not isinstance(quota, dict):
                quota = {}
                bot["impulse"] = quota
            return quota
        except Exception:
            return {}

    def _impulse_pick(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        *,
        tier: str = "",
        affection: Optional[float] = None,
        core_root: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """她手上没有具体由头时，还有没有「就是想说话」的冲动。

        为什么要有这一层：v3.x 里所有主动消息都必须挂一件「具体的事」——日程、
        未完话题、承诺、体感。于是当一个人既没话题、日程又平淡的时候，她**永远
        不会**开口，哪怕关系已经很近。用户看到的「不主动」有一半是这么来的：
        不是被拦，是根本没进候选。

        配额与冷却在 impulse 里管（每天 impulse_daily_max 条、两次之间至少
        impulse_cooldown_minutes）；这里只补一道**节奏闸**：连最小间隔都没到
        就不该任性——配额只管一天几条，管不了「刚说完又想补一句」。

        失败一律返回 None（这一层是加分项，不能因为它把整轮候选搞崩）。
        """
        try:
            if not bool(getattr(self.cfg, "impulse_enabled", True)):
                return None
            # v4.1.0：她正在亲密场景里的时候，不要用「闲着闷」「忽然想说」去插话。
            # 这是冲动层自己的克制（它本来就是"没正事也想说"的那一类），不是闸门：
            # 问候 / 报备 / 承诺 / 收尾走的是别的池子，照常能发。
            try:
                _scene, _ = SocialEngine._intimacy_scene_state(self, u, now)
            except Exception:
                _scene = False
            if _scene:
                return None
            _tier = str(tier or anchors.relation_tier(u) or "")
            if SocialEngine._gap_left(
                self, u, _tier, now,
                special_care=SocialEngine._special_care_now(self, uid, u, bid=bid),
            ) > 0:
                return None
            # 「身体想说」用的三个数：余韵窗口、亲近欲、她的基线。余韵写在
            # user 条目上（Core 落盘的那几个 ccb 键）；亲近欲在 Core 的 mood
            # 档案里，user 条目上没有时才去问一次快照。读不到就按「没有」处理，
            # 不影响其它冲动。
            _after = _num(u.get("ccb_aftercare_until"), 0.0)
            _lib = _num(u.get("libido"), 0.0)
            _base = _num(u.get("base_libido"), 0.0)
            if _after <= float(now) and (_lib <= 0.0 or _base <= 0.0):
                try:
                    _snap = SocialEngine._core_snapshot(
                        self, bid, uid, root=core_root
                    )
                except Exception:
                    _snap = None
                if isinstance(_snap, dict):
                    _lib = _num(_snap.get("libido"), _lib)
                    _base = _num(_snap.get("base_libido"), _base)
                    # 余韵也可能只在 Core 那边（user 条目是 Core 落盘的副本，
                    # 老数据或刚收场那次都可能还没同步过来）。
                    _after = _num(_snap.get("ccb_aftercare_until"), _after)
            return impulse.pick(
                self.cfg,
                self._impulse_quota(bid),
                u,
                now,
                tier=_tier,
                affection=float(affection or 0.0),
                hour=int(self._moment_of(bid, now).hour),
                aftercare_until=_after,
                libido=_lib,
                base_libido=_base,
                tz_offset_minutes=self._clock_offset_for(bid),
            )
        except Exception as e:
            logger.debug(f"[autonomous_social] 冲动层判断失败（{uid}）：{e}")
            return None

    def _report_from_anchor(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        a: Dict[str, Any],
        now: float,
    ) -> str:
        """活动刚切换时，把「正在…」这类由头提升成一条报备。

        v4.1.0 之前没有「报备」这件事：日程换了只是第二天由头的内容跟着变，
        对方那边永远收不到「我去做某事了，回来找你」。判据只认一件——这一轮
        派生出来的由头是不是「正在做…」且跟她上一次报备的活动不同。

        只在**发出去之后**才记账（见 _report_post）：记账在这里做的话，被闸门
        挡下的那条也就算报备过了，对方反而什么都收不到。
        """
        try:
            about = str(a.get("about") or "").strip()
            if not about.startswith("正在"):
                return ""
            if about == str(u.get("report_activity") or ""):
                return ""
            return about
        except Exception:
            return ""

    def _promise_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
    ) -> List[Tuple[str, Dict[str, Any], str]]:
        """到点该兑现的诺。这个人一次最多问一件。

        和未完话题是**两件事**：那个是对方提了没结果（她要去问），这个是她自己许下的
        （她要去做）。后者情绪色彩完全不同——记着自己说过的话，是亲密感最强的一环。
        """
        out: List[Tuple[str, Dict[str, Any], str]] = []
        for uid, u in self.state.bot(bid).get("users", {}).items():
            if not u.get("umo"):
                continue
            if self.state.is_send_blocked(bid, uid, now):
                continue
            hits = live_promises(u, now, limit=1)
            if not hits:
                continue
            # 兑现的场合比随口搭话正经：她正在等对方 asleep 或安静时段时先不说
            # P2-01：这个豁免同样受 `special_care_ignore_quiet` 管。
            _sc_here = SocialEngine._special_care_now(self, uid, u, bid=bid)
            _waive_quiet = _sc_here and SocialEngine._special_care_ignore_quiet_on(self)
            if _body_asleep(body) and not _waive_quiet:
                continue
            if SocialEngine._quiet_at(self, bid, now) and not _waive_quiet:
                continue
            if sleep_signal(u, now) and not _waive_quiet:
                continue
            out.append((uid, u, hits[0][1]))
        return out

    def _note_promise_deadline(
        self, u: Dict[str, Any], promise: str, sent_ts: float
    ) -> None:
        """v2.1.6：承诺里带了时间意图（「下周三」「3月5号」）就按那个时刻到期。

        旧口径是 state.note_promise 写死的 at + PROMISE_WAIT_SECONDS（20 小时），
        于是「下周三给你看」会在第二天中午被兑现——不是她记性差，是插件根本没在听
        「什么时候」。这里在**落库之后**把那一条的 due 改成解析出的绝对时刻；
        解析不出（绝大多数承诺本来就没有时间词）就原样不动，与 v2.1.5 完全一致。

        为什么改写 due 而不是另加一个字段：到点判断全在 threads.live_promises /
        _promise_due 里，它们只认 due；写对 due 就等于所有读侧一起生效，不必去动
        state.py 里「许下时刻 + 固定等待」的旧公式。

        due_at / due_kind / due_text 一并留下，是为了排查「这次为什么提前/推后」：
        线上只看得见 due，看不出它是写死的还是解析出来的。
        """
        try:
            got = parse_deadline(
                promise, sent_ts, tz_offset=self._tz_offset_seconds()
            )
        except Exception as e:      # 解析层自己兜过一次，这里再兜一层
            self.log(f"解析承诺时间失败（{str(promise)[:20]}）: {e}")
            return
        at = got.get("at")
        if not isinstance(at, (int, float)) or at <= 0:
            return
        about = str(promise or "").strip()
        for item in promise_entries(u):
            if str(item.get("about", "")).strip() != about:
                continue
            item["due"] = float(at)
            item["due_at"] = float(at)
            item["due_kind"] = str(got.get("kind") or "")
            item["due_text"] = str(got.get("text") or "")
            item["due_confidence"] = float(got.get("confidence") or 0.0)
            break

    def _tz_offset_seconds(self) -> Optional[int]:
        """面板时区（分钟）折成秒；auto/认不出返回 None（解析层改用本机时区）。"""
        try:
            minutes = self._plugin_tz_offset()
        except Exception:
            return None
        if not isinstance(minutes, int):
            return None
        return int(minutes) * 60



    def _affection_of(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        core_root: Optional[Dict[str, Any]],
    ) -> Optional[float]:
        """好感度：优先 Core 的，没有就用在意度折算。拿不到返回 None（这条通道就不开）。"""
        try:
            snap = SocialEngine._core_snapshot(self, bid, uid, root=core_root) if core_root else None
        except Exception:
            snap = None
        aff = (snap or {}).get("affection")
        if aff is not None:
            try:
                out = float(aff)
            except (TypeError, ValueError):
                out = None
            # 只认有限值：nan 既不是「有值」也不该原样传出去——`aff is not None`
            # 会放它进门，接着所有 `aff < 门槛` 恒假，这条通道的硬门槛就白设了。
            # 读不出来就当没有，退回在意度折算（那才是这条通道的本意）。
            if out is not None and math.isfinite(out):
                return out
        try:
            return _num(u.get("interest", 0.35) or 0.35) * 100.0
        except (TypeError, ValueError):
            return None

    def _loop_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[str, Dict[str, Any], str, float]]:
        """有没有哪件挂着的事今天到点了。挑最该问的那一个——在意程度高的优先。"""
        if not self.cfg.loop_enabled:
            return None
        best: Optional[Tuple[float, str, Dict[str, Any], str]] = None
        for uid, u in self.state.bot(bid).get("users", {}).items():
            if not u.get("umo"):
                continue
            if self.state.is_send_blocked(bid, uid, now):
                continue
            hits = live_loops(u, now)
            if not hits:
                continue
            due, about, _item = hits[0]
            if self.loop_gate(bid, uid, u, now, body):
                continue
            # 等得越久的越该先问；同一轮里多个候选时按到期时间排
            weight = -(now - due) - _num(u.get("interest", 0) or 0) * 3600.0
            if best is None or weight < best[0]:
                best = (weight, uid, u, about)
        if best is None:
            return None
        _, uid, u, about = best
        return uid, u, about, now - _num(u.get("loop_due", 0) or 0)

    def closer_gate(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        now: float,
        body: Optional[Dict[str, Any]] = None,
    ) -> str:
        """收场那句的闸门：它存在的意义恰恰是绕过「上一条没人回」，所以不查那条。"""
        _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
        # P2-01：关掉静音豁免后，特别关心也要走睡眠/安静时段这两道硬闸。
        _waive_quiet = _sc and SocialEngine._special_care_ignore_quiet_on(self)
        if not _waive_quiet:
            if _body_asleep(body):
                return "她正在睡觉"
            if SocialEngine._quiet_at(self, bid, now):
                return "现在是安静时段"
        # v4.0.0：作息不再拦收场那句（同 gate_reason 的说明）。
        return ""

    def _closer_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
    ) -> Optional[Tuple[str, Dict[str, Any], str]]:
        """谁那儿有句话一直悬着，该自己收个尾了。"""
        if not self.cfg.closer_enabled:
            return None
        after = self.cfg.closer_after_hours * 3600.0
        best: Optional[Tuple[float, str, Dict[str, Any], str]] = None
        for uid, u in self.state.bot(bid).get("users", {}).items():
            if not u.get("umo"):
                continue
            if self.state.is_send_blocked(bid, uid, now):
                continue
            reason = closer_reason(u, now, after_seconds=after)
            if not reason:
                continue
            if self.closer_gate(bid, uid, u, now, body):
                continue
            waited = now - _num(u.get("last_sent", 0) or 0)
            if best is None or waited > best[0]:
                best = (waited, uid, u, reason)
        if best is None:
            return None
        return best[1], best[2], best[3]

    def _mind(self, bid: str, u: Dict[str, Any], now: float, urge: float) -> Dict[str, Any]:
        """把念头状态整理成给模型看的内心描述。"""
        return {
            "urge": urge,
            "interest": _num(u.get("interest", 0.35) or 0.35),
            "silence_hours": (now - _num(u.get("last_seen", 0) or 0)) / 3600.0,
            "pending_result": str(u.get("pending_result", "") or ""),
            "no_reply_streak": int(_num(u.get("no_reply_streak", 0) or 0)),
            "they_slept": sleep_signal(u, now),
            # v4.0.0：恒为 False。作息不再是「这个点不该说话」的判定，只影响念头
            # 攒的速度（desire.settle 的 rhythm 系数），所以内心描述里不该再出现
            # 「按对方作息这个点可能不在线」这种和「时机已经替你查过」打架的话。
            # 键保留着：它是给模型看的内心结构的一部分，删掉会让老提示词模板缺字段。
            "rhythm_off": False,
        }

    async def _persona(self, umo: str, bid: str = "") -> Tuple[str, str]:
        """取目标会话当前生效的 AstrBot 人格，返回 (名字, 设定原文)。

        按 umo 解析意味着多角色天然隔离：每个角色的每个会话用的就是 AstrBot
        在该会话里本来就在用的人格，插件不再插手。
        """
        try:
            name, prompt = await resolve_persona(self.context, umo, self.cfg)
        except Exception as e:
            if throttle.allow(f"persona.read.{bid or '-'}"):
                logger.warning(
                    f"[autonomous_social] 人格设定读取失败，改用默认口吻: {e}"
                    + throttle.summary(f"persona.read.{bid or '-'}")
                )
            return "", ""
        if bid:
            self._last_persona[bid] = name
        return name, prompt

    # ─── 主动联系主循环 ─────────────────────────────────

    async def dry_run(self) -> Dict[str, Any]:
        """只结算、不发送、不花钱的一轮。给部署后立刻验证用。

        以前装上之后要先干等一个心跳间隔（8~15 分钟）才知道链路通不通——而这期间
        「零发送」是完全正常的，看不出是正常还是坏了。这一轮只做 `settle_minds`，
        不调 LLM、不发任何东西，结束时把「多少人念头够了、被哪道闸拦下」写进
        运行指标。`/自主社交状态` 一装上就能回答「链路是通的吗」。
        """
        now = self._time()
        self._m["dry_run_at"] = now
        if not self.cfg.enabled:
            self._m["last_failure"] = "dry-run：插件已停用"
            self._persist_metrics()
            return self._m
        # P2-12：on 模式只走门面（`_read_core_root` 已含失败降级与限流日志）。
        core_root = SocialEngine._read_core_root(self)

        total = ready = 0
        for bid, instance in SocialEngine._account_scopes(self):
            if not identity.usable_account(bid):
                continue
            with SocialEngine._account_scope(self, bid, instance):
                bot_state = SocialEngine._body_state(self, bid, core_root)
                try:
                    users = self.state.bot(bid).get("users", {})
                    total += len(users)
                    ranked = self.settle_minds(
                        bid, now, self._moment_of(bid, now), core_root, bot_state,
                        min_urge=0.0,
                    )
                    for uid, u, urge in ranked:
                        if urge >= desire.FIRE_THRESHOLD and not self.gate_reason(
                            bid, uid, u, now, bot_state
                        ):
                            ready += 1
                except Exception as exc:
                    logger.warning(f"[autonomous_social][{bid}] dry-run 结算出错: {exc}")
        # 自检自己也会「结算」一次，但它不代表心跳真的跑过。原来直接覆盖
        # `last_settled`，于是 `/社交自检` 里永远只能说「刚刚」，上一次真实心跳
        # 是什么时候被永久抹掉了——面板于是没法回答「这链路是刚跑过还是三天前」。
        self._m["prev_settled"] = self._m.get("last_settled") or 0.0
        self._m["last_settled"] = now
        self._m["last_settled_users"] = total
        self._m["last_ready"] = ready
        self._m["last_failure"] = "" if ready else "dry-run：暂时没有攒够念头的人（正常）"
        self._persist_metrics()
        logger.info(
            f"[autonomous_social] dry-run 完成：{total} 人，{ready} 人念头已够"
            f"（没有发送，也没有调用模型）"
        )
        return self._m



    def _persist_metrics(self) -> None:
        """运行指标落盘。容器侧靠它判断「跑没跑、卡在哪」，所以写完就 flush，
        不等那个 30 秒的周期——否则刚装上时去读文件会扑空。

        「本次运行」那几项**不落盘**：落下去它们会比进程活得久，下次启动、
        第一次刷盘之前，容器侧或手点开 state.json 的人就会把上一个进程的
        「本进程发送 2 条」读成现在的事实——那正是这轮要修的病。
        """
        try:
            _persist = {
                k: v for k, v in self._m.items()
                if k not in ("boot_at", "blocked_reasons_run", "sent_run", "rounds_run")
            }
            self.state.set_runtime_metrics(_persist)
            self.state.flush()
        except Exception as exc:
            self.log(f"写运行指标失败: {exc}")

    async def try_once(self) -> None:
        """一次心跳：每个用户各自结算、各自发送，互不排队。

        v1.10.2 之前所有人挤在一条队里：一轮心跳只有排在最前面的那件事能说出口
        （发完直接 return），发过之后还要等全局冷却——A 收到消息后，B 就算念头
        攒满、早安窗口正开着也得干等。表现出来就是「跟 A 说完要过好久才轮到 B」，
        每个人不是在被社交，是在等叫号。

        现在节奏长在每个人自己身上：每个用户有自己的念头、自己的冷却与闸门，
        一轮里可以先后找多个人。max_sends_per_round 只是别把攒下的话一口气
        全倒出去的护栏。心跳本身仍只是「想起来看一眼手机」的时机。
        """
        now = self._time()
        self._m["last_heartbeat"] = now
        self._m["rounds"] = int(self._m.get("rounds", 0)) + 1
        self._m["rounds_run"] = int(self._m.get("rounds_run", 0)) + 1
        # 每轮重置「有由头但没发」的分类计数（见 __init__ 里的说明）
        # 每轮先把「她那座城市现在几点」问一次 Core。原来只有状态展示前才刷，
        # 主循环里 _city_offset 一直是空的 → _moment_of 退回本机时区。
        # 线上表现：她在泽列诺格拉茨克（UTC+2），北京 23:22 她那边才 17:22，
        # 却被判成「安静时段」，一轮 156 个候选全挡住，生成的句子也会带错时段词。
        try:
            self._refresh_clocks()
        except Exception as exc:
            # P3-14：关键路径（Core 时钟）的静默吞异常至少留一条限流 debug。
            if throttle.allow("core.refresh_clocks", window=600.0):
                logger.debug(
                    f"[autonomous_social] 本轮刷新时区失败（沿用上次时区）: {exc}"
                    + throttle.summary("core.refresh_clocks")
                )
        self._round_skips = {}
        self._round_skip_samples = {}
        self._round_review = {}
        self._directed_round = {}
        self._directed_notes = {}
        if not self.cfg.enabled:
            return

        # 周期性刷盘
        if now - self._last_flush > FLUSH_INTERVAL_SECONDS:
            self.state.flush()
            self._last_flush = now
        accounts = [(bid, instance) for bid, instance in SocialEngine._account_scopes(self)
                    if identity.usable_account(bid)]
        raw_bots = self.state.data.get("bots", {}) or {}
        bots = list(dict.fromkeys([bid for bid, _ in accounts] + [
            str(bid) for bid, row in raw_bots.items()
            if identity.usable_account(bid) and isinstance(row, dict) and row.get("groups")
        ]))
        if not bots:
            self._persist_metrics()
            return
        # ── 跨轮熔断（v1.28.2）────────────────────────────────
        # 上面 infra_down 是**一轮内**的：同一轮里第一个候选撞见 provider 坏了，
        # 剩下的候选就不再试。但它管不到下一轮——infra_down 每轮新建、每轮清零，
        # 于是上游持续限流时，每个心跳仍然会收集全部候选、再逐个去撞一次墙。
        #
        # 真实代价（本机日志，v1.28.1）：一天 998 轮、404 次 Gemini 重试，
        # 只发出去 582 条，绝大部分请求最终被「她在睡」「发送熔断」挡下——
        # 也就是配额烧在了根本发不出去的候选上，而 429 的恢复窗口是 2h48m。
        #
        # 现在从生成器把「这一路整体是坏的」读出来，直接结束整轮：
        # 不收集候选、不进 settle、不刷日志洪水。恢复由 _note_llm_ok 撤熔断，
        # 所以上游一好，下一个心跳（8~15 分钟）就能重新说话。
        try:
            circuit = self.generator.llm_circuit_state()
        except Exception:
            circuit = {}
        if circuit:
            self._m["last_failure"] = (
                f"LLM 熔断中（{'; '.join(sorted(circuit))}），本轮未尝试"
            )
            self._m["llm_circuit_scopes"] = sorted(circuit)
            for scope, info in circuit.items():
                n = self.generator.llm_circuit_note_round(scope)
                kind = info.get("kind", "transient")
                mins = int(info.get("down_for", 0.0) // 60)
                # 降频：第 1、2 轮各一条，之后按 2/4/8/16… 轮一条，封顶 128 轮。
                if n <= 2 or (n & (n - 1)) == 0 or n % 128 == 0:
                    logger.warning(
                        f"[autonomous_social][{scope}] LLM 仍处于熔断中"
                        f"（已连续 {mins} 分钟，连续失败 {info.get('streak', 0)} 次，"
                        f"档位={kind}），本轮 {len(bots)} 个角色的候选全部不尝试。"
                        f"这是连续第 {n} 个空转轮。"
                    )
            # 熔断早退也必须落盘。last_heartbeat 是在 try_once 开头写进内存的，
            # 而落盘只发生在下面的结算段/发送段——熔断期间每轮都从这里裸 return，
            # 于是 _runtime（心跳/轮次/闸门计数）和 humanoid_signals.json 的 mtime
            # 全部冻住（实测 19:55:43 起 3.5 小时不动），Core 侧还会按 ttl 把社交层
            # 判成死的（humanoid\link.py 走 _stale_fallback）。
            self._m["last_settled"] = now
            self._persist_metrics()
            try:
                self._beat_signals()
            except Exception as e:
                self.log(f"写回社交信号失败: {e}")
            return

        # 单一路由失败不能停整轮。只有所有可确定的 strict 指定路由均在熔断且无探测
        # 可做时才不发起生成；结算和信号心跳仍然走完。
        def providers_exhausted() -> bool:
            gen = getattr(self, "generator", None)
            health_fn = getattr(gen, "proactive_provider_health", None)
            try:
                return bool(health_fn().get("all_circuits_open")) if callable(health_fn) else False
            except Exception:
                return False

        # 每个角色只读一次 Core 状态（P2-12：on 模式下不读文件，返回 None）
        core_root = SocialEngine._read_core_root(self)

        # 各类候选按用户收集，不挑唯一：同一类里可以同时有多个人等着
        # 早晚问候（时间性触发，窗口过了就没了）
        greets: List[Tuple[str, str, Dict[str, Any], str, str]] = []
        # 由头驱动：手上真有一件具体的事才进队。
        # 原来的 contenders（念头攒满就发）是个**计时器**而不是理由——197 条真实记录里
        # `why=念头攒到 2.80` 的那 82 条几乎全是「想表达…」「饿了…撒娇」，
        # 而 `why=刚热上饭，顺口问下人还在没` 的那几条完全像人。念头从此只调节节奏。
        anchored: List[Tuple[str, str, Dict[str, Any], float, Dict[str, Any]]] = []
        # 话说到一半断掉的人：这比「另起一个话题」紧迫，排在念头前面处理
        threads: List[Tuple[str, str, Dict[str, Any], str, str, float]] = []
        # 挂着没回访的那件事，以及该自己收场的那些
        loops: List[Tuple[str, str, Dict[str, Any], str, float]] = []
        closers: List[Tuple[str, str, Dict[str, Any], str]] = []
        promises: List[Tuple[str, str, Dict[str, Any], str]] = []

        # 冲动层（v4.1.0）：手上没有具体由头、但她就是想说话。建 job 排在最后，
        # 手上真有事要说的人先拿本轮名额，任性只填空位。
        impulses: List[Tuple[str, str, Dict[str, Any], Dict[str, Any]]] = []

        # 日程报备（v4.1.0）：她刚要去做下一件事，顺口说一声「回来找你」。
        reports: List[Tuple[str, str, Dict[str, Any], str]] = []

        # 「想要了」：只对真的做过色色、且此刻欲望涨上来的人主动问一句（见 _intimacy_pick）
        intimacies: List[Tuple[str, str, Dict[str, Any]]] = []
        # Candidate and body lookups are scoped even when the same bot ID is on two instances.
        candidate_scopes: Dict[Tuple[str, str, str], str] = {}
        bodies: Dict[Tuple[str, str], Dict[str, Any]] = {}
        settled_users = 0
        for bid, instance in accounts:
            with SocialEngine._account_scope(self, bid, instance):
                bot_state = SocialEngine._body_state(self, bid, core_root)
                if bot_state:
                    bodies[(bid, instance)] = bot_state
                    self._remember_clock(bid, bot_state)
                # v2.0.6（issue #3）：安静时段是**整轮**的硬闸——先把整个角色关掉，再谈挑谁。
                #
                # v2.0.5 只让八条通道各自的 pick 查一次，而 pick 与真正发出去之间还隔着
                # 预算排序、两次 LLM、校验、分段发送（几十秒到几分钟）：23:59 挑中、
                # 00:01 发出去，就成了夜里那条消息。更要命的是 pick 查的是「她那边几点」，
                # 本机 04:06 在她那边是 22:06，闸门直接放行——issue #3 的 continue_topic
                # 就是这么出去的。这里一次性收口：安静时段这一轮谁都不挑。
                #
                # 念头仍然要结算：`settle_minds` 会把 quiet 传进 desire.settle（夜里长得
                # 极慢）。整轮跳过结算的话，一到 07:00 所有念头一起攒满，反而在早上炸一批。
                SocialEngine._remember_night(self, bid, bot_state)
                if not SocialEngine._special_care_ignore_quiet_on(self):
                    _q_now, _q_why = SocialEngine._quiet_state(self, bid, now)
                    if _q_now:
                        try:
                            self.settle_minds(
                                bid, now, self._moment_of(bid, now), core_root, bot_state
                            )
                        except Exception as e:
                            logger.debug(
                                f"[autonomous_social][{bid}] 安静时段结算念头失败: {e}"
                            )
                        self._round_skips["安静时段"] = (
                            self._round_skips.get("安静时段", 0) + 1
                        )
                        logger.debug(f"[autonomous_social][{bid}] 本轮不发：{_q_why}")
                        continue
                # 冷落计数与 Core 无关，只看本插件的账本。放在 bot_state 判断里的话，
                # Core 装着但该角色还没进它 state.json 时会恒为 0，然后把这个 0 写回
                # 信号文件——Core 读到的就是「她最近没被冷落过」。
                # 整个角色包在 try 里：一条脏记录（结算、挑人里任何一个抛）只该让这个角色
                # 这一轮缺席，不该掀翻整轮 try_once——那样其它角色那一轮整个丢失，
                # 而 run() 的退避会把惩罚放大到最长半小时。单个角色被脏数据打挂，
                # 结果是所有角色一起安静半小时。
                try:
                    users = self.state.bot(bid).get("users", {})
                    settled_users += len(users)
                    for uid, row in users.items():
                        if isinstance(row, dict) and row.get("umo"):
                            candidate_scopes[(bid, uid, str(row["umo"]))] = instance
                    for uid, u, about in self._promise_pick(bid, now, bot_state):
                        promises.append((bid, uid, u, about))

                    for uid, u in self._intimacy_pick(bid, now, bodies.get((bid, instance)), core_root):
                        intimacies.append((bid, uid, u))
                    ready = self.settle_minds(bid, now, self._moment_of(bid, now), core_root, bot_state)
                    # v3.1.1：这一轮只要定向池里有人，就**只**从池子里挑——一轮一条，
                    # 普通榜不补发（否则「我指定的那个人」又被念头 4.00 的别人截胡）。
                    # 只限制本角色这一轮；别的角色独立轮次照常，跨角色同目标仍由
                    # private_same_target_gap_seconds 管。
                    _directed_now = list(
                        getattr(self, "_directed_round", {}).get(bid) or []
                    )
                    _directed_now_uids = {str(_du) for _du, _duu in _directed_now}
                    if _directed_now_uids:
                        self._m["directed_pool_rounds"] = (
                            int(_num(self._m.get("directed_pool_rounds"))) + 1
                        )
                        self._m["directed_pool_targets"] = len(
                            _directed_now_uids
                        )
                        logger.info(
                            f"[autonomous_social][{bid}] 定向池命中 "
                            + "、".join(
                                f"{_du}(念头 {_duu:.2f})"
                                for _du, _duu in _directed_now
                            )
                            + "；本轮只从定向池挑人，普通榜不补发"
                        )
                    # 只留下**手上真有由头**的。念头够不够由 settle_minds 管，
                    # 但没有由头的人不进队——这就是「没什么可说的就别说话」。
                    for uid, u, urge in ready:
                        if _directed_now_uids and str(uid) not in _directed_now_uids:
                            # 定向池命中就一轮一条：普通榜上念头 4.00 的人这轮让路。
                            self._round_skips[
                                "定向池命中，普通榜让路"
                            ] = (
                                self._round_skips.get(
                                    "定向池命中，普通榜让路", 0
                                )
                                + 1
                            )
                            continue
                        picks = self._anchor_pick(
                            u, bodies.get((bid, instance)), now,
                            last_talk=self._core_last_interaction(core_root, bid, uid),
                        )
                        if not picks:
                            # v4.1.0：没有具体由头时先问冲动层。原来这里直接 continue，
                            # 于是「日程平淡 + 手上没话题」的人永远进不了候选——用户说的
                            # 「不主动」有一半是在这里消失的，不是被闸门拦的。
                            _imp_tier, _imp_aff, _ = SocialEngine._tier_of(
                                self, bid, uid, u, core_root, now
                            )
                            _imp = SocialEngine._impulse_pick(
                                self, bid, uid, u, now,
                                tier=str(_imp_tier or ""),
                                affection=_imp_aff,
                                core_root=core_root,
                            )
                            if _imp:
                                impulses.append((bid, uid, u, _imp))
                                continue
                            # 逐人一行的话，一轮里有几十上百个人都走这条（念头够了但手上
                            # 没有一件具体的事）。归到本轮汇总的「没由头」里。
                            self._round_skips["没由头"] = self._round_skips.get("没由头", 0) + 1
                            logger.debug(f"[autonomous_social] {uid} 念头到了但没由头，不找话说")
                            continue
                        # v4.1.0 报备：这一轮派生出「正在…」且与上次报备不同时，
                        # 单独排一条报备。排在建 job 的最前面——对方要知道她去忙了，
                        # 这件事比「另起一个话题」急。
                        for a in picks:
                            _rep_text = SocialEngine._report_from_anchor(
                                self, bid, uid, u, a, now
                            )
                            if _rep_text:
                                reports.append((bid, uid, u, _rep_text))
                        # **每条由头各占一个候选位**（v1.28.6）。原来是 `picks[:1]`：
                        # 派生出来的第二、第三条当晚就过期作废，下一轮重新派生、又只发
                        # 第一条——用户看到的就是「每次都是同样那几个话题」。同一个人
                        # 一轮里最多说 ANCHOR_ROUND_PER_USER 件不同的事，且同一件由头
                        # 一辈子只说一次（`consume` 在真发出去时才消费）。
                        for a in picks[:ANCHOR_ROUND_PER_USER]:
                            anchored.append((bid, uid, u, urge, a))
                    picked = self._thread_pick(bid, now, bot_state)
                    if picked:
                        threads.append((bid, *picked))
                    looped = self._loop_pick(bid, now, bot_state)
                    if looped:
                        loops.append((bid, *looped))
                    closed = self._closer_pick(bid, now, bot_state)
                    if closed:
                        closers.append((bid, *closed))
                    for uid, u, kind in self._greet_pick(bid, now, bodies.get((bid, instance)), core_root):
                        greets.append((bid, uid, u, kind, ""))
                except Exception as e:
                    if throttle.allow(f"bot.round.{bid}"):
                        logger.warning(
                            f"[autonomous_social][{bid}] 本轮结算出错，这个角色这轮不参与"
                            f"（其它角色照常）：{e}" + throttle.summary(f"bot.round.{bid}")
                        )

        # 把近况写回给 Core：她被冷落了几个、刚替谁主动开过口。
        # 写失败不影响发送，但要在状态页看得见（原来静默 return，表现是两边像没装）。
        # 冷落计数改为**按角色**各记各的（顶层那个是跨角色取 max，单文件单字段会让
        # 所有人共享最糟的那一个）。
        try:
            # 先定角色数：多 Bot 时顶层 ignored_streak 不写（防串台）。
            # 这一步必须在写回循环**之前**——晚于 set_ignored_streak 的话，
            # 第一轮心跳时 _roles 还是默认的 1，顶层会被写一次并从此冻结，
            # 所有角色长期看到一个不属于自己的冷落计数。
            self.signals.set_role_count(len(bots))
            for bid in bots:
                self.signals.set_ignored_streak(
                    self.state.max_no_reply_streak(bid), bid
                )
                # **按人**也记一份。角色级的 streak 只说得清「我最近有点冷清」，
                # 说不清是谁——而好感是用户级的，Core 那边要把被冷落换算成
                # 「对 TA 的好感下降」，必须知道是谁没理她。
                for uid, u in (self.state.bot(bid).get("users") or {}).items():
                    try:
                        streak = int(_num(u.get("no_reply_streak", 0) or 0))
                    except (TypeError, ValueError):
                        continue
                    if streak > 0:
                        self.signals.note_ignored(uid, streak, bid)
                # 她手上还开着的事（对方提了没下文的 + 她自己许下还没兑现的）：
                # **每轮重算并整体覆盖**。Core 靠它判断「这件事结了没有」，只增不减会让
                # 早就了结的事永远挂在她的提示词里（见 SignalsWriter.note_open_items）。
                self.signals.note_open_items(self._open_items(bid, now), bid)
            # 无条件重写：Core 那边靠 mtime 判信号是否过期，而心跳间隔远大于它的
            # 默认阈值，靠「内容没变就跳过」是撑不过去的。顺便把真实保鲜期写进
            # `ttl_seconds`（见 `_beat_signals`）。
            self._beat_signals()
        except Exception as e:
            self.log(f"写回社交信号失败: {e}")

        self._m["last_settled"] = now
        self._m["last_settled_users"] = settled_users
        self._m["last_ready"] = len(anchored) + len(greets)
        self._m["last_candidate"] = (len(anchored) + len(greets) + len(threads)
                                     + len(loops) + len(promises) + len(closers)
                                     + len(intimacies) + len(impulses)
                                     + len(reports))

        # No private candidates this round; still run group-level checks below.
        if not greets and not anchored and not threads and not loops and not closers \
                and not promises and not intimacies and not impulses and not reports:
            _why = ""
            if self._round_skips:
                _why = "（这一轮被跳过的原因：" + "、".join(
                    f"{name} {count}"
                    for name, count in sorted(
                        self._round_skips.items(), key=lambda kv: -kv[1]
                    )[:6]
                ) + "）"
            self.log("没有人攒够念头，本轮只是把时间补算上" + _why)
            # 没人可找时仍运行群级定时续接和破冰。
            if self.cfg.group_icebreak_enabled or self.cfg.group_silence_followup_enabled:
                try:
                    await self._run_icebreaks(bots, now)
                except Exception as e:
                    self.log(f"群破冰这一轮出错（不影响其它流程）：{e}")
            # G1：没冷场也可能该由她主动起个话头。
            if self.cfg.group_topic_enabled:
                try:
                    await self._run_group_topics(bots, now)
                except Exception as e:
                    self.log(f"群起话头这一轮出错（不影响其它流程）：{e}")
            # 早退也要落指标。`last_heartbeat` 是在 try_once 开头写进内存的，而落盘只
            # 发生在下面的发送段——于是**安静的时候仪表盘永远是死的**（last_heartbeat=0、
            # sent_total=0），而那恰恰是最需要它说话的时候：主人正要确认「她到底跑没跑」。
            self._persist_metrics()
            return

        # 每个角色这一轮的发送配额：只是防刷屏的护栏。节奏本身长在各自的
        # user_cooldown 与念头上，跟「上一个被找的人是谁」无关
        budget: Dict[str, int] = {
            bid: max(1, self.cfg.max_sends_per_round) for bid in bots
        }
        # The same user is normally served once per round; anchor sends use a separate count.
        # Count-based tracking keeps different candidate types on one shared budget.
        served: Dict[Tuple[str, str, str], int] = {}

        def candidate_instance(bid: str, uid: str, u: Dict[str, Any]) -> str:
            return candidate_scopes.get((bid, uid, str(u.get("umo") or "")),
                                        str(u.get("__platform") or ""))

        # 本轮「尝试」配额与基础设施熔断（见 ATTEMPT_PER_SEND）。
        # 这两样与 `budget` 的区别：`budget` 管「发出去几条」，它们管「能试几次」。
        # 混成一个数的话，模型否决（NO，一次成功的调用）会把发送配额吃掉；而完全不
        # 管尝试次数时，一个坏掉的 provider 会让整轮 550 个候选全都跑一遍。
        attempt_left: Dict[str, int] = {
            bid: max(2, int(self.cfg.max_sends_per_round) * ATTEMPT_PER_SEND)
            for bid in bots
        }
        skipped_no_attempt: Dict[str, int] = {}
        # 一轮内的共享熔断标志：同一轮里第一个候选撞见 provider 坏了，剩下的候选
        # 不再逐个撞墙（v1.28.2 之前没有它，实测一轮 550 个候选全跑一遍）。
        infra_down: Dict[str, bool] = {"on": False}
        round_stats: Dict[str, int] = {
            "jobs": 0, "attempts": 0, "sent": 0, "vetoed": 0, "infra": 0, "other": 0,
        }

        # 逐人生成、批量调度：下面各通道只**收集**候选成 job（收集阶段不 await 发送），
        # 全部攒齐后再统一交给 speak() 并发处理。job 带齐发送所需的一切，外加可选的
        # 「发送成功后的 post 动作」（念想写 miss_day、想要了写 intimacy_asked_at）。
        def job_of(
            bid: str,
            uid: str,
            u: Dict[str, Any],
            urge: float,
            preset: Optional[Tuple[str, Dict[str, Any]]],
            note: str,
            require_about_peer: bool = False,
            post: Optional[Any] = None,
            once: int = 1,
        ) -> Dict[str, Any]:
            # 不再把 `u` 塞进 job：`speak` 拿到锁之后会自己重新取一次
            # （`self.state.user(bid, uid)`），job 里那个引用是等锁前的旧快照。
            return {
                "bid": bid,
                "uid": uid,
                "instance": candidate_instance(bid, uid, u),
                "umo": str(u.get("umo") or ""),
                "persona_id": SocialEngine._record_persona(self, bid, uid, u),
                "priority": SocialEngine._care_route(self, bid, uid, u) == "owner",
                "urge": urge,
                "preset": preset,
                "note": note,
                "require_about_peer": require_about_peer,
                "post": post,
                # 这个人本轮最多被服务几次：1 = 除「由头」外的所有通道；
                # ANCHOR_ROUND_PER_USER = 由头通道（同一个人一轮说几件不同的事）。
                "once": max(1, int(once)),
            }

        jobs: List[Dict[str, Any]] = []

        async def speak(job: Dict[str, Any]) -> bool:
            """发一条、记账、记账后稍隔几秒。发不出（被否决/失败）不耗配额。

            「检查 + 占用」在拿到 per-(bot,uid) 锁之后、下一个 await 之前一次做完：
            `served[...] += 1` 占住这个人一次，`budget[bid] -= 1` 占住这个角色的名额
            （失败再还回去）。两件事都必须在锁内、中间不夹 await——同一角色下不同人的
            job 并发时各自的锁互不阻塞，若把占用留到 `await self._speak` 之后再做，
            它们会一起读到同一个 budget 值，把 max_sends_per_round 冲破。

            `once` 是这条 job 允许的**本轮服务次数上限**：除「由头」通道外都传 1
            （见 `job_of`），由头通道传 ANCHOR_ROUND_PER_USER。
            """
            bid = job["bid"]
            uid = job["uid"]
            slot = (bid, job["instance"], uid)
            preset = job["preset"]
            note = job["note"]
            once = int(job.get("once", 1) or 1)
            if budget.get(bid, 0) <= 0:
                return False
            if infra_down["on"] or providers_exhausted():
                return False
            # 尝试配额：只花在「还有机会发出去」的候选上。见 ATTEMPT_PER_SEND。
            if attempt_left.get(bid, 0) <= 0:
                skipped_no_attempt[bid] = skipped_no_attempt.get(bid, 0) + 1
                return False
            # 短临界区：只做「检查 + 占位 + 取 u」。`_speak` 里有两次 LLM 调用
            # （秒级~数十秒），锁跨过它们就会把 `observe` 堵在锁上（它是
            # EventMessageType.ALL 的入口，同一个人连发两条消息时第二条要等第一条
            # 生成+发送完），而且第一条的 `record_outgoing` 会把 out 记在 in 前面，
            # conversation 顺序倒置 —— 正是这段注释声称要防的事，实际由锁的粒度造成。
            # 所以生成/发送放锁外，写回（退还/记账）时再取一次锁（读改写分离）。
            # 锁是 per-(bot,uid) 的，所以发 A 的时候不会把发 B 一起堵住。
            async with self._user_lock(bid, uid):
                if budget.get(bid, 0) <= 0 or served.get(slot, 0) >= once:
                    return False
                if infra_down["on"] or attempt_left.get(bid, 0) <= 0:
                    return False
                u = SocialEngine._live_private_user(self, bid, uid)
                if (u is None or not job["umo"] or str(u.get("umo") or "") != job["umo"]
                        or SocialEngine._record_persona(self, bid, uid, u) != job["persona_id"]
                        or SocialEngine._route_reason(self, bid, uid, u)[0]):
                    return False
                # 检查与占用之间不能有 await，否则并发进来的同角色 job 会挤进这个窗口。
                served[slot] = served.get(slot, 0) + 1
                budget[bid] -= 1
                attempt_left[bid] -= 1
                if preset is not None:
                    _sent_txt, preset_meta = preset
                    # per-user 差异化的第二条通道。与 `_tier_note` 一起构成
                    # 「同一个人设、同一件事，对不同的人说出不同的话」所需的全部差异。
                    # 放在这里而不是各个 meta 构造点：那样六条通道要各写一遍，漏一条
                    # 那条就退回共享字幕。
                    preset_meta.setdefault("_interest", u.get("interest"))
                    preset_meta.setdefault("_message_count", u.get("message_count", 0))
                    preset_meta.setdefault("_avg_reply_seconds", u.get("avg_reply_seconds", 0.0))
            try:
                sent, result = await self._speak(
                    bid, uid, u, job["urge"], now, preset=preset,
                    require_about_peer=job["require_about_peer"],
                )
            except BaseException:
                # 生成/发送抛异常时把占的位和名额还回去：调用方只记一行
                # 「发送任务异常」，没人归还的话这一轮这个人和这个角色都被占死，
                # 后面的候选跟着少发。退还之后再抛，别把异常吞掉。
                async with self._user_lock(bid, uid):
                    served[slot] = max(0, served.get(slot, 1) - 1)
                    budget[bid] += 1
                    # P3-12：attempt_left 也要还。它记的是「这条候选花掉的尝试配额」，
                    # 而异常说明根本没走完发送流程；不还的话，一次 provider 抖动就会
                    # 把这一轮剩下的候选全挡在「尝试配额用尽」之外，且没人补回来。
                    attempt_left[bid] = attempt_left.get(bid, 0) + 1
                raise
            round_stats["attempts"] += 1
            if not sent:
                # 写回（重新取锁）：没发成就把占的位和名额都还回去，让后面的候选还有机会。
                async with self._user_lock(bid, uid):
                    served[slot] = max(0, served.get(slot, 1) - 1)
                    budget[bid] += 1
                    # 这里**不退** attempt_left：它记的是「这条候选真的去试了一次」，
                    # 发送失败/被否决同样算试过。P3-12 只在异常分支退（那才是没走完
                    # 流程）；这里也退的话 `max_sends_per_round` 的尝试上限就形同虚设
                    # （tests/test_v12742_round_and_quotes.py 的 AttemptGate 钉的就是它）。
                if self._is_infra_note(result):
                    round_stats["infra"] += 1
                    # 同一 provider 的下一个请求只会得到同样的结果：立起共享标志，
                    # 这一轮剩下的候选在进锁前就退出（测试 test_infra_failure_stops_the_rest_of_the_round）。
                    infra_down["on"] = True
                elif "不该说" in result or "不想说" in result:
                    round_stats["vetoed"] += 1
                else:
                    round_stats["other"] += 1
                try:
                    _cat = self._block_category(result)
                    self._round_skips[_cat] = self._round_skips.get(_cat, 0) + 1
                    if _cat == "其它":
                        _k = " ".join(str(result).split())[:46]
                        self._round_skip_samples[_k] = (
                            self._round_skip_samples.get(_k, 0) + 1
                        )
                except Exception:
                    pass
                # **逐人的结果只进 debug**。这行原来是 `self.log()`，而 `self.log()`
                # 在 cfg.debug=true 时走 INFO——线上就是它把日志刷成 550 行一轮。
                # 详细状态仍可从 /自主社交状态 的「最近决定」里看到，不必靠日志。
                logger.debug(f"[autonomous_social] {note}{uid} → {result}")
            if not sent:
                # 模型自己否决的另记在 veto_total；这里记的是「这一条最终没发出去」。
                # 两者会重叠，但方向不同：一个说「她不想说」，一个说「没发成」。
                self._count_block(result)
                self._note_decision(uid, f"没发：{result}")
                return False
            round_stats["sent"] += 1
            self.log(f"{note}{uid} → {result}")
            self._note_decision(uid, f"发了：{note}")
            post = job.get("post")
            if post is not None:
                # post 直接改 user dict（念想写 miss_day、想要了写 intimacy_asked_at），
                # 与 observe 的记账共用一把锁。
                async with self._user_lock(bid, uid):
                    post()
            if budget.get(bid, 0) > 0:
                # 这一轮还会找下一个人：稍微隔开几秒，别一口气把所有话说完
                await asyncio.sleep(random.uniform(2.0, 5.0))
            return True

        # 优先级：问候（有时间窗，错过就没了）> 追问（话正热着）> 回访（到点的事）
        # > 另起话题（念头攒满）> 收场。收场排最后：前三条都是「有正事说」，
        # 收场是「没正事也别冷着」。
        #
        # **这个优先级管的是「谁拿到这一轮的名额」，不是「谁先到线上」**：job 按这个
        # 顺序创建，而 `served`/`budget` 是在 per-user 锁内按创建顺序扣的，所以名额
        # 确实按优先级分配。但真正**发出**的先后取决于各自 LLM 返回的快慢
        # （`batch_send_concurrency` 默认 3，几条是并发跑的）—— 原来这里读起来像
        # 「高优先级先发出去」，那在并发下不成立，别按它去理解线上顺序。
        #
        # **每轮必须给「另起话题」留一个名额**。原来每轮只有 max_sends_per_round
        # （默认 3）条，前三条通道各有一个名额就吃光了——于是「她想找某个人说话」
        # 这个主通道整轮一条都发不出。那条通道恰恰是**关系最亲的人**唯一会走的
        # 通路（问候只有早/晚两个时间窗），所以表现是「好感最高的那个人一天收不到
        # 一条」。前三条有窗口期、错过还有下一次，另起话题没有——它攒的是念头。
        #
        # 做法：有 anchored 候选的角色，前三条通道合起来最多用 budget-1 条，把最后
        # 一条留给它（只在还有富余时留，不会把前三条压到 0）。以前是把整轮配额统一
        # 减 1——那既没给 anchored 留出名额，又让 max_sends_per_round=3 实际只发 2 条
        # （与面板说明对不上）。
        _anchored_bids = {row[0] for row in anchored}
        _pre_cap = {
            b: (max(0, budget.get(b, 0) - 1) if budget.get(b, 0) >= 2 else budget.get(b, 0))
            for b in _anchored_bids
        }
        _pre_used: Dict[str, int] = {}

        def pre_take(bid: str) -> bool:
            """前三条通道还能不能再占一条（给 anchored 留的那条不被它们吃掉）。"""
            cap = _pre_cap.get(bid)
            if cap is None:
                return True
            if _pre_used.get(bid, 0) >= cap:
                return False
            _pre_used[bid] = _pre_used.get(bid, 0) + 1
            return True

        # 问候：没有正事，随口说一句，看 TA 回不回。
        #
        # 触发不再是「到点了 + 今天还没问候过」——那是日历，真人打招呼看的是
        # **距上次说上话多久了**。所以这里纯静音时长驱动，隔了够久就能说，一天说几次
        # 由关系档和这句话当下的分量决定。
        for bid, uid, u, kind, _reason in greets:
            if budget.get(bid, 0) <= 0 or SocialEngine._route_reason(self, bid, uid, u)[0]:
                continue
            instance = candidate_instance(bid, uid, u)
            with SocialEngine._account_scope(self, bid, instance):
                tier, aff, warmth = self._tier_of(bid, uid, u, core_root, now)
                picks = self._anchor_pick(
                    u, bodies.get((bid, instance)), now, limit=1, tier=tier,
                    affection=aff, warmth=warmth,
                    last_talk=self._core_last_interaction(core_root, bid, uid),
                )
            if not pre_take(bid):
                continue
            meta = greet_meta(kind)
            meta["tier_note"] = anchors.tier_note(tier, aff, warmth)
            if picks:
                a = picks[0]
                meta["anchor"] = dict(a)
                meta["anchor_fact"] = anchor_sentence(a)
                meta["about"] = str(a.get("about", ""))
                _preset_text = anchor_sentence(a)
            else:
                # v4.1.0：问候条件满足了就必须进候选。以前这里没有由头就 continue，
                # 于是「早上的日程很平淡」的那些天，整条早安直接消失——用户验收里
                # 明确要求早安稳定。由头只是加分项，不是前提：没有由头就只给写法
                # 要求，让她自己造一句；**不编事件**（anchor_fact 留空）。
                meta["anchor"] = {}
                meta["anchor_fact"] = ""
                meta["about"] = ""
                _preset_text = "跟TA打个招呼"
                SocialEngine._intent_trace(
                    self, "considered", code="greet_no_anchor",
                    detail=f"问候没有由头，按状态直接打招呼（{kind}）",
                    category="greet",
                )
            label = {"morning": "早安", "night": "晚安"}.get(kind, "打个招呼")
            # 这里**不**开 require_about_peer。
            #
            # 那一道是给「念想」通道的：没有正事、只是想起一个人，整条却不提对方，
            # 那就是在讲自己的日记（197 条真实记录里最扎手的问题）。
            #
            # 但问候/分享恰恰相反：由头本身就是「她这边刚发生的一件具体的事」，
            # 「楼下便利店的关东煮今天有蟹棒诶」**正是真人会发的话**——真人分享自己
            # 看到的东西时不会句句带「你」。按「必须出现第二人称」去卡这一类，
            # 实测一天 155 个候选里 84 个被拦掉，量直接归零。
            jobs.append(job_of(
                bid, uid, u, 0.0, (_preset_text, meta), f"问候（{label}） "
            ))

        for bid, uid, u, kind, reason, gap in sorted(threads, key=lambda item: item[5]):
            _about = str(u.get("last_message", "") or "")
            if kind == "continue":
                # v2.1.8：continue 的动机要指向「上一次聊到的事」。对方没留过话
                # 时取她最后一句；以前一律 last_message，空的时候模型只能泛泛
                # 来一句「在吗」——用户说的「聊完一句就不会继续」有一半是这个。
                _about = SocialEngine._continue_topic(u) or _about
            if not _about.strip():
                continue
            if budget.get(bid, 0) <= 0 or not pre_take(bid):
                continue
            meta = thread_meta(
                kind,
                about=_about,
                asked=str(u.get("last_spoken_text", "") or ""),
                # continue 用得到：沉默 20 分钟和沉默 5 小时是两种说法（接话 vs 问人去哪了）
                silence_minutes=gap / 60.0,
            )
            jobs.append(job_of(bid, uid, u, 0.0, (reason, meta), f"{kind}（沉默 {gap / 60:.0f} 分钟）"))

        for bid, uid, u, about, overdue in sorted(loops, key=lambda item: -item[4]):
            if not str(about or "").strip():
                continue
            if budget.get(bid, 0) <= 0 or not pre_take(bid):
                continue
            # 这条线索是不是「追问过、对方还没回音」？是的话这一轮按复核语气问，
            # 而不是当成一件新事从头问（48 小时内有效，见 threads.loop_review_pending）。
            _review = False
            try:
                _review = bool(loop_review_pending(u, about, now))
            except Exception as e:
                self.log(f"判断追问复核失败（按新话题问）: {e}")
                _review = False
            if _review:
                _gate_note(
                    self,
                    "followup_review",
                    f"追问「{about[:20]}」还没回音，这一轮按复核语气问",
                    about=str(about or "")[:40],
                )
            jobs.append(job_of(
                bid, uid, u, 0.0,
                (loop_reason(about), loop_meta(about, review=_review)),
                f"回访「{about}」（到期 {overdue / 60:.0f} 分钟后）",
            ))

        # 轮转：先按「最久没联系的优先」，念头只做同分次序。
        #
        # 原来是按念头降序。真实记录里 129 条有 100 多条落在同样 6 个人身上
        # （示例用户 100000001 收了 3 次、100000002 收 3 次、100000003 收 3 次…），
        # 另外 166 个人一条没收到。原因：**不回复的人的念头会一路涨到封顶 2.80，
        # 每轮都排第一**；会回复的人发完就清零，永远排在后面。插件等于只在跟
        # 从不回复的人说话。按 last_sent 升序就能把它摊开。
        # 排序分两层：**先关系档，同档内再按「最久没联系」。
        #
        # 原来只有后一层，而每轮只有 3 条、队列里有 176 个人——于是好感 100 的那位
        # 和陌生人在同一个队列里排队，她一天可能一条都收不到。这是「她不知道自己在
        # 对谁上心」的直接后果：**她算得出好感，算完却不用在选人上。**
        #
        # 为什么不是直接按好感排：那样就回到「6 个人霸占 100 多条、166 个人一条没有」
        # 那个更早的问题（念头涨到封顶的人每轮都排第一）。**同档内保持 last_sent
        # 轮转**，于是同一档里没人会被饿死，各档之间又按亲疏分出先后。
        #
        # v2.1.2：特别关心排最前。理由跟上面相反的那条一样具体——名单是主人亲口
        # 点的人，可她一轮只有 3 条名额，按关系档排的话名单里的人跟别人同档竞争、
        # 排在「最久没联系」后面，最后又轮不到。置顶只影响**谁先拿到本轮名额**，
        # 各人的间隔/日上限/小时配额仍然照旧生效，不会变成刷屏。
        # 日程报备（v4.1.0）：她刚要去做下一件事。排在所有通道之前——去过日子这件事，
        # 对方需要先知道，否则半小时后收到的「在干嘛」会像没头没脑。
        def _report_post(_bid: str, _uid: str, _text: str, _at: float) -> None:
            try:
                _u = self.state.user(_bid, _uid)
                _u["report_activity"] = _text
                _u["report_activity_at"] = _at
                self.state.mark_dirty()
            except Exception as e:
                logger.debug(f"[autonomous_social] 记报备失败（{_uid}）：{e}")

        for bid, uid, u, _rep in reports:
            if budget.get(bid, 0) <= 0:
                continue
            instance = candidate_instance(bid, uid, u)
            with SocialEngine._account_scope(self, bid, instance):
                why = self.gate_reason(bid, uid, u, now, bodies.get((bid, instance)))
            if why:
                self._count_block(why)
                _cat = self._block_category(why)
                self._round_skips[_cat] = self._round_skips.get(_cat, 0) + 1
                logger.debug(f"[autonomous_social] 该报备但没说（{uid}）：{why}")
                continue
            jobs.append(job_of(
                bid, uid, u, 0.0,
                (_rep, report_meta(_rep)),
                f"日程刚切换，报备一句（{_rep}）",
                post=lambda _b=bid, _u=uid, _t=_rep, _n=now: _report_post(_b, _u, _t, _n),
            ))
            SocialEngine._intent_trace(
                self, "considered", code="report", detail=f"日程刚切换：{_rep}",
                intent=_rep, category="report",
            )

        anchored.sort(key=self._candidate_sort_key)
        # 走「另起话题」之前，前三条通道已经按 pre_cap 让出了名额（见上）。
        for bid, uid, u, urge, a in anchored:
            # 由头通道允许一个人一轮里说几件不同的事（ANCHOR_ROUND_PER_USER）。
            # 同一条由头一辈子只说一次由 `consume` 保证，跟这里的计数无关。
            if budget.get(bid, 0) <= 0:
                continue
            instance = candidate_instance(bid, uid, u)
            with SocialEngine._account_scope(self, bid, instance):
                why = self.gate_reason(bid, uid, u, now, bodies.get((bid, instance)))
            if why:
                self._count_block(why)
                # 逐人一行会把日志刷成「两百行同一个原因」（见 __init__ 里
                # `_round_skips` 的注释）。按分类聚到本轮汇总里。
                _cat = self._block_category(why)
                self._round_skips[_cat] = self._round_skips.get(_cat, 0) + 1
                logger.debug(f"[autonomous_social] 有由头但没说（{uid}）：{why}")
                continue
            jobs.append(job_of(
                bid, uid, u, urge,
                (anchor_sentence(a), anchor_meta(a)),
                f"因为{a.get('about')} urge={urge:.2f} ",
                once=ANCHOR_ROUND_PER_USER,
            ))

        # 兑现承诺排在「另起话题」之后：她是自己答应过这件事的，理由比随口找个话题足。
        for bid, uid, u, about in promises:
            if budget.get(bid, 0) <= 0 or SocialEngine._route_reason(self, bid, uid, u)[0]:
                continue
            jobs.append(job_of(
                bid, uid, u, 0.0, (f"该兑现「{about}」了", promise_meta(about)),
                f"兑现承诺「{about}」 ",
            ))



        # 「想要了」：只对真的做过色色、且此刻欲望涨上来的人主动问一句（可不可以）。
        def _intimacy_post(_bid: str, _uid: str) -> None:
            self.state.user(_bid, _uid)["intimacy_asked_at"] = now
            self.state.mark_dirty()

        for bid, uid, u in intimacies:
            if budget.get(bid, 0) <= 0 or SocialEngine._route_reason(self, bid, uid, u)[0]:
                continue
            jobs.append(job_of(
                bid, uid, u, 0.0,
                (_intimacy_reason(), _intimacy_meta()),
                "想要了（主动问一句可不可以）",
                post=lambda _b=bid, _u=uid: _intimacy_post(_b, _u),
            ))

        # 冲动层（v4.1.0）：她手上没有具体的事，只是想说句话。排在所有通道之后，
        # 所以不会挤掉「真有话说」的人；配额与冷却在 impulse 里，这里只做与其它
        # 通道一致的闸门检查（睡觉/安静时段/间隔/没回）。
        def _impulse_post(_bid: str, _uid: str, _at: float) -> None:
            # 配额在**真发出去之后**才扣：被闸门挡下的人不该白丢一次任性，
            # 但失败也不退还（见 impulse.note_used），否则一直失败就会一直重试。
            try:
                impulse.note_used(
                    self._impulse_quota(_bid),
                    _at,
                    self._clock_offset_for(_bid),
                )
                self.state.mark_dirty()
            except Exception as e:
                logger.debug(f"[autonomous_social] 记任性配额失败（{_uid}）：{e}")

        for bid, uid, u, imp in impulses:
            if budget.get(bid, 0) <= 0:
                continue
            instance = candidate_instance(bid, uid, u)
            with SocialEngine._account_scope(self, bid, instance):
                why = self.gate_reason(bid, uid, u, now, bodies.get((bid, instance)))
            if why:
                self._count_block(why)
                _cat = self._block_category(why)
                self._round_skips[_cat] = self._round_skips.get(_cat, 0) + 1
                logger.debug(f"[autonomous_social] 想说话但没说（{uid}）：{why}")
                continue
            _label = str(imp.get("label") or "")
            jobs.append(job_of(
                bid, uid, u, 0.0,
                (str(imp.get("text") or ""), impulse_meta(str(imp.get("kind") or ""), _label)),
                f"她自己想说话（{_label or imp.get('kind')}）",
                post=lambda _b=bid, _u=uid, _t=now: _impulse_post(_b, _u, _t),
            ))
            SocialEngine._intent_trace(
                self, "impulse", code=str(imp.get("kind") or ""),
                detail=f"冲动层进了候选：{_label}",
                intent=str(imp.get("text") or ""), category="impulse",
            )

        for bid, uid, u, reason in closers:
            if budget.get(bid, 0) <= 0:
                continue
            hung = (now - _num(u.get("last_sent", 0) or 0)) / 3600.0
            # 已读续接：对方回过（那句回话走的是正常聊天链路，不是插件发的）之后又
            # 没声了，这时候补的一句该**接着那几句说**。没有素材时退回老做法。
            jobs.append(job_of(
                bid, uid, u, 0.0,
                (
                    reason,
                    closer_meta(
                        str(u.get("last_spoken_text", "") or ""),
                        recent_exchange(u, 3),
                    ),
                ),
                f"收场（那句悬了 {hung:.1f} 小时）",
            ))

        # 同一账号保留回合配额；定向照顾优先分配名额，但不预支发送成功。
        jobs = [job for job in jobs if not SocialEngine._route_reason(self, job["bid"], job["uid"],
                {"umo": job["umo"], "__persona_id": job["persona_id"]})[0]]
        # v3.0.8：上一轮因基础设施失败（模型不可用/超时）被拦下的候选，这一轮
        # 排到同优先级的最前面再试一次——「拦了以后永远补不上」的另一半在这里。
        def _hold_first(job: Dict[str, Any]) -> Tuple[bool, bool]:
            _held = False
            try:
                _uu = self.state.find_user(job["bid"], job["uid"])
                _held = bool(isinstance(_uu, dict) and _uu.get("infra_hold"))
            except Exception:
                _held = False
            return (not job["priority"], not _held)

        # v4.3.9：名额不再先给主人。
        #
        # 原来 _hold_first 只看 job["priority"]（= 是不是主人），554 个用户时
        # 本轮名额（默认 4）永远被主人占满，新认识的人天然排尾。
        # 现在按三样打分：关系阶段、最近活跃、以及原有 priority 作为小权重。
        def _job_score(job: Dict[str, Any]) -> float:
            score = 3.0 if job.get("priority") else 0.0
            try:
                _u = self.state.find_user(job["bid"], job["uid"]) or {}
            except Exception:
                _u = {}
            try:
                last_seen = float(_u.get("last_seen") or 0.0)
            except (TypeError, ValueError):
                last_seen = 0.0
            if last_seen:
                age_days = max(0.0, (now - last_seen) / 86400.0)
                score += max(0.0, 3.0 - min(age_days, 30.0) * 0.1)
            tier = str(_u.get("relation_tier") or "")
            score += {"close": 3.0, "familiar": 2.0, "acquaintance": 1.0}.get(tier, 0.0)
            return score

        jobs.sort(key=lambda job: (-_job_score(job), _hold_first(job)))
        round_stats["jobs"] = len(jobs)
        # 分发前先看 provider 是不是正处在失败退避里：在的话这一轮一条都不用试。
        # 原来没有这道闸：每个候选都进 _speak → _compose 拿到 provider 再查退避
        # → 查到了返回 None → 引擎记「LLM 不可用」。550 个候选就是 550 行日志，
        # 而它们本来一秒就能判定出来「这个 provider 现在不能用」。
        # v4.3.7：只有**所有** provider 都在退避时才整轮跳过（见 _providers_all_backoff）。
        backoff_left = SocialEngine._providers_all_backoff(self)
        if backoff_left > 0:
            infra_down["on"] = True
            if throttle.allow("round.llm_backoff", window=600.0):
                logger.warning(
                    f"[autonomous_social] LLM 处于失败退避中（还剩 {int(backoff_left)} 秒），"
                    f"本轮 {len(jobs)} 个候选全部跳过，不逐个重试"
                    + throttle.summary("round.llm_backoff")
                )
        if jobs and providers_exhausted():
            self._m["last_failure"] = "严格指定的主动模型均处于熔断，等待恢复探测"

        async def speak_scoped(job: Dict[str, Any]) -> bool:
            # 按实时绑定读取并核验候选快照；不能用旧 persona 重新绑定用户。
            with SocialEngine._account_scope(self, job["bid"], job["instance"]):
                return await speak(job)

        limit = max(1, int(self.cfg.batch_send_concurrency))
        if limit == 1:
            # 串行分支也要隔离单个候选的异常：并发分支早就用 try/except 挡住了，
            # 而这里没有 —— 一个人炸了会带走整轮（后面的候选不发了、
            # `_persist_metrics` 不执行、还记一次 crash_streak 退避）。
            for job in jobs:
                try:
                    await speak_scoped(job)
                except Exception as exc:
                    self.log(f"发送任务异常（{job['uid']}）：{exc}")
        else:
            sem = asyncio.Semaphore(limit)

            async def _dispatch(job: Dict[str, Any]) -> None:
                async with sem:
                    try:
                        await speak_scoped(job)
                    except Exception as exc:  # 单个候选炸了不该带走这一轮其它人的发送
                        self.log(f"发送任务异常（{job['uid']}）：{exc}")

            await asyncio.gather(*(_dispatch(job) for job in jobs))

        # 一轮一行汇总。这是本轮「到底发生了什么」的唯一 INFO：候选几个、真的试了几次、
        # 发了几条、被否决几条、被闸门挡下几条（按原因）。原来这些信息分散在几百行
        # 逐人日志里，既看不出结论，又淹掉了真正该看的东西。
        self._m["last_round"] = dict(round_stats)
        self._m["last_round_skips"] = dict(self._round_skips)
        _skip_text = ""
        if self._round_skips:
            _skip_text = "；闸门挡下 " + "、".join(
                f"{name} {count}"
                for name, count in sorted(
                    self._round_skips.items(), key=lambda kv: -kv[1]
                )[:4]
            )
        skipped = sum(skipped_no_attempt.values())
        if round_stats["jobs"] or skipped or _skip_text:
            logger.info(
                f"[autonomous_social] 本轮候选 {round_stats['jobs']} 个，"
                f"尝试 {round_stats['attempts']} 次，发出 {round_stats['sent']} 条，"
                f"模型否决 {round_stats['vetoed']} 条，"
                f"其它未发 {round_stats['other']} 条"
                + (f"，尝试配额用完跳过 {skipped} 个" if skipped else "")
                + _skip_text
                + (
                    "；发前自评 "
                    + "/".join(
                        f"{k} {v}" for k, v in sorted(self._round_review.items())
                    )
                    if self._round_review
                    else ""
                )
                + (
                    "；这些被归进「其它」的原因："
                    + "、".join(
                        f"{k}（{v}）"
                        for k, v in sorted(
                            self._round_skip_samples.items(), key=lambda kv: -kv[1]
                        )[:3]
                    )
                    if self._round_skip_samples
                    else ""
                )
            )

        # 运行指标刷盘：容器侧不用开日志就能从 state.json 的 _runtime 段判断
        # 「她到底跑起来没、卡在哪一步」。只存数字与短标签。
        self._persist_metrics()

        # 群冷场破冰：每个角色一轮最多给一个冷群破冰，别一口气把好几个群都点一遍。
        # 破冰与私聊发送各走各的配额，不与 per-user 互抢。
        # 这两条 await 在整轮的最末尾：异常逃出去 = 这一轮白跑 + `run()` 崩溃退避
        # （30s→30min），而且每轮复发。runner 内部已经按角色隔离，这里再兜一层。
        if self.cfg.group_icebreak_enabled or self.cfg.group_silence_followup_enabled:
            try:
                await self._run_icebreaks(bots, now)
            except Exception as e:
                self.log(f"群破冰这一轮出错（不影响其它流程）：{e}")
        # G1：不只在冷场时——她也可以在群里主动起个新话头。
        if self.cfg.group_topic_enabled:
            try:
                await self._run_group_topics(bots, now)
            except Exception as e:
                self.log(f"群起话头这一轮出错（不影响其它流程）：{e}")

    def _is_known_bot_peer(self, uid: str) -> bool:
        """uid 是不是「同一进程里的另一台 bot」（兄弟 bot）。

        名单读不出来时一律当**真人**：这是 v1.28.16 才打开的新路径，名单坏了
        就该退回旧行为（人类用户照常，不给任何人加一道莫名其妙的闸）。
        """
        try:
            return str(uid or "") in self.state.known_bot_ids()
        except Exception:
            return False

    def _bot_peer_gate_reason(
        self, bid: str, uid: str, u: Dict[str, Any], now: float
    ) -> str:
        """这批目标是不是兄弟 bot、现在能不能主动找它（v1.28.16）。

        `uid in self.state.known_bot_ids()` 是唯一判据，与 observe 侧同一份名单；
        名单读不出来时一律当真人（不改变老行为）。`today` 按**她所在城市**的日期取，
        与 greet / 破冰那些按城市日期记的账同一个口径。
        """
        if not SocialEngine._is_known_bot_peer(self, uid):
            return ""
        try:
            today = self._moment_of(bid, now).strftime("%Y-%m-%d")
        except Exception:
            today = ""
        return bot_peer_block_reason(u, now, today)

    def _private_allowed(self) -> bool:
        """私聊侧总开关（`allow_private_chat`，默认开）。

        关掉后她不在私聊里主动说话：主动消息、续话、追话、念想、私聊连发全部停。
        取不到配置按开处理——旧配置没有这个键时行为不变。
        """
        try:
            if not bool(getattr(self.cfg, "allow_private_chat", True)):
                return False
            # v2.2.47：「只主动群聊」开着就不在私聊里主动开口。
            return not bool(getattr(self.cfg, "group_only", False))
        except Exception:
            return True

    def _group_allowed(self) -> bool:
        """群聊侧总开关（`allow_group_chat`，默认开）。

        关掉后群聊侧全部停：心流接话、冷场破冰、起话头、群连发。
        """
        try:
            if not bool(getattr(self.cfg, "allow_group_chat", True)):
                return False
            # v2.2.47：「只主动私聊」开着就不在群里主动开口。
            return not bool(getattr(self.cfg, "private_only", False))
        except Exception:
            return True

    async def _speak(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        urge: float,
        now: float,
        *,
        allow_veto: bool = True,
        preset: Optional[Tuple[str, Dict[str, Any]]] = None,
        require_about_peer: bool = False,
    ) -> Tuple[bool, str]:
        """把念头变成一条消息。返回 (是否发出, 说明文本)。

        只做一件事：把「正在输入」的收尾包住——开始生成时点亮，不管是从哪条路
        退出（发出、模型否决、验收拦下、发送失败、抛异常）都停掉。
        真正的逻辑在 `_speak_inner`。
        """
        # v2.2.10：私聊总开关。关掉就整条路不生成（不是发出去再拦）。
        if not _private_gate(self):
            return False, "私聊主动已关闭（allow_private_chat=false）"
        umo = str(u.get("umo", "") or "")
        try:
            return await self._speak_inner(
                bid, uid, u, urge, now,
                allow_veto=allow_veto, preset=preset, require_about_peer=require_about_peer,
            )
        finally:
            if umo:
                try:
                    await self.input_state.stop(umo)
                except Exception as exc:  # pragma: no cover - 纯装饰
                    logger.debug(f"[autonomous_social] 停输入状态失败: {exc}")

    async def _speak_inner(
        self,
        bid: str,
        uid: str,
        u: Dict[str, Any],
        urge: float,
        now: float,
        *,
        allow_veto: bool = True,
        preset: Optional[Tuple[str, Dict[str, Any]]] = None,
        require_about_peer: bool = False,
    ) -> Tuple[bool, str]:
        """（实现）把念头变成一条消息。返回 (是否发出, 说明文本)。

        allow_veto=True 时模型可以回答「现在不该说」，这是自动循环的默认；手动触发
        传 False —— 主人明确要看效果，就别再替他否决了。

        preset 用于「跟进断掉的话」：那条的动机不是从念头里长出来的，不能交给
        generate_reason 重新找一个开口的理由。
        """
        # `now` 是这一**轮**心跳开始时刻，而一轮里前面的人各跑了两次 LLM，
        # 轮到这个人时它可能已经是几十秒到几分钟前。下面的闸门与记账
        # （`_track_aggression` 写 `aggr_note_at`、`_note_giveup` 写 `quiesced_at`）
        # 都当它是「现在」用，与同一函数里其它 `self._time()` 的口径分裂。
        # 这里重取一次，全函数统一；轮次指标仍用 `try_once` 那个 now。
        now = self._time()
        umo = str(u.get("umo", "") or "")
        # v4.1.0：这次裁决的上下文。闸门与发送分支都会被 _record_gate / _intent_trace
        # 顺手读它，把「对谁、因为什么」写进中文记录（/asc 为什么 读的就是这个）。
        # 只存四个标量，不进 prompt、不参与判定。
        self._intent_ctx = {"bid": bid, "uid": uid, "umo": umo, "intent": "", "category": "", "score": None}
        route_code, route_text = SocialEngine._route_reason(self, bid, uid, u)
        if route_code:
            return _gate_blocked(self, route_code, route_text)
        # 基线从 state.user 取，与末尾复查同一来源（测试桩里传入的 u 可能是副本）。
        # 轻量桩没有 state 时退回传入的 u，保持 fail-open。
        try:
            _base_user = self.state.user(bid, uid)
        except Exception:
            _base_user = u
        peer_revision = private_turn.peer_revision(_base_user)
        persona_at_start = SocialEngine._record_persona(self, bid, uid, _base_user)
        if allow_veto and private_turn.awaiting_reply(_base_user, now):
            return _gate_blocked(
                self, "awaiting_reply",
                "上一条主动消息仍在等待对方回复，收到真实新消息前不再自动联系",
            )
        if not umo:
            return _gate_blocked(self, "no_session", "没有可用的会话来源（umo），发不出去")
        # v2.2.4：WebChat 不主动发消息（面板里本来就会说话，主动敲他没意义）。
        if _platform_skipped(umo):
            return _gate_blocked(self, "platform_skipped", "这个平台不主动发消息")

        # 发送侧熔断：平台发不出去的时候，先把消息写好再失败是纯浪费。
        # 这道闸必须开在调 LLM 之前，否则它根本挡不住任何开销。
        breaker = self.send_breaker_left(bid)
        if breaker > 0:
            return _gate_blocked(self, 
                "breaker_open",
                f"发送侧熔断中（还剩 {int(breaker / 60)} 分钟），本轮不生成任何内容",
                left_seconds=round(breaker, 1),
            )

        # v2.1.5 平台熔断：账号级拒发连续两次就停两小时。与上面那道「按角色熔断」
        # 同理，必须开在 LLM 之前——先写一遍再失败是最贵的失败方式。
        _plat_open, _plat_text = SocialEngine._platform_circuit(self, now)
        if _plat_open:
            return _gate_blocked(self, "platform_circuit", _plat_text)

        # 累到没力气说话：这里才是**唯一**收口。
        # 原来把这条闸加在 `gate_reason` 里，只挡住了有由头的那一路（实测 61 条里
        # 过了 57 条）——问候/追问/回访/收场各自走自己的检查，根本不经过它。
        # 判据得落在所有开口都要经过的地方。
        # P2-12：on 模式改由门面 brief 提供自身状态；auto/off 仍读状态文件。
        body = SocialEngine._body_state(self, bid, uid=uid)
        # 读不出来时按 100.0（满精力）而不是 0：Core 没接上、或契约里没这个字段是
        # 常态，把它当「累到不能说话」会让整个插件在没接 Core 的机器上永久静默。
        # nan/inf 也走这条：一个坏字段不该让她一整天不开口。
        energy = _num((body or {}).get("energy"), 100.0)
        # 特别关心（v1.28.17）：名单/自动认定的人不吃「太累就不开口」这道闸。
        # 用户的原话是「就算凌晨给我发也不会有事」——她困不困是她的状态，但
        # 不能拿它当「不许找这个人」的理由；内容层仍由生成器按身体状态收着写。
        _sc = SocialEngine._special_care_now(self, uid, u, bid=bid)
        # P2-01：`special_care_ignore_quiet=False` 时，特别关心也不再豁免「她太累」
        # 这道硬闸（能量与睡眠/安静同属「她现在不适合开口」）。
        _sc_waive_energy = _sc and SocialEngine._special_care_ignore_quiet_on(self)
        if energy < self.cfg.gate_energy_floor and not _sc_waive_energy:
            logger.debug(f"[autonomous_social] 没发（{uid}）：她太累了（精力 {energy:.0f}）")
            return _gate_blocked(self, 
                "too_tired",
                f"她太累了（精力 {energy:.0f}，坐不住也不想说话）",
                energy=round(energy, 1),
            )

        # v2.0.6（issue #3）：安静时段在「唯一收口」上必须是硬闸。
        #
        # 文档一直把这里写成所有主动发送的唯一收口，v2.0.5 里它却压根没查安静时段：
        # 全部依赖压在各通道 pick 上，而 pick 到真正发信之间还隔着两次 LLM（几十秒
        # 到几分钟）。与能量那道闸并列放在最前面：被拦下时一个 token 都不花。
        if not _sc_waive_energy:
            _q_here, _q_why = SocialEngine._quiet_state(self, bid, now)
            if _q_here:
                logger.debug(f"[autonomous_social] 没发（{uid}）：{_q_why}")
                return _gate_blocked(self, 
                    "quiet_hours",
                    f"现在是安静时段（{_q_why}），不打扰",
                    why=str(_q_why or ""),
                )

        # v3.0.8：私聊面的主动间隔，按「目标 + 角色 + 会话面」拆开（和安静时段
        # 一样挡在 LLM 之前，零 token）。顺序上先看权限矩阵：blocked/quiet 的
        # 角色连间隔都不用比；冲突也不静默，直接把冲突原文报出来。
        #
        # 群聊面不走这里（群侧本来就按同一个群记账）。
        _private_gap_code, _private_gap_text = SocialEngine._private_proactive_gate(
            self, now, bid=bid, uid=uid, u=u
        )
        if _private_gap_text:
            # v3.1.0：把目标 uid 一并记进闸门 trace，状态页才能显示「同目标撞车」
            # 撞的是谁。只多加记账字段，判定与返回值不变。
            return _gate_blocked(
                self, _private_gap_code, _private_gap_text, uid=uid, bid=bid
            )

        # **兄弟 bot 的第二道闸**（v1.28.16）。
        #
        # 私聊观察不再把同进程的兄弟 bot 整个挡在门外（见 `observe`），它们现在也
        # 可能成为候选；但主动找它们必须极克制：从没聊过不开口、6 小时内不重复、
        # 一天最多一条（`bot_peer_block_reason`）。放在电闸/能量之后、LLM 之前：
        # 被拦下一次 token 都不花，而且真人用户在这里恒为 ""，行为与旧版逐字一致。
        # Core 侧还有「同机 bot 互聊最多连续 3 轮」，那是另一道闸，两边不互相依赖。
        is_bot_peer = SocialEngine._is_known_bot_peer(self, uid)
        if is_bot_peer:
            _peer_block = SocialEngine._bot_peer_gate_reason(self, bid, uid, u, now)
            if _peer_block:
                return _gate_blocked(self, "bot_peer_blocked", _peer_block, uid=uid)

        # 特别关心也**不打断正在进行的对话**（v1.28.17）：放宽的是「对方没动静 /
        # 她在睡 / 安静时段」，不是「人还在聊她插一句」。线上反馈的「接不上话、
        # 纯瞎发」有一半是这条——对方刚回完，新话题就顶上来了。
        if _sc:
            _cat = ""
            try:
                _cat = str((preset[1] or {}).get("category") or "") if preset else ""
            except Exception:
                _cat = ""
            if _cat not in ("greet", "closer", "cue"):
                try:
                    _seen = _num(u.get("last_seen", 0) or 0)
                    _recent = max(
                        HOT_CHAT_THRESHOLD,
                        float(self.cfg.recent_talk_minutes) * 60.0,
                    )
                    if _seen > 0 and now - _seen < _recent:
                        return _gate_blocked(self, 
                            "just_talked",
                            "刚聊上，这会儿不插话",
                            seen_ago=round(now - _seen, 1),
                        )
                except (TypeError, ValueError):
                    pass

        # 最小间隔：不管哪一种主动开口（问候/追问/回访/另起话题/收场），两条之间至少
        # 隔这么久。以前只有「另起话题」查 30 分钟护栏，其余四条全都绕过了它，
        # 早安 08:00、追问 08:12 这种扎堆从来没被挡过。
        #
        # 两条豁免：到点的由头（她想起一件具体的事，不该被间隔压住），以及「很想说」
        # （念头远超门槛——真人急着说某件事时不会先看上次几点发的）。
        # 关系档位决定这次离上一条得多近才合适。
        #
        # 以前是所有人一个 min_gap_minutes（默认 2 小时）一刀切，而她常聊的那个人本来
        # 就该被多找一点——结果是他一周只收到 2 条。现在按档位：高档 30 分钟，低档
        # 隔一两天试试就好。**没有日上限**——一天能发几次，取决于她当天有几件事发生。
        # P2-12：on 模式只走门面，这里不再读 state.json（`_read_core_root` 统一收口）。
        core_root = SocialEngine._read_core_root(self)
        _tier, _aff, _warmth = self._tier_of(bid, uid, u, core_root, self._time())
        if self._quiesced(u):
            return _gate_blocked(self, "given_up", "已经决定不再主动找 TA 了（等 TA 先开口）")

        # 真回避：对方连着几天没开口、她这期间还在主动发 → **全面**停发，等对方先开口。
        #
        # 为什么必须放在这个唯一收口上：问候走 `expect_reply=False`，不进 pending /
        # `no_reply_streak`，而 `COLD_SILENCE_SENT` 只挡非 greet 类——于是「一句不回的人
        # 每天照样收早安」（线上真实记录：某人 10-18 后没再开口，10-19/21/22/23/25 各收到
        # 一条问候）。每一条主动消息都要经过这里，所以闸落在这儿，对所有 category 生效，
        # 包括 greet / cue / closer。
        _avoid = SocialEngine._avoidance_note(self, u, now)
        if _avoid and not _sc:
            return _gate_blocked(self, "peer_silent_avoid", _avoid)

        # 上一条主动消息还悬着（发出去了、还没回）：别追着说。
        #
        # 这道闸以前只在 `gate_reason`（另起话题）与 `loop_gate`（回访）里查，
        # **问候、念想、分享全绕过了它**——用户完全不回时，她会每 30 分钟换一种
        # 由头接着发（实测 2 天 7 条，其中 2 条「想你」）。判据得落在所有开口的
        # 唯一收口上。
        #
        # 两类豁免：问候（早/晚安本来不指望回）、到点的由头（她想起一件具体的事）。
        # 「很想说」不豁免——连着两三次都没回应时，再“想说”也该等对方先开口。
        requested_meta = (preset[1] or {}) if preset else {}
        category = str(requested_meta.get("category") or "")
        is_greet = category == "greet"
        # v2.2.50：到点由头只给「真的去说那件事」的候选放行，不再整体绕过等待闸。
        # 否则挂着一个无关 cue 时，问候/念想/分享都跟着免疫，用户看到的就是没话找话。
        has_cue = ""
        if self.cfg.cue_followup:
            has_cue = (private_turn.selected_due_cue(u, requested_meta, now) if preset
                       else (live_cue(u, now) or ""))
        waiting_for_peer = private_turn.unanswered(u)
        # 接续类消息必须有新的对方来话；拿旧话题当「刚才那句」接着说就是答非所问。
        # 到点 cue 不算接续（它有明确的新事件由头），不受这道限制。
        if (waiting_for_peer and category in private_turn.THREADS
                and not has_cue):
            return _gate_blocked(self, "awaiting_user", "对方没有新来话，不接上一段对话")
        if not (is_greet or has_cue):
            # TA 的话还没说完（「我今天去面试，那个…」）：这时候开口就是抢话。
            _wait = str(u.get("await_unfinished", "") or "")
            _wait_at = _num(u.get("await_unfinished_at", 0) or 0)
            if (
                _wait
                and _wait_at > 0
                and self._time() - _wait_at <= UNFINISHED_WAIT_SECONDS
                and not _sc
            ):
                return _gate_blocked(
                    self,
                    "await_unfinished",
                    "TA 上一句还没说完，这会儿先不插话，等 TA 把话讲完",
                    wait=_wait,
                    age_seconds=round(self._time() - _wait_at, 1),
                )
            try:
                silent_sent = int(_num(u.get("silent_sent", 0) or 0))
            except (TypeError, ValueError):
                silent_sent = 0
            # 特别关心可以放宽间隔，但不能把「一直不回」变成「可以继续自说自话」。
            if silent_sent >= COLD_SILENCE_SENT:
                return _gate_blocked(self, 
                    "pending_unanswered",
                    f"TA 一直没回、她已经主动发了 {silent_sent} 条，先等 TA 开口",
                    silent_sent=silent_sent,
                )
            if str(u.get("pending_result", "") or "") == "waiting" and (
                waiting_for_peer or not private_turn.last_proactive(u)
            ):
                return _gate_blocked(self, 
                    "awaiting_user", "上一条主动发的还没回，现在再发就是追着说"
                )

        # 轻量测试桩只挂了 `_gap_left` 的旧签名（没有 special_care 关键字），
        # 这里退回旧调用——桩里本来就没有特别关心，行为与旧版一致。
        try:
            gap_left = self._gap_left(u, _tier, self._time(), special_care=_sc)
        except TypeError:
            gap_left = self._gap_left(u, _tier, self._time())
        if gap_left > 0 and not (self._urge_is_eager(u) or has_cue):
            return _gate_blocked(self, 
                "cooldown",
                f"离上一条才过 {int(gap_left / 60)} 分钟，这次先不开口",
                gap_seconds=round(gap_left, 1),
            )
        # v2.2.6：上面那条冷却会被「到点由头 / 很想说」整条豁免，实测同一人
        # 7 秒内收到两条。这里补一道**不豁免**的硬下限：刚发过就得等，不管什么由头。
        _hard_left = SocialEngine._hard_gap_left(self, u, self._time())
        if _hard_left > 0:
            return _gate_blocked(self, 
                "proactive_min_gap",
                f"离上一条才过 {int(_hard_left / 60)} 分钟（最短间隔），这次先不开口",
                gap_seconds=round(_hard_left, 1),
            )

        # 特别关心的日上限（v1.28.17）：放宽不等于无限发。默认 8 条/天/人，
        # 计数落在用户状态里，重启不丢。
        if _sc:
            try:
                _cap = int(getattr(self.cfg, "special_care_daily_cap", 8))
            except (TypeError, ValueError):
                _cap = 8
            _today = self._moment_of(bid, now).strftime("%Y-%m-%d")
            if str(u.get("special_care_sent_day", "") or "") == _today:
                try:
                    _sent_today = int(_num(u.get("special_care_sent_count", 0) or 0))
                except (TypeError, ValueError):
                    _sent_today = 0
            else:
                _sent_today = 0
            if _cap > 0 and _sent_today >= _cap:
                return _gate_blocked(self, 
                    "special_care_cap",
                    f"特别关心今天已经找过 TA {_sent_today} 次，剩下的明天再说",
                    sent_today=_sent_today,
                    cap=_cap,
                )

        # 每小时总预算（安全闸）。**念头不清零**——挡住这一轮，下一轮它还在，
        # 所以这只是「别一次涌出」，不是「今天到此为止」。
        #
        # v2.1.2：特别关心有自己的一份小时额度（`special_care_hourly_cap`）。
        # 但那一版是**把角色总闸直接换成这个小额度**（`_hour_cap = _sc_hour_cap`），
        # 于是名单用户和整个角色共用同一个 6 条窗口：角色这一小时已经给别人发了
        # 7 条，TA 就再也发不出去——这不是「最多找 TA 6 次」，是「全角色只许 6 次」。
        # v2.1.7 拆成两层：角色窗口照旧由 hourly_sends_cap 管（防封号总闸），
        # 名单用户再加一层按 (角色, 人) 的窗口，只由 special_care_hourly_cap 约束，
        # 两层都过才允许发（见 `_hourly_left` / `_hourly_reserve`）。
        try:
            _hour_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
        except (TypeError, ValueError):
            _hour_cap = 0
        _sc_hour_cap = 0
        if _sc:
            try:
                _sc_hour_cap = int(getattr(self.cfg, "special_care_hourly_cap", 0) or 0)
            except (TypeError, ValueError):
                _sc_hour_cap = 0
        if _hour_cap > 0 or _sc_hour_cap > 0:
            if _sc_hour_cap > 0:
                _hour_left = self._hourly_left(
                    bid, self._time(), uid=uid, special_care=True
                )
            else:
                _hour_left = self._hourly_left(bid, self._time())
            if _hour_left <= 0:
                return _gate_blocked(self, 
                    "hourly_cap",
                    f"这一小时已经发够了（角色 {_hour_cap} 条、"
                    f"特别关心 {_sc_hour_cap} 条），先歇着（念头保留，下一轮继续）",
                    cap=_hour_cap,
                    special_care_cap=_sc_hour_cap,
                )

        # 这个人的上一次发送失败过：这会儿写好了也送不到。
        # 以前只有 cue/loop 两条路有重试节奏，收场/问候/追问发不出去时下一轮心跳
        # 照旧各写一遍完整 LLM——收场那条能空烧 8 小时。
        # P2-03：统一走 `_send_fail_left`，所有发送入口（含连发补发）读同一笔账。
        fail_left = SocialEngine._send_fail_left(self, u)
        if fail_left > 0:
            return _gate_blocked(self, 
                "send_failed_recently",
                f"上次发给 TA 没发出去，{int(fail_left / 60)} 分钟内不再试",
                left_seconds=round(fail_left, 1),
            )

        # 私聊主动内容（可能很亲密，如「我好想你」）绝不能发进群：群会话只走群聊心
        # 流，那边用群感知的口吻生成。一个群 umo 出现在 1:1 用户池里必是幽灵（观察
        # 链路从不给群建 per-user 记录，只有旧版导入/群判定失误才会混进来），顺手清
        # 掉，别每个心跳都撞。
        if history_ingest.umo_kind(umo) == "group":
            self.state.bot(bid).get("users", {}).pop(uid, None)
            self.state.mark_dirty()
            return _gate_blocked(self, 
                "group_target",
                f"目标 {umo} 是群会话，不在这里发 1:1 主动消息（已清掉这条群幽灵）",
                umo=umo,
            )
        user_core = None
        core_context = ""
        try:
            if core_root:
                user_core = SocialEngine._core_snapshot(self, bid, uid, root=core_root)
        except Exception as e:
            logger.debug(f"[autonomous_social] 加载用户 {uid} Core 快照失败: {e}")

        u_copy = dict(u)
        affection = user_core.get("affection") if user_core else None
        if affection is None:
            # 没接 Core 时好感度是空的，关系档位会永远停在「未知」；用在意程度估一个，
            # 它本来就由熟悉度与回复情况合成，比一律按陌生人写要准。
            #
            # 再加一道熟络度地板：在意程度里「TA 回不回我」占了一半，而回不回是**近期**
            # 状态。所以连着几次没回，一个认识两年的人会被整段拉回「刚认识不久」——
            # 落差大到不像人。这里保证相处时长不会被近期热度抹掉：聊得越多，
            # 地板越高。接了 Core 时好感度由 Core 自己管，这里不插手。
            #
            # 但在意程度本身还带着刻度错位：它实际落在 0.05~0.8 之间，硬乘 100 之后
            # 一个挺熟的人永远到不了「朋友」档（60），而连着几次没回又会被整段拉回
            # 「刚认识不久」（<20）——那种落差大到不像人。所以按熟络度加权混合成
            # 连续的滑动，而不是加一道会把它钉死的地板。
            try:
                msgs = int(_num(u.get("message_count", 0) or 0))
            except (TypeError, ValueError):
                msgs = 0
            blended = (
                AFFECTION_INTEREST_WEIGHT * _num(u.get("interest", 0.35) or 0.35)
                + AFFECTION_FAMILIAR_WEIGHT * desire.familiarity(msgs)
            )
            affection = round(blended * 100, 1)
        u_copy["_affection"] = affection
        # 关系档位（高/中/低）：模型得知道现在这个人跟她什么关系，否则它没法判断
        # 该不该开口。给的是一句人话，不是一堆数字。
        u_copy["_tier"] = _tier
        u_copy["_tier_note"] = anchors.tier_note(_tier, _aff, _warmth)
        u_copy["_proactive_growth_context"] = True
        u_copy["_last_interaction"] = user_core.get("last_interaction") if user_core else None
        # Core 替她记着的对方信息：称呼、对方说过什么、对方此刻的状态。
        # 以前这些只躺在 Core 的状态文件里，主动消息一条也用不上。
        if user_core:
            u_copy["_nickname"] = str(user_core.get("nickname") or "")
            u_copy["_said"] = list(user_core.get("said") or [])
            u_copy["_mood_tag"] = str(user_core.get("mood_tag") or "")
            u_copy["_attention"] = user_core.get("attention")
        # 门面 brief（v1.28.9 起真正接上）：主动消息的上下文不再只有落盘的 state.json。
        # 没门面 / 门面报错 / 老 Core 时 `brief` 为 None，下面只做 state.json 兜底，
        # 行为与 v1.28.8 一致；拿到时门面值优先（现算的），文件值兜底。
        #
        # 显式写成 `SocialEngine._core_brief(self, ...)`：本方法会被只挂了少数依赖的
        # 轻量引擎桩直接调用（测试里的 SimpleNamespace），桩上没有这个新方法；
        # `_core_brief` 自己会把「没有 `_core_facade`」当失败吞掉并返回 None。
        brief = SocialEngine._core_brief(
            self, bid, uid, user_name=_brief_text(u.get("name"))
        )
        SocialEngine._apply_core_brief(
            u_copy, brief, user_core, u, cfg=getattr(self, "cfg", None), uid=uid
        )
        # 关系字段仍作为独立元信息。
        #
        # v4.3.0：门面 brief 里「她是谁 / 今天穿什么 / 节日 / 作息 / 人格框架」一直是
        # 死数据——`_brief_context_lines` 早在 P2-13 就写好了，却从来没有人调用它，
        # 于是主动消息只知道称呼、好感与关系档位：普通聊天里那个有身体、有日程的她，
        # 在主动消息里根本不存在，两条链路读起来像两个人。
        # 这里只补身份/穿着/作息/框架；日程、身体感觉、自我认知与目标由生成侧的
        # `_day_line` / `_body_line_from_brief` / `_self_line` 各给一行，不重复列。
        try:
            _brief_lines = SocialEngine._brief_context_lines(brief)
        except Exception as e:
            logger.debug(f"[autonomous_social] 组装 brief 背景行失败: {e}")
            _brief_lines = ""
        if _brief_lines:
            core_context = _brief_lines


        # 会话库只提供用户与正常聊天历史；主动消息留在插件账本里，合并后
        # 一起作为本次主动消息生成的上下文，避免 bot 自己的话被覆盖掉。
        session_history = await self._load_session_history(umo)
        u_copy["conversation"] = self._generation_conversation(u, session_history)

        # 7 天主动消息日志（按 bid,uid 隔离）喂给生成侧防重复：比从会话史里扫 out 更准，
        # 不会把对方的话或别人的话混进来
        recent_pro = self.state.recent_proactive(bid, uid, now)
        u_copy["_recent_proactive"] = [
            str(e.get("text", "") or "").strip()
            for e in recent_pro
            if str(e.get("text", "") or "").strip()
        ]
        # v2.1.8：把「她平时怎么说话」也带上。人格设定是「她是谁」，真正决定像不像
        # 她的是最近几条真实回复的句长、语气词、标点。主动消息与正常聊天常串味，
        # 这里给她 4 条最近的出站原话当锚（见 _own_style_texts 的排除规则）。
        u_copy["_own_style"] = SocialEngine._own_style_texts(self, bid, uid, now)

        # **上一条主动消息有没有被接住**（v1.28.1）。
        #
        # 用户原话：「模型在下一次主动消息会把上一次的主动消息参考用户最晚的消息
        # 直接跨天问 结果就是没有上下文回复的很假！不知道说过啥就只会一个劲的问」。
        #
        # 根因有两半，这一半是「没有告诉模型对方压根没回」：
        # `last_spoken_text` 一直是她自己那句主动消息，而 `last_message` 是空的
        # （对方从那天起就没再开口）。生成侧只看到「你上一句说的是 X」，看不到
        # 「这句话没人接」，于是它照常写下一句——用户看到的就是「她明明问过了，
        # 又当没问过一样再问一遍」。
        #
        # `last_proactive_replied` 是 state 里早有的字段（回复窗口内对方开口就置 True），
        # 只是从来没有任何一处把它读进 prompt。这里补上，并同时给出「悬了多久」，
        # 因为「昨晚问的没人回」和「三分钟前问的还没回」是两件事。
        u_copy["_proactive_unanswered"] = bool(
            _num(u.get("last_proactive_sent", 0) or 0) > 0
            and not u.get("last_proactive_replied", True)
        )
        u_copy["_proactive_unanswered_hours"] = (
            round(max(0.0, now - _num(u.get("last_proactive_sent", 0) or 0)) / 3600.0, 1)
            if u_copy["_proactive_unanswered"]
            else 0.0
        )

        if preset is not None:
            reason, reason_meta = preset
        else:
            reason, reason_meta = generate_reason(
                u_copy,
                now,
                self._moment_of(bid, now).hour,
                intent_layer=self.cfg.intent_layer,
            )
        # v4.1.0：由头一定就先记「她打算说什么」。之后不管被哪道闸拦下，
        # 记录里都能把「拦的理由」和「本来要说的事」对上号——用户要的就是这个。
        try:
            _meta_now = reason_meta if isinstance(reason_meta, dict) else {}
            _about_now = str(_meta_now.get("about") or "").strip()
            _ctx_now = getattr(self, "_intent_ctx", None)
            if isinstance(_ctx_now, dict):
                _ctx_now["intent"] = _about_now or str(reason or "").strip()
                _ctx_now["category"] = str(_meta_now.get("category") or "")
                SocialEngine._intent_trace(
                    self, "considered",
                    intent=_ctx_now["intent"], category=_ctx_now["category"],
                )
        except Exception:
            pass

        # v2.2.50：把「这轮真正能当当前对话看的素材」收口到一处。旧的 last_message /
        # last_spoken_text / topics / 长期记忆引文不带时间戳，会被模型当成刚发生的事来接，
        # 这是「隔几小时还在答『不冷呀』」的根因。没有真实来话的续话类在这里直接拦掉。
        recent_pro = self.state.recent_proactive(bid, uid, now)
        reason_meta, peer_line = SocialEngine._prepare_private_context(
            self, u_copy, u, reason_meta, now, recent_pro,
        )
        if reason_meta.get("category") in private_turn.THREADS and not peer_line:
            return _gate_blocked(self, "no_live_dialogue", "没有可核实的对方来话，不延续旧对话")
        if has_cue:
            reason_meta["_selected_due_cue"] = has_cue

        # 人格按该用户的会话来源解析，不同角色/会话各用各自的人设
        try:
            _persona_name, persona_prompt = await self._persona(umo, bid)
        except Exception as e:
            self.log(f"解析人格失败: {e}")
            persona_prompt = ""

        mind = self._mind(bid, u, now, urge)


        def defer_cue() -> None:
            """这次因由头或挂着的事开口但没说成：往后推重试，别每个心跳都试同一件事。

            推的是 retry_at 而不是 due：due 是锚点、expire_at 是寿命，推它们等于
            每次都把「这件事已经凉了多久」清零，于是同一个由头可以每 6 小时重试一次、
            永不作废，而且每次重试都要跑一遍完整 LLM。
            """
            self._defer_cue_only(u, reason_meta)

        def fail_anchor() -> None:
            """这条由头这次没能说成（后续段验收不过 / 后续段撞车）：记一次失败。

            `defer_cue()` 只推 cue/loop 的重试节奏，对普通由头
            （`category=="anchor"` 且 `kind != KIND_CUE`）是**空操作**：少了这一步，
            同一条由头下一轮心跳会被重新挑中、再跑一遍完整 LLM，模型持续产出坏尾段
            时每轮复发，直到 14 天 TTL —— 一条都发不出去却持续烧 token。
            """
            _ra = (reason_meta or {}).get("anchor")
            if isinstance(_ra, dict) and _ra.get("about"):
                anchor_mod.mark_failed(u, str(_ra.get("about")), self._time())

        thread_anchor = self._last_said(u)
        # 从现在起她开始写话了：报「正在输入」。放到这一行而不是函数开头——前面
        # 全是本地的闸门与准备，没过闸门就返回的话不该点灯。
        try:
            await self.input_state.start(umo, uid)
        except Exception as exc:  # pragma: no cover - 纯装饰
            logger.debug(f"[autonomous_social] 启动输入状态失败: {exc}")
        parts: Optional[List[str]] = None
        veto_note = ""
        # 承诺只从 decide 的结构化输出里取（generate 路径没有那行 >），所以两条分支
        # 都得有这个变量——原来只在 llm_gate 分支里定义，关掉闸门时下面读它会 NameError。
        decision = None
        # 清洗前的原始模型输出。**必须是局部变量**：原来存在 `self._raw_generated`
        # 这个实例级单字段上，`batch_send_concurrency=3` 时 A 的验收失败日志与
        # `last_rejected` 可能是 B 的原文，跨用户内容串台、还会经状态页显示给主人。
        raw_generated = ""
        # ── 收尾沉默守卫（social/closing.py）──
        # 判定只算一次：提示词（closing_instruction）与「这条不发」的闸门必须同源，
        # 否则会出现「提示模型别再道别、转头又把这条静默掉」这种自相矛盾。
        # 放在生成之前算，是因为提示词生成时就要用；真正的拦截在生成之后。
        _closing: Dict[str, Any] = {}
        # 这一轮用过的证据卡。规划路径填、generate 路径留空；证据闸两种路径都读。
        _cards: List[Dict[str, Any]] = []
        # 用 getattr 兜底：老测试/第三方构造的 cfg 可能根本没有这几个字段，
        # 缺字段就当「没开这个守卫」——少回一句是优化，不能因为它把正常回话打断。
        if getattr(self.cfg, "closing_guard_enabled", False):
            try:
                _dialogue, _current_text = _closing_dialogue(u.get("conversation"))
                _closing = closing_decision(
                    current_text=_current_text,
                    dialogue=_dialogue,
                    at=now,
                    has_media=bool(u.get("last_in_media")),
                    window_seconds=getattr(
                        self.cfg, "closing_guard_window_seconds", DEFAULT_CLOSING_WINDOW
                    ),
                    enabled=True,
                )
            except Exception as exc:
                # 守卫的价值是「少回一句」，不是「保证回话」：任何意外都照常发。
                self.log(f"收尾守卫判定失败（照常回）: {exc}")
                _closing = {}
        # 记忆联动：装了记忆插件就先把这个人的长期记忆拉出来，揉进这次生成。
        # 检索跟着**这次的由头**走，不是空串。
        memory_note = await SocialEngine._fetch_memory_note(self, bid, umo, uid, query=reason)
        # 工具循环拿的是「检索原始结果」：下面可能把收尾提示追加进 memory_note，
        # 那条提示是给写作层看的临时指令，不是长期记忆。回灌给工具会让模型以为
        # 记忆里真有这么一条，所以先留一份追加前的原始值给工具快照。
        _memory_raw = memory_note
        if (
            _closing
            and getattr(self.cfg, "closing_guard_prompt_enabled", False)
            and not _closing.get("suppress_reply")
        ):
            try:
                _closing_note = closing_instruction(_closing)
            except Exception:
                _closing_note = ""
            if _closing_note:
                # 只追加一次；memory_note 可能是空串，别留个开头的空行。
                memory_note = f"{memory_note}\n{_closing_note}" if memory_note else _closing_note
        # ── 沉默回访（v4.0.0）──────────────────────────────────────
        # 对方连着 SILENT_CHECKIN_DAYS 天没开口，她发一句「我在，你忙你的」。
        # 这句话走预置文本、不经过模型：模型在这种局面下最爱写「你是不是不想理我」，
        # 或者干脆答 NO——用户要的只是「她还在，没走」，不是一句讨要回应的质问。
        # 预置在 llm_gate 之前落地，所以下面两个生成分支都要让路（parts is None 守卫）。
        if allow_veto:
            try:
                _checkin = SocialEngine._silence_checkin_text(self, u, now)
            except Exception as exc:
                _checkin = ""
                logger.debug(f"[autonomous_social] 沉默回访判定失败: {exc}")
            if _checkin:
                parts = [_checkin]
                try:
                    _u_live = self.state.user(bid, uid)
                    if isinstance(_u_live, dict):
                        _u_live["silence_checkin_at"] = now
                    u["silence_checkin_at"] = now
                    self.state.mark_dirty()
                except Exception as exc:
                    logger.debug(f"[autonomous_social] 沉默回访落盘失败: {exc}")
                self._m["silence_checkin"] = int(self._m.get("silence_checkin", 0)) + 1
                # v4.3.7：全局节流记账（下一次固定句要等 GLOBAL_GAP_DAYS 天）
                self._m["silence_checkin_global_at"] = now
                self.log("对方沉默已满阈值，发一句「我在，你忙你的」")
        # v4.0.0：规划层（Plan→Draft）与「一票否决」解耦。
        #
        # 旧写法把这整段（_decide_proactive：先规划、带卡片、判收尾）关在
        # self.cfg.llm_gate 里面。llm_gate 的默认值一改成 False，整条表达层就
        # 跟着被跳过，只剩下面那条老 prompt 直写——这不是「降权」，是把
        # 「先想再说」这一层砍了。开关该管的是「模型说 NO 时要不要真丢」，
        # 不该管「要不要先规划」。
        if parts is None and allow_veto:
            # v2.1.4：先规划后写作。规划路径不可用（没开、模型退避、输出解析不了、
            # 或者老版本 generator 根本没有 decide_with_plan）时原样退回 decide()，
            # 行为与 2.1.3 一致；退路写在 _decide_proactive 里，只留一处。
            try:
                decision, _cards = await SocialEngine._decide_proactive(
                    self,
                    umo=umo, u_copy=u_copy, core_context=core_context, reason=reason,
                    reason_meta=reason_meta, persona_prompt=persona_prompt, mind=mind,
                    now=now, bid=bid, uid=uid, memory_note=memory_note,
                )
            except Exception as e:
                decision, _cards = None, []
                if throttle.allow(f"speak.decide.{bid}"):
                    logger.warning(
                        f"[autonomous_social] LLM 调用失败（provider 取到了但请求挂了）: {type(e).__name__}: {e}"
                        + throttle.summary(f"speak.decide.{bid}")
                    )
            raw_generated = str(getattr(decision, "raw_text", "") or "")
            if decision is None:
                # LLM 不可用/退避中/超时：这是基础设施故障，不是「模型觉得不该说」。
                # 两者走同一条 defer_cue 会把一个真实的由头（如「明天面试」）静默作废：
                # 一次持续十几小时的 key 失效就够把 3 次重试预算全烧光。
                note = self._llm_unavailable_note(bid)
                self._last_llm_error[bid] = note
                # v3.0.8：这是基础设施故障，不是「这句话驾驭不了」。记一笔保留，
                # 下一轮把这个候选排到前面优先补；由头一点都不动。
                try:
                    self.state.note_infra_hold(
                        u, "llm_unavailable", note, now=self._time()
                    )
                except Exception as exc:
                    logger.debug(f"[autonomous_social] 基础设施保留写入失败: {exc}")
                return _gate_blocked(self, "llm_unavailable", note)
            if not decision.send:
                self._m["last_failure"] = f"[{bid}] 模型说现在不该说：{decision.why_not[:40]}"
                self._m["veto_total"] = int(self._m.get("veto_total", 0)) + 1
                # v4.1.0：模型否决也留一条。用户问「为什么没发」时，
                # 「模型说别说」和「被闸门拦」是两件完全不同的事，不能混成一句
                # 「本轮无人可发」。
                SocialEngine._intent_trace(
                    self, "vetoed", code="model_veto",
                    detail=f"模型说现在不该说：{str(decision.why_not or '')[:80]}",
                )
                # **否决不消耗由头。**
                #
                # 模型说「现在不该说」，说的是**这个人此刻不该被找**，不是「这件由头她
                # 驾驭不了」。所以由头留着，下一次状态变了还可以再说。
                #
                # 但也不能完全当无事发生：念头轻退避（降一点、门槛抬一点）免得每轮都
                # 同一个念头再来一次。真正消耗由头的是下面那道验收——那是「她驾驭不了
                # 这句话」，再给机会也只是浪费。两者必须分开算。
                desire.after_skip(u, now)
                u["last_skip_reason"] = decision.why_not
                # 轻退避：`desire.after_skip` 已经把「多久之后可以再试」落在
                # last_skip_at / last_skip_reason 上（由头不消耗，只是别每轮都问同一句）。
                # 这里不再另写一个没人读的 retry_at——那是 defer_cue 时代的残留。
                self.state.mark_dirty()
                await self._persist_state()
                # 规划说 skip 是规划层的结论，码要与「模型写完觉得不该说」分开：
                # 前者是「这件事现在不值得开口」，后者是「这句话不合适」；排障时
                # 一个该去看证据卡/时间，一个该去看措辞。
                # ── 否决不再等于「这条没了」（v4.0.0）────────────────
                # llm_gate 默认已经关掉，但用户打开它时，原来的行为是「模型说 NO
                # 就整条丢」——而模型最容易对「早安 / 约定 / 续聊 / 回访」答 NO：
                # 它看到的是「对方没回你」，看不到「今天早上她说过要打招呼」。
                # 这几类恰恰是用户点名「条件满足就必然要有候选」的。
                # 所以这里带着否决理由**再写一次**：改判成「说」，只换措辞。
                # 其余由头保持原样——模型觉得不合适就不发，这是它的裁量权。
                if not self.cfg.llm_gate:
                    # llm_gate 关着（v4.0.0 的默认）：模型说 NO 只降权，不否决。
                    # 不丢这条，也不按类别区别对待——它只是「不太想说」，
                    # 把这句话原样交给写作侧，由她在措辞上决定说得轻一点还是绕开。
                    _soft = (
                        "【降权】上一步判定「现在不太该说」，理由："
                        f"{str(decision.why_not or '')[:60]}。"
                        "这一条不因此作废：请照上面的由头写，语气比平时轻一点就好，"
                        "不要解释这个判定、不要道歉、不要提问式试探。"
                    )
                    memory_note = f"{memory_note}\n{_soft}" if memory_note else _soft
                    _cat = ""
                else:
                    _cat = str((reason_meta or {}).get("category") or "")
                if _cat and _cat in _VETO_OVERRIDE_CATEGORIES:
                    _veto_note = (
                        "【改判】上一步判定「现在不该说」，理由："
                        f"{str(decision.why_not or '')[:60]}。"
                        f"但这条属于「她自己想开口」的一类（{_cat}：早安/约定/续聊/回访），"
                        "请直接按上面的由头写一句话发出去。只改措辞，不要解释这个判定、"
                        "不要道歉、不要提问式试探。"
                    )
                    try:
                        _ov_parts = await SocialEngine._generate_parts(
                            self,
                            umo=umo,
                            target=u_copy,
                            core_context=core_context,
                            reason=reason,
                            reason_meta=reason_meta,
                            persona_prompt=persona_prompt,
                            mind=mind,
                            at=now,
                            clock_offset=self._clock_offset_for(bid),
                            memory_note=(
                                f"{memory_note}\n{_veto_note}" if memory_note else _veto_note
                            ),
                            memory_raw=_memory_raw,
                            bid=bid,
                        )
                    except Exception as exc:
                        _ov_parts = None
                        logger.warning(f"[autonomous_social] 否决后重写失败: {exc}")
                    if _ov_parts:
                        parts = list(_ov_parts)
                        self._m["veto_overridden"] = int(self._m.get("veto_overridden", 0)) + 1
                        self.log(f"模型否决但属于 {_cat} 类由头，带理由重写后发出")
                if parts is None and self.cfg.llm_gate:
                    # 只有显式打开 llm_gate（一票否决）时才在这里收口。
                    # 默认关闭时上面已经写了「降权」提示，往下走去写这句话。
                    _plan_obj = getattr(decision, "plan", None)
                    if _plan_obj is not None and str(getattr(_plan_obj, "decision", "") or "") == "skip":
                        return _gate_blocked(self, 
                            "plan_skipped",
                            f"想过，但觉得现在不该说：{decision.why_not}",
                            skip_reason=str(
                                getattr(_plan_obj, "skip_reason", "") or decision.why_not or "other"
                            )[:40],
                        )
                    return _gate_blocked(self, 
                        "model_declined",
                        f"想过，但觉得现在不该说：{decision.why_not}",
                        why=str(decision.why_not or "")[:80],
                    )
            if parts is None:
                # 用 getattr 兜底：规划对象是外部实现（generator 侧）给的，
                # 老实现可能只有 send/why_not 而没有 parts。
                parts = list(getattr(decision, "parts", None) or [])
        if not parts:
            # 走到这里只有两种来源：一是 allow_veto 为假的兜底调用方，
            # 二是规划层判了 skip 而 llm_gate 关着（v4.0.0 默认）——后者
            # 只降权不否决，所以照旧写一句话发出去，仍然要过下面全部验收。
            try:
                # 生成前先确认生成器还在：开关关时 _generate_parts 内部仍走
                # self.generator.generate(...) 这条老路；连 generate 都没有的生成器，
                # 在这里失败比在内部再抛一次更好定位（下面 except 记 warning 并 defer）。
                if not callable(getattr(self.generator, "generate", None)):
                    raise RuntimeError("生成器缺少 generate 方法")
                parts = await SocialEngine._generate_parts(
                    self,
                    umo=umo,
                    target=u_copy,
                    core_context=core_context,
                    reason=reason,
                    reason_meta=reason_meta,
                    persona_prompt=persona_prompt,
                    mind=mind,
                    at=now,
                    clock_offset=self._clock_offset_for(bid),
                    memory_note=memory_note,
                    memory_raw=_memory_raw,
                    bid=bid,
                )
            except Exception as e:
                if throttle.allow(f"speak.generate.{bid}"):
                    logger.warning(
                        f"[autonomous_social] 生成消息失败: {e}"
                        + throttle.summary(f"speak.generate.{bid}")
                    )
            if not parts:
                note = "LLM 生成为空（provider 不可用或调用失败）"
                self._last_llm_error[bid] = note
                return _gate_blocked(self, "generation_empty", note)

        # 收尾守卫：她上一轮已经收过尾、对方这一轮也只是道别 → 这条不发。
        # 放在生成之后：模型已经想过一遍，这里只做「要不要发」的最后裁量，
        # 不改变生成侧任何东西（提示词那一半在上面已经用同一个 decision 加过了）。
        if _closing.get("suppress_reply"):
            self.log(f"收尾守卫：这一轮只是道别，静默（{_closing.get('reason')}）")
            defer_cue()
            return _gate_blocked(
                self,
                "closing_guard",
                "这一轮只是收尾/道别，她上一条已经收过尾了，不必再补一句",
                action=str(_closing.get("action") or "silent"),
                reason=str(_closing.get("reason") or ""),
            )



        # 生成期间对方可能发了新消息：对方刚开口就别插话（保持原有 2 分钟窗口语义）。
        latest = self.state.user(bid, uid)
        if self._time() - _num(latest.get("last_seen", 0)) < FINAL_CHECK_GAP_SECONDS:
            defer_cue()
            return _gate_blocked(self, "peer_just_replied", "对方刚发了新消息，不插话")

        # ── 验收层 ──────────────────────────────────────────────
        # SEND/NO 协议只保证**格式**（首行是不是 SEND、有没有正文），完全不保证内容。
        # 真实记录里这些直接进了用户手机：约 40 条整条是「想表达…」这种描述说话的话、
        # 约 10 条括号不配平、9 条只剩括号动作没有正文、某一晚 23 条同一件事复读。
        # 判不过就**不发**（不重生成、不退回）——宁可少发一条，不可发一条废话。
        # ── 被拦后带原因重写（v3.0.8）────────────────────────────
        # 用户的真问题不是「没显示原因」，是「拦了以后永远补不上」：软内容闸一拦
        # 就把由头记一次失败（三次就作废），下一轮再挑这个由头还是同一句话。
        # 这里给软拦截一次有限的补救：带着拦截原因让模型重写 1-2 次（默认 2 次，
        # 上限 2 次，可在面板关掉）。硬安全拒绝（refusal/编造/隔离）不重写。
        def _too_long_text(why: str) -> bool:
            _w = str(why or "")
            return any(_k in _w for _k in ("字数", "太长", "超过上限", "字数上限"))

        _remedy_max = 0
        if getattr(self.cfg, "remedy_retry_enabled", False):
            try:
                _remedy_max = max(
                    0, min(2, int(getattr(self.cfg, "remedy_retry_attempts", 0) or 0))
                )
            except Exception:
                _remedy_max = 0
        _remedy_used = 0
        _remedy_codes: List[str] = []

        async def _remedy(
            code: str, detail: str = "", *, actual: int = 0, limit: int = 0
        ) -> bool:
            """带着拦截原因重写一版；成功换掉 parts/decision/_cards 并返回 True。

            False 表示「没换成」——要么次数用完了，要么模型这轮不可用，要么模型
            自己决定不发。调用方此时照旧走原来的拦截记账（记失败、defer_cue），
            所以关掉开关或模型抽风时，行为和 3.0.7 逐字一致。
            """
            nonlocal parts, decision, _cards, _remedy_used
            if _remedy_used >= _remedy_max:
                return False
            _remedy_used += 1
            _remedy_codes.append(code)
            try:
                _new_decision, _new_cards = await SocialEngine._decide_proactive(
                    self,
                    umo=umo,
                    u_copy=u_copy,
                    core_context=core_context,
                    reason=reason,
                    reason_meta=reason_meta,
                    persona_prompt=persona_prompt,
                    mind=mind,
                    now=now,
                    bid=bid,
                    uid=uid,
                    memory_note=memory_note,
                    repair={
                        "code": code,
                        "detail": str(detail or "")[:160],
                        "actual": int(actual or 0),
                        "limit": int(limit or 0),
                        "attempt": _remedy_used,
                    },
                )
            except Exception as exc:
                logger.warning(
                    f"[autonomous_social][{bid}] 重写抛错（{code}）: "
                    f"{type(exc).__name__}: {exc}"
                )
                return False
            if _new_decision is None:
                logger.info(f"[autonomous_social][{bid}] 重写时模型不可用（{code}）")
                return False
            if not getattr(_new_decision, "send", False):
                logger.debug(f"[autonomous_social][{bid}] 重写后模型自己决定不发（{code}）")
                return False
            _new_parts = [
                str(_p) for _p in (getattr(_new_decision, "parts", None) or [])
                if str(_p).strip()
            ]
            if not _new_parts:
                return False
            parts = _new_parts
            decision = _new_decision
            _cards = list(_new_cards or [])
            self._m["remedy_total"] = int(self._m.get("remedy_total", 0)) + 1
            try:
                self._m.setdefault("remedy_by_user", {})[f"{bid}:{uid}"] = {
                    "attempts": int(_remedy_used),
                    "code": str(code or ""),
                }
            except Exception as exc:
                logger.debug(f"[autonomous_social] 本轮重写计数失败: {exc}")
            try:
                self.state.note_remedy(
                    u, attempts=_remedy_used, code=code,
                    detail=str(detail or ""), now=self._time(),
                )
            except Exception as exc:
                logger.debug(f"[autonomous_social] 重写记录写入失败: {exc}")
            logger.info(
                f"[autonomous_social][{bid}] 被拦后重写第 {_remedy_used} 次（{code}）"
            )
            return True

        while True:
            ok, why = verify_hard_safety(parts[0])

            # Same-user anchor cooldown only; shared candidates may be used for different recipients.

            _about = str((reason_meta or {}).get("about") or "")
            _a2 = (reason_meta or {}).get("anchor")
            if not _about and isinstance(_a2, dict):
                _about = str(_a2.get("about") or "")
            if ok and _about and self.cfg.anchor_repeat_cooldown_hours > 0:
                try:
                    _said_to_them = bool(self.state.anchor_used_for(
                        bid, uid, _about, self._time(),
                        hours=self.cfg.anchor_repeat_cooldown_hours,
                    ))
                except Exception:
                    _said_to_them = False
                if _said_to_them:
                    self._m["anchor_same_user_total"] = int(
                        self._m.get("anchor_same_user_total", 0)) + 1
                    ok = False
                    why = f"「{_about[:16]}」刚跟 TA 说过了，换一个"
                    drop_anchor(u, _about, self._time())

            if not ok:
                if await _remedy("verify_rejected", why):
                    continue
                self._m["last_failure"] = f"[{bid}] 验收不过：{why}"
                self._m["last_rejected"] = (raw_generated or parts[0])[:200]
                self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
                self._m["rule_total"] = int(self._m.get("rule_total", 0)) + 1
                if throttle.allow("verify.rejected", window=1800.0):
                    logger.info(
                        f"[autonomous_social][{bid}] 验收不过，未发送：{why}｜"
                        f"原文：{(raw_generated or parts[0])[:120]!r}"
                        + throttle.summary("verify.rejected")
                    )
                # 记下来，主人能在状态页/主动消息记录里看到「本来要发什么、被哪条拦下」
                u["last_rejected"] = why
                _ra = (reason_meta or {}).get("anchor")
                if isinstance(_ra, dict) and _ra.get("about"):
                    anchor_mod.mark_failed(u, str(_ra.get("about")), self._time())
                self.state.mark_dirty()
                defer_cue()
                return _gate_blocked(self, 
                    "verify_rejected", f"验收不过：{why}", why=str(why or "")[:120]
                )

            # 由头在**真的发出去**这一刻才消费。前面任何一步失败都不算——
            # 一次模型抽风不该让这个话题冷掉 7 天。
            #
            # 拆段与间隔不在这里猜：交给该 Bot 在 AstrBot 里的「分段回复」设置。
            # 没开分段的 Bot：多段合并为整条发；开了的：按它的拆分法与间隔逐段发。
            segments, waits = pacing.plan_segments(
                parts, umo, self.context,
                allow_burst=bool(getattr(self.cfg, "allow_burst", False)),
            )
            if not segments:
                return _gate_blocked(self, "no_segments", "拆段规划为空")
            # 长段按句末切开，而不是整条拒发（v4.0.0）。
            # 放在验收之前：验收对超长是「整条不发」，而超长恰恰是她这次话多、
            # 有话想说的样子。切完内容一个字都不删；切不开的（单句就超限）
            # 原样交给下面拒发——宁可丢，也不把句子拦腰截断凑长度。
            segments, waits = _split_oversize_segments(
                segments, waits, int(getattr(self.cfg, "max_message_length", 0) or 0)
            )
            # Respect the platform segmentation plan; never merge or reshape generated text.
            # Validate the complete draft while preserving every generated segment.
            _recent = [e.get("text", "") for e in self.state.recent_proactive(bid, uid, self._time())]
            _called = str(self._last_persona.get(bid, "") or "")
            _sp_priv = _species_safe(self, bid)
            bad_seg, seg_why = self._verify_all_segments(
                segments, recent=_recent, called=_called, species=_sp_priv,
                max_length=int(getattr(self.cfg, "max_message_length", 0) or 0),
                peer_context=u.get("conversation") or (),
                peer_context_kind="private",
                now=self._time(),
            )
            if seg_why and not bad_seg:
                bad_seg = "[empty segment]"
            if bad_seg:
                _seg_code = "too_long" if _too_long_text(seg_why) else "segment_rejected"
                _seg_actual = max([len(str(_s or "")) for _s in (segments or [])] or [0])
                if await _remedy(
                    _seg_code, seg_why, actual=_seg_actual,
                    limit=int(getattr(self.cfg, "max_message_length", 0) or 0),
                ):
                    continue
                self._m["last_failure"] = f"[{bid}] 后续段验收不过：{seg_why}"
                self._m["last_rejected"] = str(bad_seg)[:200]
                self._m["rejected_total"] = int(self._m.get("rejected_total", 0)) + 1
                self._m["rule_total"] = int(self._m.get("rule_total", 0)) + 1
                if throttle.allow("verify.rejected", window=1800.0):
                    logger.info(
                        f"[autonomous_social][{bid}] 后续段验收不过，未发送：{seg_why}｜"
                        f"原文：{str(bad_seg)[:120]!r}" + throttle.summary("verify.rejected")
                    )
                u["last_rejected"] = seg_why
                self.state.mark_dirty()
                # 这条由头这次是「她驾驭不了这句话」，得记一次失败——否则 `defer_cue()`
                # 对普通由头是空操作，下一轮会被重新挑中，每轮复发。
                fail_anchor()
                defer_cue()
                return _gate_blocked(self, 
                    "segment_rejected", f"后续段验收不过：{seg_why}", why=str(seg_why or "")[:120]
                )

            # ── 发送前四道闸（v2.1.4）────────────────────────────────
            # 位置：拆段与验收都过了、配额还没占。放在更早会拿半截正文判（拆段前
            # parts 与最终发出的 segments 可能不是同一份），放在发送之后就没有意义。
            # 拦下不消费由头：这几道说的是「这一条不能这么发」，不是「这件事不值得说」，
            # 与 verify 失败（她驾驭不了这句话）要分开算。
            _gate_text = "\n".join(str(s or "") for s in segments)
            _gate_inflight: List[Dict[str, Any]] = []
            _gate_now = now
            try:
                _gate_now = self._time()
                for _row in self.state.recent_proactive(bid, uid, _gate_now):
                    if not isinstance(_row, dict):
                        continue
                    _ts = _num(_row.get("ts", 0) or 0)
                    if _ts and 0 <= _gate_now - _ts <= 1800.0:
                        # social 没有投递回执账本：最近发出去的主动消息就是「可能还在路上」
                        # 的那批（发送成功即算 accepted），这里按 accepted 喂给闸。
                        _gate_inflight.append(
                            {"state": "accepted", "text": str(_row.get("text") or ""), "ts": _ts}
                        )
            except Exception as exc:
                logger.warning(f"[autonomous_social] 在途消息收集失败，停止发送: {exc}")
                return _gate_blocked(self, "duplicate_gate_unavailable", "无法确认是否会重复发送")
            if not _cards:
                try:
                    _cards = await SocialEngine._evidence_cards(self, bid, uid=uid, at=now)
                except Exception as exc:
                    logger.debug(f"[autonomous_social] 最终事实闸取卡失败（按空卡核验）: {exc}")
                    _cards = []
            # v3.0.6：过期卡只当背景，不能当证据。证据闸与「她声称做过、
            # 但没有出处的事」的核对都只认未过期的卡——否则模型引用一句
            # 上回对话里的旧事，就能让编出来的细节混过去。
            _cards_live = [
                _c
                for _c in _cards
                if not (isinstance(_c, dict) and _c.get("background"))
            ]
            _gate_code, _gate_detail = "", ""
            try:
                _gate_code, _gate_detail = SocialEngine._pre_send_gate(
                    self,
                    _gate_text,
                    inflight=_gate_inflight,
                    plan=getattr(decision, "plan", None) if decision is not None else None,
                    cards=_cards_live,
                    at=_gate_now,
                )
            except Exception as exc:
                logger.warning(f"[autonomous_social] 发前闸判定失败，停止发送: {exc}")
                _gate_code, _gate_detail = "send_gate_unavailable", "发送安全检查暂时不可用"
            if _gate_code:
                _gate_cn = {
                    "refusal_detected": "这条是模型/平台的拒答话术，不是她的话，不发",
                    "duplicate_inflight": "和在途未确认的那条太像，可能重复，不发",
                    "evidence_missing": "这条引用了证据卡里没有的事（编的），不发",
                }.get(_gate_code, "发送前闸拦下")
                self.log(f"发前闸拦下：{_gate_code}（{_gate_detail}）")
                if _gate_code in ("evidence_missing", "duplicate_inflight", "refusal_detected"):
                    if await _remedy(_gate_code, str(_gate_detail or "")):
                        continue
                return _gate_blocked(self, _gate_code, _gate_cn, detail=str(_gate_detail or "")[:120])
            missing_activity = private_turn.unsupported_activity(
                _gate_text, private_turn.event_facts(_cards_live, reason_meta),
            )
            if missing_activity:
                if await _remedy("unsupported_activity", str(missing_activity or "")):
                    continue
                fail_anchor()
                defer_cue()
                return _gate_blocked(self, "unsupported_activity", "正文声称做过一件没有出处的事，不发",
                                     detail=missing_activity[:100])
            break

        live_user = SocialEngine._live_private_user(self, bid, uid)
        if (live_user is None or str(live_user.get("umo") or "") != umo
                or SocialEngine._record_persona(self, bid, uid, live_user) != persona_at_start
                or private_turn.peer_revision(live_user) != peer_revision):
            return _gate_blocked(self, "peer_just_replied", "对话已有新消息或会话已变化，不发送旧草稿")
        route_code, route_text = SocialEngine._route_reason(self, bid, uid, live_user)
        if route_code:
            return _gate_blocked(self, route_code, route_text)
        if allow_veto and waiting_for_peer and private_turn.reply_without_turn(_gate_text):
            return _gate_blocked(
                self, "awaiting_user", "上一条主动消息仍待回应，本轮草稿呈现为回答不存在的提问"
            )
        # ── v2.1.5 发信链路三件：熔断 → 收口 → 预算 ─────────────
        # 都放在配额之前：它们拦的是「这一轮根本不该占用发送额度」的情况，
        # 先占配额再退，会把这一小时的名额白白烧掉。
        _plat_open, _plat_text = SocialEngine._platform_circuit(self, _gate_now)
        if _plat_open:
            return _gate_blocked(
                self, "platform_circuit", _plat_text, detail=str(_plat_text or "")[:120]
            )
        _rhythm_code, _rhythm_text = SocialEngine._rhythm_gate(self, bid, uid, now=_gate_now)
        if _rhythm_code:
            _gate_note(self, _rhythm_code, _rhythm_text, uid=str(uid or "")[:64])
            return False, _rhythm_text
        _budget_full, _budget_text = SocialEngine._budget_gate(self, bid, uid, now=_gate_now)
        if _budget_full:
            return _gate_blocked(
                self, "delivery_budget_full", _budget_text, detail=str(_budget_text or "")[:120]
            )
        # 配额在**发送之前**占掉，且与发送之间不留 await（见 `_hourly_reserve`）。
        # 上面那道早退只是省一次 LLM，真正的闸门在这里。
        # v2.1.7：名单用户要同时占角色窗口和 TA 的按人窗口，所以只在真有按人额度时
        # 传 uid；普通路径保持单参调用——既有测试桩把 `_hourly_reserve` 绑成一参
        # lambda，没必要为了一个用不到的层去改它们的形状。
        if _sc_hour_cap > 0:
            _hour_reserved = self._hourly_reserve(bid, uid, special_care=True)
        else:
            _hour_reserved = self._hourly_reserve(bid)
        if not _hour_reserved:
            return _gate_blocked(self, 
                "hourly_reserve_exhausted",
                "这一小时已经发够了，先歇着（念头保留，下一轮继续）",
            )
        _send_res = await self._send_with_retry(umo, segments[0], bid)
        sent_ok, err, peer_unreachable = _send_res
        if not sent_ok:
            if _sc_hour_cap > 0:
                self._hourly_refund(bid, uid, special_care=True)
            else:
                self._hourly_refund(bid)
            if _is_local_skip(_send_res):
                # 本地主动跳过（安静时段/按人冷却/坏 umo/平台熔断）：这次根本就没试，
                # 不是「TA 收不到」。所以投递账本、发送失败退避、giveup、last_failed
                # 一律不记——那几笔账的语义都是「这个人/这个平台出问题了」，照记会让
                # 一个健康的人在安静时段过后背着「发不出去」的账，平台恢复了她反而
                # 不再找他。
                #
                # 念头也**不**推 retry_at：`_defer_cue_only` 会把 cue 的 retry 往后推
                # 6 小时（CUE_RETRY_DELAY_SECONDS），而安静时段/按人冷却几十分钟就过去
                # 了，推 6 小时等于把一条马上能发的念头压死。下一轮心跳自然会再走到
                # 这里，代价只是一次 LLM——比压死念头便宜。
                if throttle.allow(f"send.local_skip.{bid or '-'}"):
                    logger.debug(
                        f"[autonomous_social] 本轮不发送（本地闸，不算失败）：{err}"
                        + throttle.summary(f"send.local_skip.{bid or '-'}")
                    )
                return _gate_blocked(self, 
                    "send_local_skip",
                    f"这一轮没发（{err}），念头保留",
                    err=str(err or "")[:120],
                )
            # 投递账本：失败也要记。平台明确拒发=确定没出去（not_sent）；
            # 其余（超时/未知）按 unknown——可能已经送到，不能当成没发。
            _delivery_state = "unknown"
            try:
                _ob = _opt_module("outbound")
                if _ob is not None:
                    _cls = _ob.classify_send_error(str(err or ""))
                    _delivery_state = str((_cls or {}).get("state") or "unknown")
                elif peer_unreachable:
                    _delivery_state = "not_sent"
            except Exception:
                _delivery_state = "unknown"
            SocialEngine._delivery_record(self, bid, uid, _delivery_state)
            # 发送失败是可以重试的（换一轮心跳、换个时间再来），但不该拿掉这件事
            # 本身——所以推的是 retry_at，寿命 expire_at 不动。
            self._defer_cue_only(u, reason_meta)
            # 「目标已经不存在了」（非好友 / 已被移出群聊）：这不是「他不回话」，
            # 是**他压根收不到**。所以既不记 giveup（那账只由「对方先开口」解除，
            # 而这个人永远不会先开口），也不记发送失败退避（那只会让健康的人在
            # 下一次心跳前多等一会儿）——直接永久隔离，见下面。
            permanent_dead = peer_unreachable and self._is_permanent_dead_error(err)
            platform_side = self._platform_problem(err or "")
            # P2-03：**平台侧失败也要落冷却**。原来这里写成
            # `if not (permanent_dead or platform_side): _mark_send_failed(...)`，
            # 于是 platform_side=True 时整个调用被跳过——「未找到匹配的会话平台」这类
            # 不会自愈的失败没有任何冷却，下一轮心跳照样花一次完整 LLM 再撞同一面墙
            # （线上同一 uid 15.7 小时 46 次）。平台侧由 `_mark_send_failed` 自己按
            # 30 分钟 → ×4 → 12 小时封顶升档；永久死目标直接走下面的 block_send。
            if not permanent_dead:
                self._mark_send_failed(u, platform_side=platform_side, reason=err or "")
            # 平台侧的问题（适配器没就绪/不支持主动消息/抖动）与「他」无关：
            # 无条件计 giveup 时，两次这样的失败就把**低档**用户写 `quiesced_at`，
            # 而它只由「对方先开口」解除 —— 平台恢复后她再也不主动找这个人。
            # 永久死目标同理不计：下面会把 giveup/quiesced 一并清掉。
            if not (permanent_dead or platform_side):
                self._note_giveup(u, bid, self._time())
            self._m["last_failed"] = self._time()
            self._m["last_failure"] = f"[{bid}] 发送失败：{(err or '原因未知')[:70]}"
            # 只在平台明确说「这个人发不了」（非好友/已注销）时才隔离。平台没就绪、
            # 不支持主动消息、结果未知这些都不是他的错，隔离只会让一个健康的人
            # 凭空消失 24 小时，而且被当成「TA 不想理我」写进关系账本。
            #
            # 「请添加对方为好友」是**永久**的：好友删了不会自己回来，24h 隔离
            # 只是让下一轮心跳再写一遍完整 LLM、再撞一次同一面墙（线上就是这样
            # 把每轮的「尝试配额」吃光的）。用户原话：
            # 「关于报错 出现 请添加对方为好友/你已被移除群聊的报错就该对目标永久丢弃」。
            # 永久隔离**不删状态**——对方哪天回来发消息，`observe` 会清掉它，
            # 认识多久、聊过多少一分不丢。
            if peer_unreachable:
                if permanent_dead:
                    self.state.block_send(
                        bid, uid, self._time() + _PERMANENT_DEAD_SECONDS, err
                    )
                    if throttle.allow(f"send.dead.{bid}.{uid}"):
                        logger.warning(
                            f"[autonomous_social] {uid}（bid={bid}, umo={umo}）平台报告"
                            f"目标已不存在（非好友/已被移出群聊），**永久丢弃**"
                            f"（对方先说话才恢复）：{err}"
                            + throttle.summary(f"send.dead.{bid}.{uid}")
                        )
                    # 永久目标不进「连着发不出去」的 giveup 账：那账是给
                    # 「一直不回话的人」的，而这个人压根收不到。
                    u["giveup_count"] = 0
                    u["quiesced_at"] = 0.0
                    self.state.mark_dirty()
                    return _gate_blocked(self, 
                        "peer_gone_permanent",
                        f"目标已不存在（非好友/已被移出群聊），已永久丢弃：{err}",
                        err=str(err or "")[:120],
                    )
                self.state.block_send(
                    bid, uid, self._time() + SEND_BLOCK_HOURS * 3600.0, err
                )
                if throttle.allow(f"send.blocked.{bid}.{uid}"):
                    logger.warning(
                        f"[autonomous_social] {uid}（bid={bid}, umo={umo}）平台报告发不到这个人，"
                        f"隔离 {SEND_BLOCK_HOURS}h：{err}" + throttle.summary(f"send.blocked.{bid}.{uid}")
                    )
            elif self._platform_problem(err) and throttle.allow(f"send.platform.{bid}"):
                logger.warning(
                    f"[autonomous_social] {uid} 发送失败但原因在平台侧（不隔离该用户）：{err}"
                    + throttle.summary(f"send.platform.{bid}")
                )
            return _gate_blocked(self, 
                "send_failed", f"消息写好了但发送失败：{err}", err=str(err or "")[:120]
            )

        sent_ts = self._time()
        # P2-13：发送已经成功，后面的记账再出事也不能把「已送达」变成「发送失败」。
        # 原来这一整段裸奔，任何一步抛异常都会冒到 speak() 的 `except BaseException`，
        # 那里按「没发出去」退额度、写 last_failed —— 用户收到消息，插件却以为没发。
        # 记账失败只告警（限流），返回值仍是「发成功」。
        try:
            msg_type = reason_meta.get("msg_type") if reason_meta else None
            category = str((reason_meta or {}).get("category") or "")
            # 投递账本：这条发出去了。收口/预算/熔断三件都靠它判断「上一轮到底到没到」。
            SocialEngine._delivery_record(self, bid, uid, "delivered", sent_ts)
            # v3.0.8：这条真发出去了，上一轮的基础设施保留可以撤了。
            try:
                self.state.clear_infra_hold(u)
            except Exception as exc:
                logger.debug(f"[autonomous_social] 基础设施保留清除失败: {exc}")
            # 「你有多长时间没回我」——记下来，写进运行指标，主人一眼能看到
            try:
                u["reply_gap_hours"] = round(
                    max(0.0, sent_ts - _num(u.get("last_seen", 0) or 0)) / 3600.0, 1
                )
            except (TypeError, ValueError):
                pass
            _a = (reason_meta or {}).get("anchor")
            if isinstance(_a, dict) and _a.get("about"):
                anchor_mod.consume(u, str(_a.get("about")), sent_ts)
            # 配额已经在发送前占掉了（见上面的 `_hourly_reserve`），这里不再记一次。
            self._m["last_sent"] = sent_ts
            self._m["sent_total"] = int(self._m.get("sent_total", 0)) + 1
            # 本次运行单独记一条：`sent_total` 跨重启累计，面板上光看它分不清
            # 「这台机器刚发了 900 条」和「历史上发过 900 条、今天一条没发」。
            self._m["sent_run"] = int(self._m.get("sent_run", 0)) + 1
            # v4.1.0：真发出去也留一条，和「进候选 / 被拦 / 模型否决」串成完整链路。
            # 这是唯一能回答「她刚刚是不是真的说了」的地方——日志默认是关的。
            try:
                _meta_sent = reason_meta if isinstance(reason_meta, dict) else {}
                SocialEngine._intent_trace(
                    self, "sent",
                    code=str(category or ""),
                    text=(segments[0] if segments else ""),
                    intent=str(_meta_sent.get("about") or "") or str(reason or ""),
                    category=str(category or ""),
                )
            except Exception:
                pass
            # 她在这条里又许了新诺？记下来，到点她会自己兑现
            promise = str(getattr(decision, "promise", "") or "")
            if promise:
                self.state.note_promise(u, promise, sent_ts)
                # v2.1.6：承诺里说了时间（「下周三」）就按那个时刻到期，否则保持 20 小时
                self._note_promise_deadline(u, promise, sent_ts)
            if category == "promise":
                # 这件已经做了，别再提醒自己
                _done_about = str((reason_meta or {}).get("about") or "").strip()
                kept = [
                    i for i in promise_entries(u)
                    if str(i.get("about", "")).strip() != _done_about
                ]
                u["promises"] = kept
                # 兑现了 → 落一条长期记忆。中间层不再管它，但这件事真的发生过。
                if _done_about:
                    self._remember_open_closed(
                        umo, uid, _done_about, segments[0], kind="promise", bid=bid
                    )
            # 问候与收场本来就不要求对方回：它们不进「等一句回话」的计时器，
            # 否则「从来没回过早安」会被当成「连着被冷落」，念头天花板永久压死，
            # 而衰减的锚点（last_sent）又每天被问候刷新，永远等不到。
            _sent_about = str((reason_meta or {}).get("about") or "")
            if not _sent_about:
                _a = (reason_meta or {}).get("anchor")
                if isinstance(_a, dict):
                    _sent_about = str(_a.get("about") or "")
            self.state.record_outgoing(
                bid, uid, segments[0], msg_type,
                about=_sent_about,
                expect_reply=category not in ("greet", "closer"),
                why=self._why_now(bid, u, category, reason, reason_meta, sent_ts),
                store_text=self.cfg.store_message_text,
            )
            # 记忆联动：把这条主动消息写回记忆库（后台任务，失败不影响主链路）。
            # 带上由头：将来按由头检索时，它就是「这件事她开过口」的证据。
            self._remember_proactive(
                umo, uid, segments[0], sent_ts, about=_sent_about, bid=bid
            )
            # 会话历史：主动消息不经过 respond，框架不会自己记；补一条 assistant 条目
            self._persist_proactive_to_history(bid, uid, umo, segments[0])
            # 发成功了，之前那次失败就不再约束他（四个字段一起清，见 `_clear_send_failure`）
            SocialEngine._clear_send_failure(u)
            # 发成了 → 不再是「连着发不出去」
            u["giveup_count"] = 0
            u["quiesced_at"] = 0.0
            if category in ("probe", "presence", "continue"):
                # 记的是「这次追问发出去的时刻」。thread_reason 用它判断：
                # **追过一次之后对方有没有说过新话**——说过就是新断点，可以说；
                # 没说就还是那个断点，不再追第二遍。
                #
                # 以前记的是断点时间戳并拿它跟 last_said 比相等，而 last_said 每次都
                # 会被她自己这条消息推进，等式第二次就必然不成立，守卫等于没有。
                # 真实表现：一个每小时回一句的用户，7 天被追问 44 次。
                #
                # continue 走同一笔账：一段沉默只接一次话，接完等对方开口才算新的一段。
                u["thread_asked_at"] = sent_ts
                # v4.3.9：连问次数。awaiting_reply 用它做上限——问满 AWAY_MAX_ASKS 次
                # 对方仍没开口，就不再永久静音，交给间隔/上限/静默这几道闸管节奏。
                u["thread_asked_count"] = int(u.get("thread_asked_count") or 0) + 1
                u["thread_for"] = thread_anchor
                u["thread_at"] = sent_ts
            elif category == "loop":
                # 问过这一件就不再挂着，否则每次心跳都会把它捡回来问一遍；
                # 其余几件留着——一次只问一件，不是把整叠清空
                self._drop_loop(u, str((reason_meta or {}).get("about") or ""))
                u["loop_at"] = sent_ts
                # 追问回执：**只在这里写**（上面发送失败的分支已经 return）。没送到
                # 不能算「问过了」，否则 48 小时内对方没回音时会被当成「复核」而不是
                # 「第一次问」，语气与预期全错。
                try:
                    mark_followup_sent(u, str((reason_meta or {}).get("about") or ""), sent_ts)
                except Exception as e:
                    self.log(f"记追问回执失败（忽略）: {e}")
            elif (category == "cue"
                  or str((_a or {}).get("kind") or "") == anchors.KIND_CUE):
                # 时间锚点被当成由头说出口了：消费掉它，别让「你们说好的：…」在提示词里
                # 挂到 36 小时寿命结束。问候/收场不会走到这里（它们的 meta 没有这条由头），
                # 所以「一句早安把『TA 说明天面试』吃掉」那条老问题不会回来。
                u["cue"] = ""
                u["cue_due"] = 0.0
                u["cue_expire_at"] = 0.0
                u["cue_retry_at"] = 0.0
                u["cue_tries"] = 0
            elif category == "closer":
                u["closer_for"] = self._closer_marker(u, sent_ts)
                u["closer_at"] = sent_ts
            elif category == "greet":
                # 今天这个窗口已经问候过：记下日期与种类，同一窗口不再发第二遍
                u["greet_kind"] = str((reason_meta or {}).get("kind") or "")
                u["greet_day"] = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
                u["greet_at"] = sent_ts
                # 问候本来就是「不用回」的话（晚安没人理很正常）：预先记成已收场，
                # 别让收场路径 8 小时后给一句没被回的早安补「没事 我就是随口一说」。
                # 与 closer 分支走同一个标记助手，免得写成 sent_ts 与 last_sent 不等值，
                # 让 closer_reason 的等值守卫失效（等于预告收场没生效）。
                u["closer_for"] = self._closer_marker(u, sent_ts)
            # 兄弟 bot 的防刷屏账（v1.28.16）：**真的发成功了**才记，失败/被否决不占额度。
            # 记完 `bot_peer_block_reason` 下次就能算出 6 小时/每天一条两道闸。
            if is_bot_peer:
                try:
                    _peer_day = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
                except Exception:
                    # 日期取不出来就只记「多久前」，日上限这条失效（6 小时闸仍在）。
                    _peer_day = ""
                note_bot_peer_sent(u, sent_ts, _peer_day)
            # 特别关心（v1.28.17）：记今天找过 TA 几次（日上限用），顺手把标记落盘。
            if _sc:
                _sc_day = self._moment_of(bid, sent_ts).strftime("%Y-%m-%d")
                if str(u.get("special_care_sent_day", "") or "") == _sc_day:
                    try:
                        u["special_care_sent_count"] = (
                            int(_num(u.get("special_care_sent_count", 0) or 0)) + 1
                        )
                    except (TypeError, ValueError):
                        u["special_care_sent_count"] = 1
                else:
                    u["special_care_sent_day"] = _sc_day
                    u["special_care_sent_count"] = 1
                u["special_care"] = True
                if not u.get("special_care_source"):
                    u["special_care_source"] = "manual"
            bot = self.state.bot(bid)
            bot["last_global_send"] = sent_ts
            # v2.2.52：让其它角色看到「刚有人主动开口过」，全局错峰令牌
            # v3.0.0：连发送者一起记，全局闸才能区分「同账号」与「别的角色」
            self.state.note_any_bot_proactive(
                sent_ts,
                bid=bid,
                uid=uid,
                platform=SocialEngine._account_platform(self, bid),
            )
            SocialEngine._note_cross_role_release(self, bid, uid, sent_ts)
            await self._persist_state()
        except Exception as _acct_exc:
            if throttle.allow(f"speak.account.{bid}"):
                logger.warning(
                    f"[autonomous_social] 发送成功但记账失败（消息已送达，不回退额度）: {_acct_exc}"
                    + throttle.summary(f"speak.account.{bid}")
                )
        self.signals.note_proactive(uid, sent_ts, bid, text=segments[0])
        if len(segments) > 1:
            self._schedule_burst(bid, uid, segments[1:], waits, sent_ts)
            veto_note = f"\n（按这个 Bot 的分段设置，稍后还会补 {len(segments) - 1} 条）"
        self._last_llm_error.pop(bid, None)
        return True, (
            f"已主动联系 {uid}（类型={msg_type}，念头={urge:.2f}）：\n{segments[0]}{veto_note}"
        )

    def _track_aggression(
        self,
        u: Dict[str, Any],
        user_core: Optional[Dict[str, Any]],
        now: float,
    ) -> None:
        """「她心里记着这件事」的两道限：持续高位才算、而且用完有节制。

        Core 的 per-user mood.aggression 是**她对 TA 的不满**，由 TA 的话引起。以前
        只在 28 以上就翻成「心里有点不满」塞进提示词——而这个值常年 0~20，等于她
        天天有气。现在要连着几次采样都在高位，而且用过一次之后三天内不再提。
        记账在 state 上，生成器只读（target 是 u 的副本，在那里改是改不掉的）。
        """
        mood = (user_core or {}).get("mood")
        raw = mood.get("aggression") if isinstance(mood, dict) else None
        try:
            value = float(raw) if raw is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        try:
            prev = int(_num(u.get("aggr_high_n", 0) or 0))
        except (TypeError, ValueError):
            prev = 0
        n = prev + 1 if value >= AGGR_NOTE_THRESHOLD else 0
        if n != prev:
            u["aggr_high_n"] = n
            self.state.mark_dirty()
        if n >= AGGR_NOTE_SAMPLES and now - _num(u.get("aggr_note_at", 0) or 0) >= AGGR_NOTE_COOLDOWN:
            u["aggr_note_at"] = now
            self.state.mark_dirty()

    # ─── 证据卡与发前闸（v2.1.4）────────────────────────────────
    #
    # 为什么放在 engine：证据卡只有这一层拿得到（Core 门面 / 契约快照 / 本地由头池），
    # generator 只该消费；四道闸又必须在「正文定稿、还没占配额」这一瞬间判。
    # 两层都按 fail-open 写：拿不到卡就按空卡走（规划侧会显式告诉模型「手里没证据」），
    # 闸自己出错就放行——闸是为了少发一条假消息，不是为了让消息发不出去。

    @staticmethod
    def _card_identity(target: Any) -> Tuple[str, str]:
        """从生成侧 target 或 role_id 里取 (bid, uid)；认不出就给空串。"""
        if isinstance(target, str):
            return target.strip(), ""
        if isinstance(target, dict):
            bid = str(target.get("bid") or target.get("_bid") or target.get("bot_id") or "")
            uid = str(
                target.get("uid") or target.get("_uid") or target.get("user_id") or ""
            )
            return bid.strip(), uid.strip()
        return "", ""

    def evidence_cards(self, target: Any, *, at: float, limit: int = 5) -> List[Dict[str, Any]]:
        """spec §3 的读取入口：Core 证据卡 → 本地由头 → 空列表。绝不抛。

        target 允许是生成侧的 u_copy，也允许直接给 role_id（bid）。取不到身份时
        返回空列表：没有身份就无从查卡；空卡会让规划侧明确说「手里没证据」，
        而不是逼它编一件。
        """
        try:
            bid, uid = SocialEngine._card_identity(target)
            return SocialEngine._collect_cards(self, bid, uid, at=at, limit=limit)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取证据卡失败（按空卡处理）: {exc}")
            return []

    async def _evidence_cards(
        self, role_id: str, *, uid: str = "", at: float = 0.0, limit: int = 5,
        dropped: Optional[List[Dict[str, Any]]] = None,
        background: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """一次主动里只取一次卡：规划看到的卡与证据闸校验的卡必须是同一份。

        两次读取之间 Core 可能刷新（或本地由头池被别的路径动过），那会让「写的时候
        有据可依」和「查的时候查无此据」互相打架，白白拦掉一条正常消息。
        """
        try:
            key = (str(role_id or ""), str(uid or ""), float(at or 0.0))
            # 要留痕（dropped 不是 None）时不走缓存：缓存里只有留下来那几张，
            # 拿它当「这一轮的全部」会把丢弃记录悄悄漏掉。
            if (
                dropped is None
                and background is None
                and getattr(self, "_cards_cache_key", None) == key
            ):
                return list(getattr(self, "_cards_cache", None) or [])
            # 只有真要留痕时才把 dropped 传下去：老调用方和测试替身没有这个形参，
            # 无条件传会让它们变成 TypeError，进而被下面的兜底吞成「没有卡」。
            _kwargs: Dict[str, Any] = {"at": key[2], "limit": limit}
            if dropped is not None:
                _kwargs["dropped"] = dropped
            # 同上：background 是老收集函数的可选形参，同样只在用到时才传。
            if background is not None:
                _kwargs["background"] = background
            cards = SocialEngine._collect_cards(self, key[0], key[1], **_kwargs)
            self._cards_cache_key = key
            self._cards_cache = cards
            return list(cards)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取证据卡失败（按空卡处理）: {exc}")
            return []

    def _collect_cards(
        self, bid: str, uid: str, *, at: float, limit: int = 5,
        dropped: Optional[List[Dict[str, Any]]] = None,
        background: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """按 spec §3 的优先级收集卡片；每一层失败都只影响这一层。

        顺序：门面 opportunities/materials（core 新版本才有）→ 契约快照里的同名键
        （门面只给了一半时的补充）→ 本地 social/anchors.py 的由头转卡（兜底）。
        最后一种不是「退而求其次」：没有 core 的用户本来就只有本地由头，有卡可依
        比让模型空手编要强。
        """
        try:
            limit = max(1, int(limit or 5))
        except (TypeError, ValueError):
            limit = 5
        cards: List[Dict[str, Any]] = []

        # 1) 门面直给。名字不在 CAPABILITIES 里（旧 core 没有），所以按「方法在不在」判。
        facade = None
        try:
            facade = self._core_facade()
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取门面失败（证据卡按无处理）: {exc}")
            facade = None
        for name in ("opportunities", "materials"):
            fn = getattr(facade, name, None) if facade is not None else None
            if not callable(fn):
                continue
            try:
                raw_cards = fn(bid)
            except Exception as exc:
                logger.debug(f"[autonomous_social] 门面 {name}() 失败: {exc}")
                continue
            cards.extend(
                SocialEngine._normalize_cards(
                    raw_cards, at=at, dropped=dropped, background=background
                )
            )

        # 2) 契约快照。门面没给、或只给了一半时补齐；快照读不到就当没有。
        if len(cards) < limit:
            user_core = None
            try:
                root = SocialEngine._read_core_root(self)
                if root:
                    user_core = SocialEngine._core_snapshot(self, bid, uid, root=root)
            except Exception as exc:
                logger.debug(f"[autonomous_social] 读 Core 快照失败（证据卡按无处理）: {exc}")
                user_core = None
            if isinstance(user_core, dict):
                block_fn = getattr(anchors, "contract_blocks", None)
                if callable(block_fn):
                    try:
                        blocks = block_fn(user_core, user_core.get("contract"), now=at) or {}
                        for name in ("opportunities", "materials"):
                            cards.extend(
                                SocialEngine._normalize_cards(
                                    blocks.get(name), at=at, dropped=dropped,
                                    background=background,
                                )
                            )
                    except Exception as exc:
                        logger.debug(f"[autonomous_social] 契约证据卡解析失败: {exc}")

        # 3) **真实说过的原话**（v3.0.0）。门面/契约都没给够时，把她和这个人
        #    最近的对话原文补成带方向的证据卡：以前这六句只进规划器、不进证据，
        #    于是「你上次说……」没有依据，只能靠上下文猜（线上被骂「像失忆」）。
        if len(cards) < limit:
            try:
                cards.extend(
                    SocialEngine._cards_from_conversation(self, bid, uid, at=at, limit=limit)
                )
            except Exception as exc:
                logger.debug(f"[autonomous_social] 对话原文转证据卡失败（按无处理）: {exc}")

        # 去重（同一张卡可能同时从门面与契约来）后截断。
        seen = set()
        unique: List[Dict[str, Any]] = []
        for card in cards:
            cid = str(card.get("id") or "")
            if cid and cid in seen:
                continue
            if cid:
                seen.add(cid)
            unique.append(card)
        cards = unique[:limit]

        # 3) 本地由头兜底。空清单是允许的：手里没事时她还可以说「就是想跟你说句话」。
        if not cards:
            cards = SocialEngine._cards_from_anchors(self, bid, uid, at=at, limit=limit)
        # v3.0.6：过期不久的卡排在后面当背景。它不占 live 的 limit（上面已经
        # 截断过），也不会被当成证据：闸侧按 background 标记过滤。
        if background:
            cards = list(cards) + list(background)
        return cards

    # v3.0.6：过期卡不再一律丢弃。刚过期不久的还能当「背景」——她记得上回聊到
    # 哪儿，接着话头说，比假装第一次开口更像人；但它不能当证据（发前闸与验收
    # 只认未过期的卡）。超过这个年龄的连背景都不给：两天前的事只会被模型说成
    # 「刚才」，比不说更假。
    EVIDENCE_BACKGROUND_MAX_AGE = 24 * 3600.0
    EVIDENCE_BACKGROUND_MAX_CARDS = 3

    @staticmethod
    def _normalize_cards(
        raw_cards: Any,
        *,
        at: float,
        dropped: Optional[List[Dict[str, Any]]] = None,
        background: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """把 core 给的卡归一成 10 键形状，并处理过期卡。

        过期卡有两条去处（v3.0.6）：刚过期（不超过 EVIDENCE_BACKGROUND_MAX_AGE）
        且 background 清单还空着 → 标 `background: True` 放进 background，只能当
        上下文；更久以前的仍丢弃（写进 dropped，预览会说出来）。
        `generated` 标记这张卡是不是她按人设排出来的（见 _GENERATED_CARD_SOURCES）。
        """
        out: List[Dict[str, Any]] = []
        if isinstance(raw_cards, dict):
            raw_cards = [raw_cards]
        for item in raw_cards or ():
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            detail = str(item.get("detail") or "").strip()
            if not title and not detail:
                continue
            captured = _num(item.get("captured_at", 0) or 0)
            expires = _num(item.get("expires_at", 0) or 0)
            stale = bool(expires and at and expires <= at)
            keep_background = bool(
                stale
                and background is not None
                and (at - expires) <= SocialEngine.EVIDENCE_BACKGROUND_MAX_AGE
                and len(background) < SocialEngine.EVIDENCE_BACKGROUND_MAX_CARDS
            )
            if stale and not keep_background:
                # v3.0.5：预览要把「被丢掉的东西」也说出来——不然用户只看到
                # 空卡，分不清是本来没有，还是拿到了却过期。
                if dropped is not None:
                    dropped.append(
                        {
                            "reason": "expired",
                            "source": str(item.get("source") or "生活素材"),
                            "kind": str(item.get("kind") or "life"),
                            "title": title or detail[:40],
                            "expires_at": expires,
                        }
                    )
                continue
            kind = str(item.get("kind") or "life").strip() or "life"
            source = str(item.get("source") or "生活素材").strip() or "生活素材"
            card = {
                "id": str(item.get("id") or "").strip(),
                "kind": kind,
                "purpose": str(item.get("purpose") or kind).strip() or kind,
                "title": title,
                "detail": detail,
                "source": source,
                "generated": source in _GENERATED_CARD_SOURCES,
                "captured_at": captured or at,
                "expires_at": expires or (at + 6 * 3600.0 if at else 0.0),
                "anchor_key": str(item.get("anchor_key") or "").strip(),
            }
            if stale:
                # 只多两个键，其余形状与 live 卡一致：生成侧照常读 title/detail，
                # 闸侧按 background 标记把它排除在证据之外。
                card["background"] = True
                card["expired_at"] = expires
                if background is not None:
                    background.append(card)
            else:
                out.append(card)
        return out

    def _cards_from_conversation(
        self, bid: str, uid: str, *, at: float, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """把真实说过的原话变成证据卡（v3.0.0）。

        只取这个人最近的一小段对话，保留方向（谁说的）、原文、时间；6 小时后
        过期。`store_text` 关掉时 `conversation[].text` 本来就是空串，这里自然
        出不了卡，不会用摘要冒充原话。
        """
        if not at:
            return []
        try:
            user = self.state.find_user(bid, uid)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取用户状态失败（对话卡按无处理）: {exc}")
            return []
        if not isinstance(user, dict):
            return []
        conv = user.get("conversation")
        if not isinstance(conv, list) or not conv:
            return []
        try:
            max_cards = max(1, int(limit or 5))
        except (TypeError, ValueError):
            max_cards = 5
        cards: List[Dict[str, Any]] = []
        seen: set = set()
        for row in list(conv)[-12:]:
            if not isinstance(row, dict):
                continue
            text = str(row.get("text") or "").strip()
            direction = str(row.get("dir") or "").strip().lower()
            if not text or direction not in ("in", "out"):
                continue
            ts = _num(row.get("ts", 0) or 0) or at
            cid = f"conv:{int(ts)}:{direction}"
            if cid in seen:
                continue
            seen.add(cid)
            cards.append(
                {
                    "id": cid,
                    "kind": "conversation",
                    "purpose": "recent_dialogue",
                    "title": "",
                    "detail": text[:200],
                    "source": "recent_dialogue",
                    "direction": direction,
                    "generated": False,
                    "captured_at": ts,
                    "expires_at": at + 6 * 3600.0,
                    "anchor_key": "",
                }
            )
        return cards[-max_cards:]

    def _cards_from_anchors(
        self, bid: str, uid: str, *, at: float, limit: int = 5
    ) -> List[Dict[str, Any]]:
        """本地由头转卡（spec §3 兜底）：source 固定「由头」，6 小时后过期。"""
        if not at:
            return []
        try:
            user = self.state.user(bid, uid)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取用户状态失败（由头卡按无处理）: {exc}")
            return []
        if not isinstance(user, dict):
            return []
        try:
            rows = anchors.live_anchors(user, at, limit=max(1, int(limit or 5)))
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取本地由头失败（按无处理）: {exc}")
            return []
        cards: List[Dict[str, Any]] = []
        for anchor in rows or ():
            if not isinstance(anchor, dict):
                continue
            about = str(anchor.get("about") or "").strip()
            if not about:
                continue
            stamp = _num(anchor.get("due", 0) or 0) or at
            kind = str(anchor.get("kind") or "life").strip() or "life"
            key = "anchor:" + about[:40]
            cards.append(
                {
                    "id": key,
                    "kind": kind,
                    "purpose": kind,
                    "title": about[:40],
                    "detail": about,
                    "source": "由头",
                    "captured_at": stamp,
                    "expires_at": stamp + 6 * 3600.0,
                    "anchor_key": key,
                }
            )
        return cards

    def _pre_send_gate(
        self,
        text: str,
        *,
        inflight: Any = None,
        plan: Any = None,
        cards: Any = None,
        at: float = 0.0,
    ) -> Tuple[str, str]:
        """拒答、在途重复和正文事实证据的发送前检查；状态不明时停止发送。
        """
        try:
            hit = guards.looks_like_refusal(text)
            if hit:
                return "refusal_detected", hit
        except Exception as exc:
            logger.warning(f"[autonomous_social] 拒答闸不可用，停止发送: {exc}")
            return "safety_gate_unavailable", "拒答检查暂时不可用"
        try:
            if guards.duplicate_inflight(text, inflight, window_seconds=1800.0):
                return "duplicate_inflight", "和在途未确认的那条太像"
        except Exception as exc:
            logger.warning(f"[autonomous_social] 在途重复闸不可用，停止发送: {exc}")
            return "duplicate_gate_unavailable", "无法确认是否会重复发送"
        try:
            facts = list(getattr(plan, "facts", None) or []) if plan is not None else []
            if facts:
                missing = guards.evidence_missing(facts, cards)
                said = guards.evidence_in_text(missing, text) if missing else []
                if said:
                    return (
                        "evidence_missing",
                        "%d/%d 条规划事实未获证据支持" % (len(said), len(facts)),
                    )
        except Exception as exc:
            logger.warning(f"[autonomous_social] 规划事实闸不可用，停止发送: {exc}")
            return "evidence_gate_unavailable", "无法核对规划事实"
        try:
            result = grounded_claims(text, cards)
            if isinstance(result, dict) and not result.get("ok", True):
                missing = [str(item) for item in result.get("missing", []) if str(item).strip()]
                detail = "；".join(missing[:3]) or "正文含未获证据支持的具体事实"
                return "evidence_missing", detail[:160]
        except Exception as exc:
            logger.warning(f"[autonomous_social] 正文事实核验器不可用，停止发送: {exc}")
            return "evidence_gate_unavailable", "正文事实核验暂时不可用"
        return "", ""

    @staticmethod
    async def _call_decider(decider, *args, repair: Optional[Dict[str, Any]] = None, **kwargs) -> Any:
        """调生成器的决定函数；只有真的要重写时才把 repair 传下去。

        v3.0.8：老生成器（或测试替身）的参数表里没有 repair，传了会 TypeError。
        这里只在 repair 非空时尝试带 repair，吃了 TypeError 再按原样调一次，
        保证「被拦后重写」这条新路径不会把正常路径带坏。
        """
        if repair:
            try:
                return await decider(*args, repair=repair, **kwargs)
            except TypeError as exc:
                if "repair" not in str(exc):
                    raise
                logger.debug(f"[autonomous_social] 生成器不支持 repair，按原样重调: {exc}")
        return await decider(*args, **kwargs)

    async def _decide_proactive(
        self,
        *,
        umo: str,
        u_copy: Dict[str, Any],
        core_context: str,
        reason: str,
        reason_meta: Any,
        persona_prompt: str,
        mind: Any,
        now: float,
        bid: str,
        uid: str,
        memory_note: str,
        repair: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Any, List[Dict[str, Any]]]:
        """主动消息的「决定」：先规划后写作，任何一环不可用就退回单次 decide。

        v3.0.8：repair 是「上一版被拦了，带着原因重写」的提示，只往生成器透传；
        老生成器或测试替身不接受这个关键字时按原样再调一次，行为与 3.0.7 逐字
        一致（repair 为 None 时压根不会传）。

        Returns:
            (decision, cards)。decision 为 None 表示模型侧完全不可用（与旧路径同义），
            调用方按 llm_unavailable 处理；cards 供后面证据闸复用同一份。

        为什么把退路写在这里而不是调用点：退回 decide() 是行为契约（2.1.3 一致），
        把它散在 _speak_inner 里，以后谁加一个分支就会漏掉一条退路。
        """
        cards: List[Dict[str, Any]] = []
        planning = bool(getattr(self.cfg, "planning_enabled", True))
        decider = getattr(self.generator, "decide_with_plan", None)
        if planning and callable(decider):
            try:
                cards = await SocialEngine._evidence_cards(self, bid, uid=uid, at=now)
            except Exception as exc:
                logger.debug(f"[autonomous_social] 证据卡获取异常（按空卡）: {exc}")
                cards = []
            if not cards:
                # 只是观测：空卡不是失败，规划侧会显式告诉模型「手里没有证据」。
                _gate_note(
                    self, "cards_empty", "这一轮没有证据卡（Core 未提供，本地由头也空）"
                )
            decision = None
            try:
                decision = await SocialEngine._call_decider(
                    decider,
                    umo, u_copy, core_context, reason, reason_meta, persona_prompt, mind,
                    at=now, clock_offset=self._clock_offset_for(bid),
                    memory_note=memory_note, cards=cards, repair=repair,
                )
            except Exception as e:
                if throttle.allow(f"speak.plan.{bid}"):
                    logger.warning(
                        f"[autonomous_social] 规划路径失败，退回单次决定: {type(e).__name__}: {e}"
                        + throttle.summary(f"speak.plan.{bid}")
                    )
            if decision is not None:
                return decision, cards
            _gate_note(self, "plan_unavailable", "规划不可用，退回单次决定（行为与 2.1.3 一致）")

        try:
            decision = await SocialEngine._call_decider(
                self.generator.decide,
                umo, u_copy, core_context, reason, reason_meta, persona_prompt, mind,
                at=now, clock_offset=self._clock_offset_for(bid), memory_note=memory_note,
                repair=repair,
            )
        except Exception as e:
            if throttle.allow(f"speak.decide.{bid}"):
                logger.warning(
                    f"[autonomous_social] LLM 调用失败（provider 取到了但请求挂了）: {type(e).__name__}: {e}"
                    + throttle.summary(f"speak.decide.{bid}")
                )
            decision = None
        return decision, cards

    # ─── 投递账本与发信链路三件（v2.1.5）────────────────────
    #
    # 账本条目形状固定为 {"at","state","bid","uid"}：state 只记投递事实
    # （delivered / not_sent / unknown），不存正文——正文在 conversation 与
    # proactive_log 里已经有了，账本只回答一个问题：这条到底送到没有。

    def _delivery_ledger(self) -> List[Dict[str, Any]]:
        """读投递账本（只读副本，脏条目跳过）。永远不抛。"""
        try:
            data = getattr(self.state, "data", None)
            if not isinstance(data, dict):
                return []
            rows = data.get(DELIVERY_LEDGER_KEY)
            if not isinstance(rows, list):
                return []
            return [row for row in rows if isinstance(row, dict)]
        except Exception:
            return []

    def _delivery_record(
        self, bid: str, uid: str, state: str, at: Optional[float] = None
    ) -> None:
        """记一条投递结果。写失败只 debug：账本坏了不该让发送失败。"""
        try:
            data = getattr(self.state, "data", None)
            if not isinstance(data, dict):
                return
            rows = data.get(DELIVERY_LEDGER_KEY)
            if not isinstance(rows, list):
                rows = []
            try:
                stamp = float(at if at is not None else self._time())
            except (TypeError, ValueError):
                stamp = 0.0
            if not math.isfinite(stamp) or stamp <= 0:
                stamp = 0.0
            rows.append(
                {
                    "at": stamp,
                    "state": str(state or "unknown")[:16],
                    "bid": str(bid or ""),
                    "uid": str(uid or ""),
                }
            )
            data[DELIVERY_LEDGER_KEY] = rows[-DELIVERY_LEDGER_MAX:]
            mark = getattr(self.state, "mark_dirty", None)
            if callable(mark):
                mark()
        except Exception as exc:  # pragma: no cover - 记账失败不影响发送
            logger.debug(f"[autonomous_social] 投递账本写入失败（忽略）: {exc}")

    def _delivery_rows(
        self, bid: str, uid: str, *, now: float, window: float = DELIVERY_LEDGER_WINDOW
    ) -> List[Dict[str, Any]]:
        """取这个人窗口内的投递记录（按时间升序）。

        窗口默认 1 小时：连发收口看的就是「最近一小时我主动说了几次」，
        更早的记录对当下没有意义，还会让判定越来越难放开。
        """
        try:
            at_now = float(now)
            cutoff = at_now - float(window)
            out: List[Dict[str, Any]] = []
            for row in self._delivery_ledger():
                if str(row.get("bid") or "") != str(bid or ""):
                    continue
                if str(row.get("uid") or "") != str(uid or ""):
                    continue
                at = _num(row.get("at", 0) or 0)
                # 未来时间最多容忍 5 分钟（时钟回拨），再远就是脏数据
                if at <= 0 or at < cutoff or at > at_now + 300.0:
                    continue
                out.append({"at": at, "state": str(row.get("state") or "unknown")})
            out.sort(key=lambda item: item["at"])
            return out
        except Exception:
            return []

    # 平台事件表：只收两类——platform_refused 的失败、以及任何一次成功。
    # 口径与 outbound.circuit_state 一致：target_gone / unknown / other 都不进来。
    # 放内存里（引擎实例上），重启清零即可——这是「最近十分钟」的短期事实，
    # 不值得进 state.json，也不会因为一份脏状态让整台机器永久闭嘴。
    def _platform_events(self) -> List[Any]:
        rows = getattr(self, "_platform_send_events", None)
        if not isinstance(rows, list):
            rows = []
            self._platform_send_events = rows
        return rows

    def _platform_event(self, ok: bool) -> None:
        try:
            stamp = float(self._time())
            if not math.isfinite(stamp) or stamp <= 0:
                return
            rows = self._platform_events()
            rows.append((stamp, bool(ok)))
            if len(rows) > 32:
                del rows[:-32]
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[autonomous_social] 平台事件记账失败（忽略）: {exc}")

    def _platform_circuit(self, now: Optional[float] = None) -> Tuple[bool, str]:
        """平台级熔断：返回 (是否熔断中, 中文原因)。模块缺失/异常一律不熔断。"""
        mod = _opt_module("outbound")
        if mod is None:
            return False, ""
        try:
            at = float(now if now is not None else self._time())
            state = mod.circuit_state(self._platform_events(), at)
            if mod.circuit_allows(state, at):
                return False, ""
            until = float(state.get("until") or 0.0)
            left = max(0.0, until - at)
            return True, (
                f"平台连续拒发（{int(state.get('recent') or 0)} 次），"
                f"熔断中，还要 {int(left / 60)} 分钟"
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 平台熔断判定失败（按放行）: {exc}")
            return False, ""

    def _note_platform_failure(self, bid: str, err: str) -> None:
        """失败分类 + 记账：只有平台明确拒绝才进熔断事件流。

        超时/连接中断（unknown）不能进：那种失败可能已经送达，记进去会让
        一次网络抖动把所有人一起停掉。判错的代价不对称，所以只认最窄的一类。
        """
        mod = _opt_module("outbound")
        if mod is None:
            return
        try:
            info = mod.classify_send_error(str(err or ""))
        except Exception:
            return
        if not isinstance(info, dict) or not info.get("platform_refused"):
            return
        # 只有引擎上真的有事件表时才记账：老测试里的假引擎只实现了熔断相关的一小部分
        # 方法，缺一个方法不该让「记一次失败」这条路整个炸掉（fail-open）。
        record = getattr(self, "_platform_event", None)
        if callable(record):
            record(False)
        try:
            at = float(self._time())
            state = mod.circuit_state(self._platform_events(), at)
            if state.get("open") and throttle.allow(f"send.circuit.{bid or '-'}"):
                logger.error(
                    f"[autonomous_social][{bid or '默认'}] 平台连续拒发"
                    f"（{int(state.get('recent') or 0)} 次），熔断 "
                    f"{int(float(state.get('cooldown_seconds') or 0) / 3600)} 小时，"
                    f"期间不生成任何内容：{str(err or '')[:120]}"
                    + throttle.summary(f"send.circuit.{bid or '-'}")
                )
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[autonomous_social] 平台熔断开启失败（忽略）: {exc}")

    def _rhythm_gate(self, bid: str, uid: str, *, now: float) -> Tuple[str, str]:
        """连发收口：返回 (原因码, 中文原因)，空串=放行。

        两件事共用一份投递记录：
        - closing_hold：连着主动找了好几条、对方一条没回，该收口了；
        - burst_state：一小时内主动次数过密，先停一轮等回应。
        round_allows 对坏 state 一律放行——判错的代价是「少说一句」，
        但更常见的错法是数据脏了以后永远不说话，那更糟。
        """
        mod = _opt_module("rhythm")
        if mod is None:
            return "", ""
        try:
            rows = self._delivery_rows(bid, uid, now=now)
            rounds = [
                {"at": row["at"], "delivered": row["state"] == "delivered"}
                for row in rows
            ]
            hold = mod.closing_hold(rounds, now)
            if not mod.round_allows("proactive", hold):
                return "closing_hold", (
                    f"连着主动说了几条，收口静默中"
                    f"（还剩 {int(float(hold.get('remaining_seconds') or 0) / 60)} 分钟）"
                )
            burst = mod.burst_state(rounds, now)
            if not mod.round_allows("proactive", burst):
                return "burst_active", (
                    f"连发 {int(burst.get('count') or 0)} 条还没等到回应，先停一轮"
                )
            return "", ""
        except Exception as exc:
            logger.warning(f"[autonomous_social] 连发收口判定不可用，停止发送: {exc}")
            return "rhythm_unavailable", "发送节奏状态暂时无法确认"

    def _budget_gate(self, bid: str, uid: str, *, now: float) -> Tuple[bool, str]:
        """未决投递预算：返回 (是否占满, 中文原因)。模块缺失/异常一律放行。"""
        mod = _opt_module("budget")
        if mod is None:
            return False, ""
        try:
            rows = self._delivery_rows(bid, uid, now=now)
            entries = [{"at": row["at"], "state": row["state"]} for row in rows]
            occupancy = mod.occupancy(entries, now)
            if mod.budget_allows(occupancy):
                return False, ""
            return True, (
                f"未决投递已占满预算（{int(occupancy.get('occupied') or 0)}/"
                f"{int(occupancy.get('limit') or 0)}），等回执再发"
            )
        except Exception as exc:
            logger.warning(f"[autonomous_social] 投递预算判定不可用，停止发送: {exc}")
            return True, "投递预算状态暂时无法确认"

    @staticmethod
    def _normalize_tool_output(raw: Any) -> Tuple[Optional[List[str]], str]:
        """把 generate_with_tools 的返回值归一成正文列表；认不出返回 (None, "")。"""
        try:
            code = ""
            if isinstance(raw, dict):
                if bool(raw.get("rounds_capped")) or bool(raw.get("capped")):
                    code = "tool_round_cap"
                raw = raw.get("parts") or raw.get("text") or raw.get("reply")
            if isinstance(raw, str):
                text = raw.strip()
                return ([text], code) if text else (None, code)
            if isinstance(raw, (list, tuple)):
                parts = [str(item).strip() for item in raw if str(item or "").strip()]
                return (parts, code) if parts else (None, code)
            return None, code
        except Exception:
            return None, ""

    async def _generate_parts(
        self,
        *,
        umo: str,
        target: Any,
        core_context: str,
        reason: str,
        reason_meta: Any,
        persona_prompt: str,
        mind: Any,
        at: float,
        clock_offset: float,
        memory_note: str,
        memory_raw: Optional[str] = None,
        bid: str = "",
    ) -> Optional[List[str]]:
        """v2.1.5：工具循环开关打开且生成器支持时走 generate_with_tools，否则走老路。

        工具循环是「她先查一下记忆再开口」的降级版，默认关：先让开关能把老路
        原样跑起来，再谈多轮工具。任何异常都退回一次普通 generate——工具查不到
        不是不发消息的理由（fail-open）。
        """
        try:
            tools_on = bool(getattr(self.cfg, "memory_tools_enabled", False))
        except Exception:
            tools_on = False
        fn = getattr(self.generator, "generate_with_tools", None) if tools_on else None
        if callable(fn):
            # 工具要查记忆，得给它一个同步查询口；没有桥就什么都不传，让它如实
            # 报 unknown/no_provider（见 _memory_tool_ctx 里的取舍说明）。
            _tool_ctx = SocialEngine._memory_tool_ctx(
                self, memory_note if memory_raw is None else memory_raw
            )
            try:
                out = fn(
                    umo,
                    target,
                    core_context,
                    reason,
                    reason_meta,
                    persona_prompt,
                    mind,
                    at=at,
                    clock_offset=clock_offset,
                    memory_note=memory_note,
                    memory_query=_tool_ctx.get("query"),
                    memory_sources=_tool_ctx.get("sources"),
                )
                if inspect.isawaitable(out):
                    out = await out
                parts, code = SocialEngine._normalize_tool_output(out)
                if code == "tool_round_cap":
                    _gate_note(self, "tool_round_cap", "工具轮次到上限，按已有材料收口")
                if parts:
                    return parts
            except Exception as exc:
                if throttle.allow(f"speak.tools.{bid or '-'}"):
                    logger.warning(
                        f"[autonomous_social] 工具循环失败，退回普通生成: {exc}"
                        + throttle.summary(f"speak.tools.{bid or '-'}")
                    )
        return await self.generator.generate(
            umo,
            target,
            core_context,
            reason,
            reason_meta,
            persona_prompt,
            mind,
            at=at,
            clock_offset=clock_offset,
            memory_note=memory_note,
        )

    def _memory_tool_ctx(self, memory_note: str):
        """给工具循环准备「本轮记忆快照」的同步查询口（v2.1.5 接线补丁）。

        工具层是同步的（tools.execute_readonly 直接调 handler），记忆桥只有
        async compose_context，两边的节奏对不上。折中：**不在这里再检索一次**。
        生成前已经按这次的由头检索过一轮，结果就在 memory_note 里；工具查到的
        应该是「这一轮她手上真有的那份记忆」，而不是另开一次网络请求——那样既
        慢，又可能拿到另一份快照，和她实际写出来的话对不上。

        没装记忆桥时返回空 dict：不塞 handler、不塞 sources，工具层就会如实报
        unknown/no_provider。宁可让它说「查不到」，也不要喂一份假的空记忆。
        """
        try:
            bridge = self._memory_bridge()
        except Exception:
            bridge = None
        if bridge is None:
            return {}
        text = str(memory_note or "").strip()
        # v3.0.0：这一轮确实没有记忆（桥在但读回空/失败）时也返回空 dict。
        # 以前会塞一个恒返回空串的 query 和空 sources，工具层把它当「查过了，没东西」，
        # 于是面板/日志永远分不清「没记忆」和「没去查」。
        if not text:
            return {}

        def _query(query: Any = None, limit: Any = None) -> Any:
            # 工具层把回调抛的异常记成 unknown；这里再兜一层，异常绝不进生成链路。
            try:
                return text
            except Exception:  # pragma: no cover - 兜底
                return None

        return {
            "query": _query,
            "sources": (
                [
                    {
                        "title": "长期记忆",
                        "detail": text[:600],
                        "source": "memory_companion",
                    }
                ]
                if text
                else []
            ),
        }


    def _why_now(
        self,
        bid: str,
        u: Dict[str, Any],
        category: str,
        reason: str,
        reason_meta: Optional[Dict[str, Any]],
        sent_ts: float,
    ) -> str:
        """这一条为什么这时候发（给主人看的依据）。

        以前日志里只有正文，主人看到的是一句没头没尾的话。这里把「依据」显式记下来：
        是到点的由头、还是念头攒了多久、还是对方提过什么。判断不了就给空串，
        绝不编——它是给人看的，不是给她自己看的。
        """
        bits: List[str] = []
        try:
            urge = _num(u.get("urge", 0.0) or 0.0)
        except (TypeError, ValueError):
            urge = 0.0
        if urge > 0:
            try:
                bits.append(f"念头攒到 {urge:.2f}")
            except (TypeError, ValueError):
                pass
        about = str((reason_meta or {}).get("about") or "").strip()
        if category == "cue" and u.get("cue"):
            bits.append(f"到点的由头：{str(u.get('cue'))[:20]}")
        elif category == "loop" and about:
            bits.append(f"回访：{about[:20]}")
        elif category == "closer":
            bits.append("她上次的主动消息没人接")
        elif category == "promise" and about:
            bits.append(f"兑现她答应过的事：{about[:20]}")
        elif category == "greet":
            mode = str((reason_meta or {}).get("mode") or "")
            kind = {"greet_morning": "早安", "greet_night": "晚安", "greet_midday": "午间招呼"}
            bits.append(f"{kind.get(mode, '问候')}窗口")
        elif category in ("probe", "presence"):
            bits.append("话说到一半断了")
        elif category == "continue":
            bits.append("沿着先前聊过的话题自然发起")
        if not bits and str(reason or "").strip():
            bits.append(str(reason)[:40])
        return "；".join(bits)[:60]

    def _special_care_hour_cap(
        self, bid: str, uid: str, special_care: Optional[bool] = None
    ) -> int:
        """这个人的「一小时最多找 TA 几次」额度；0 = 不是名单用户 / 没开 / 不限。

        `special_care` 由调用方显式传进来时直接用：调用方刚算过一次，既省状态查找，
        也避免生成期间名单被改动导致「查的时候是名单、占的时候不是」的口径漂移。
        """
        if not uid:
            return 0
        try:
            if special_care is None:
                users = (self.state.bot(bid) or {}).get("users", {}) or {}
                u = users.get(uid) or {}
                special_care = SocialEngine._special_care_now(self, uid, u, bid=bid)
            if not special_care:
                return 0
            return max(0, int(getattr(self.cfg, "special_care_hourly_cap", 0) or 0))
        except Exception:
            # 额度读不出来时按「没有这层限制」处理：宁可多发一条，也不要因为
            # 一次状态读取失败让名单用户整小时收不到消息（总闸仍在）。
            return 0

    def _hourly_left(
        self,
        bid: str,
        now: float,
        cap: Optional[int] = None,
        uid: str = "",
        special_care: Optional[bool] = None,
    ) -> int:
        """这个角色（以及这个人）这一小时还能发几条。返回 0 表示已经用完。"""
        if cap is None:
            try:
                cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
            except (TypeError, ValueError):
                cap = 0
        else:
            try:
                cap = int(cap)
            except (TypeError, ValueError):
                cap = 0
        # 裁剪必须**先做**：原来 cap<=0 时提前 return 999999，跳过了唯一的裁剪行，
        # 而 `_hourly_take` 是无条件 append 的 —— 于是把每小时上限关掉（cap=0）
        # 之后这个列表只增不减，长跑进程里就是一条稳定泄漏。
        window = [ts for ts in self._hourly.get(bid, []) if now - ts < 3600.0]
        self._hourly[bid] = window
        left = 999999 if cap <= 0 else max(0, cap - len(window))
        if uid:
            user_cap = SocialEngine._special_care_hour_cap(
                self, bid, uid, special_care=special_care
            )
            if user_cap > 0:
                key = (bid, uid)
                uwin = [
                    ts for ts in self._hourly_user.get(key, []) if now - ts < 3600.0
                ]
                self._hourly_user[key] = uwin
                left = min(left, max(0, user_cap - len(uwin)))
        return left

    def _hourly_take(
        self,
        bid: str,
        now: float,
        uid: str = "",
        special_care: Optional[bool] = None,
    ) -> None:
        # 上限关掉时不记时间戳：记了也没人会去裁剪它（见 `_hourly_left`）。
        try:
            global_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
        except (TypeError, ValueError):
            global_cap = 0
        if global_cap > 0:
            try:
                self._hourly.setdefault(bid, []).append(now)
            except Exception as exc:
                # P3-14：每小时发送配额记账失败会让安全闸失效，至少留痕（罕见，不打节流）。
                logger.debug(f"[autonomous_social] 记录发送配额失败: {exc}")
        if not uid:
            return
        user_cap = SocialEngine._special_care_hour_cap(
            self, bid, uid, special_care=special_care
        )
        if user_cap <= 0:
            return
        try:
            self._hourly_user.setdefault((bid, uid), []).append(now)
        except Exception as exc:
            # 同上：按人窗口记账失败只影响名单额度，不该挡住这次发送。
            logger.debug(f"[autonomous_social] 记录特别关心配额失败: {exc}")

    def _hourly_reserve(
        self, bid: str, uid: str = "", special_care: Optional[bool] = None
    ) -> bool:
        """发送**之前**占掉这一小时的一个名额。返回 False 表示已用满、没有占。

        检查与占位之间没有 await，所以同一角色下的并发发送不会一起挤过这道闸 ——
        原来「生成（秒级 await）→ 发送 → 记账」的顺序下，几个用户会同时通过
        「这一小时还剩几条」的检查，`hourly_sends_cap=12` 实际能发出 14 条。

        名单用户两层都要过：角色总闸 + 按人小闸；两个窗口一起占，退款也必须一起退，
        否则角色窗口会被白白吃掉一格。角色总闸关掉（cap=0）且没有按人额度时直接
        放行，不记账。
        """
        if not uid:
            try:
                if int(getattr(self.cfg, "hourly_sends_cap", 0) or 0) <= 0:
                    return True
            except (TypeError, ValueError):
                return True
        now = self._time()
        if uid:
            left = self._hourly_left(bid, now, uid=uid, special_care=special_care)
        else:
            left = self._hourly_left(bid, now)
        if left <= 0:
            return False
        if uid:
            self._hourly_take(bid, now, uid=uid, special_care=special_care)
        else:
            self._hourly_take(bid, now)
        return True

    def _hourly_refund(
        self, bid: str, uid: str = "", special_care: Optional[bool] = None
    ) -> None:
        """把刚占掉的名额退回去（消息没发出去时）。两层窗口各退最近占的那一条。

        退之前先按一小时窗口裁剪：v1.27.33 只做 pop()，如果列表末尾恰好是几小时前
        的老记录（限额刚被调大、进程连跑很久），退掉的是**别人的**名额，而这次刚占
        的那条还留着——退了个寂寞，还把总闸越退越松。
        只退一边会让另一层继续被占着：连发失败几次就把角色总闸吃光，所以传了 uid
        且该人有按人额度时，按人窗口也要退。
        """
        try:
            now = self._time()
        except Exception:
            now = 0.0
        try:
            global_cap = int(getattr(self.cfg, "hourly_sends_cap", 0) or 0)
        except (TypeError, ValueError):
            global_cap = 0
        if global_cap > 0:
            window = [ts for ts in self._hourly.get(bid, []) if now - ts < 3600.0]
            if window:
                window.pop()
            if window:
                self._hourly[bid] = window
            else:
                self._hourly.pop(bid, None)
        if not uid:
            return
        user_cap = SocialEngine._special_care_hour_cap(
            self, bid, uid, special_care=special_care
        )
        if user_cap <= 0:
            return
        key = (bid, uid)
        uwin = [ts for ts in self._hourly_user.get(key, []) if now - ts < 3600.0]
        if uwin:
            uwin.pop()
        if uwin:
            self._hourly_user[key] = uwin
        else:
            self._hourly_user.pop(key, None)

    def _repair_user_record(self, bid: str, uid: str) -> bool:
        """P2-21：就地修一遍某个 user 记录的字段类型，返回是否修出了变化。

        为什么要有这一步：`record_incoming` 会在这个 dict 上做 `setdefault(...).append`
        和 `int(u.get(...))`，只要有一个字段是错的类型（比如 conversation 被写成字符串、
        message_count 是 "很多"），它就在**这个人的每条消息**上抛同一个异常，而且不修
        自己——表现是这个人从此收不到回复，日志里全是重复的 traceback。

        修法不重复实现 state 的类型表：state 自己有 `_repair_fields(record, defaults)`
        （load 时用同一张表修全库）。这里只在异常路径上调它，正常路径零开销；
        同伴若在 state 里另提供 `repair_user(bid, uid)`，优先用那个。
        """
        try:
            u = self.state.user(bid, uid)
        except Exception:
            return False
        try:
            repair_user = getattr(self.state, "repair_user", None)
            if callable(repair_user):
                return bool(repair_user(bid, uid))
            repair_fields = getattr(self.state, "_repair_fields", None)
            default_user = getattr(self.state, "_default_user", None)
            if callable(repair_fields) and callable(default_user):
                changed = int(repair_fields(u, default_user()) or 0)
                if changed:
                    mark_dirty = getattr(self.state, "mark_dirty", None)
                    if callable(mark_dirty):
                        mark_dirty()
                return bool(changed)
        except Exception as exc:
            if throttle.allow("observe.repair_failed"):
                logger.warning(
                    f"[autonomous_social] 修复用户记录失败（{bid}/{uid}）: {exc}"
                    + throttle.summary("observe.repair_failed")
                )
        return False

    async def _persist_state(self) -> bool:
        """把状态落盘，**写盘丢给工作线程**（v2.1.7）。

        为什么：`state.save()` 把「全量序列化 + 写 tmp + fsync + replace」整套同步
        跑在事件循环上。用户数上千时一次 dumps 就是上百毫秒，机械盘/网络盘上 fsync
        还能再拖几十毫秒——这一下卡住的是整轮心跳里所有人的消息处理，表现是回复变
        慢、心跳周期被拉长。state 侧已有 `save_async()`（序列化仍在本线程，只有写盘
        进 `asyncio.to_thread`），这里统一入口，顺带把「存档失败」挡在业务链路之外：
        消息已经发出去了，不能因为一次写盘异常让上层以为没发、把额度退回去重发。

        兼容：第三方/测试桩的 state 只有同步 `save()` 时退回 `to_thread(save)`；
        两个都没有就静默跳过（记账是尽力而为，不该打断发送）。
        """
        try:
            save_async = getattr(self.state, "save_async", None)
            if callable(save_async):
                return bool(await save_async())
            save = getattr(self.state, "save", None)
            if callable(save):
                await asyncio.to_thread(save)
                return True
        except Exception as exc:
            # 写盘失败每轮都可能发生（磁盘满/权限），限流日志避免刷屏。
            if throttle.allow("engine.persist_failed"):
                logger.warning(
                    f"[autonomous_social] 状态落盘失败（不打断本轮）: {exc}"
                    + throttle.summary("engine.persist_failed")
                )
        return False

    def _min_gap_left(
        self, u: Dict[str, Any], tier: str = "", bid: str = "", now: float = 0.0
    ) -> float:
        """距上一条主动消息多久了。**按关系档位**算，档位越高近得越理所当然。

        以前是所有人一个 `min_gap_minutes`（默认 2 小时），而她常聊的那个人本来就该
        被多找一点——一刀切的结果是：他 7 天只收到 2 条。
        """
        if not tier and bid:
            try:
                tier = self._tier_of(bid, str(u.get("__uid", "")), u, None, now or self._time())[0]
            except Exception:
                tier = anchors.TIER_MID
        if not tier:
            tier = anchors.TIER_MID
        return self._gap_left(u, tier, now or self._time())

    @staticmethod
    def _urge_is_eager(u: Dict[str, Any]) -> bool:
        """念头是否远超门槛（她现在确实很想说这句话）。"""
        try:
            urge = _num(u.get("urge", 0.0) or 0.0)
            gate = _num(u.get("fire_gate") or desire.FIRE_THRESHOLD)
        except (TypeError, ValueError):
            return False
        # 2.0.7 时天花板是 3.0，而门槛 ~2.1 乘 1.45 = 3.045 已经越过它——直接比会
        # 恒假（settle 把 urge 夹到 3.0），「很想说」这个特性从未生效过。
        # 2.0.8 把天花板抬到 4.0 后它才真的会命中：门槛在 2.10~2.85 之间，1.45 倍
        # 就是 3.05~4.13，于是「攒到 3.05 以上」算很想说——按 1.5 小时的 refill，
        # 大约是 4~5 小时没开口的人，正好是「她确实憋了一阵」。天花板 4.0 时门槛
        # 顶到 2.85 那一档 4.13 仍会被夹回 4.0（攒到顶才算），保留 min 是为此。
        eager_line = min(
            desire.URGE_CEILING, max(gate, desire.FIRE_THRESHOLD) * EAGER_URGE_RATIO
        )
        return urge >= eager_line

    def _defer_cue_only(
        self, u: Dict[str, Any], reason_meta: Optional[Dict[str, Any]]
    ) -> None:
        """由头/挂着的这件事这次没说成：只推重试节奏，不动寿命。"""
        category = str((reason_meta or {}).get("category") or "")
        kind = str(((reason_meta or {}).get("anchor") or {}).get("kind") or "")
        if category == "cue" or kind == anchors.KIND_CUE:
            self._defer_anchor(u, "cue")
        elif category == "loop":
            self._defer_anchor(u, "loop")

    def _representative_umo(self, bid: str) -> str:
        """这个角色最近有来往的一个会话来源。用来解析它实际会用的那个 provider。"""
        users = self.state.bot(bid).get("users", {}) or {}
        best, best_ts = "", 0.0
        for u in users.values():
            umo = str(u.get("umo", "") or "")
            if not umo:
                continue
            ts = max(
                _num(u.get("last_seen", 0) or 0),
                _num(u.get("last_sent", 0) or 0),
            )
            if ts > best_ts:
                best, best_ts = umo, ts
        return best

    async def _trigger_precheck(self, bid: str = "") -> Tuple[bool, str]:
        """手动触发的第一道闸：引擎到底在不在正常工作。

        `enabled` 只说明「允许发」，不等于「后台循环活着」：插件刚重载、正在停机、
        或主循环已抛异常退出时，enabled 仍然是 true。原来的触发路径完全没查这些，
        于是「插件已经不在正常工作」的时候，手动触发照样把一整轮状态推着往前走——
        念头结算掉、冷却记上、结果还是发不出去。

        Returns:
            (是否可以触发, 不能触发时给主人看的说明)
        """
        if not self.running:
            return _gate_blocked(self, 
                "engine_not_running",
                "引擎没有在运行（插件刚重载、正在停机，或后台循环已退出），不触发。"
                "在面板里「重载」一次插件即可。",
            )
        if not self.cfg.enabled:
            return _gate_blocked(self, "plugin_disabled", "插件已停用（enabled=false），不触发。")
        backoff = 0.0
        scope = ""
        try:
            # 退避是 per-provider 的，所以要按这个角色实际会用的那一格来问。
            # 不问的话就是「所有人里最长的那个」，A 的 key 坏掉时 B 也触发不了。
            umo = self._representative_umo(bid)
            provider = await self._get_provider(umo) if umo else None
            if provider is not None:
                scope = self.generator._scope_of(provider)
                backoff = float(self.generator.llm_backoff_remaining(scope))
            else:
                # 拿不到 provider 就退一步问「所有人里最长的那个」：宁可多挡一次手动
                # 触发，也不要在明显有模型故障时让人以为触发了却什么都没发出来。
                backoff = float(self.generator.llm_backoff_remaining())
        except Exception:
            backoff = 0.0
        if backoff > 0:
            return _gate_blocked(self, 
                "llm_backoff",
                f"模型正在失败退避中（{scope or '该模型'}，还剩 {int(backoff // 60)} 分钟），"
                "现在触发也生成不出内容。退避结束后会自动恢复；"
                "急用可以先在面板里检查模型配置与 key。",
                left_seconds=round(backoff, 1),
            )
        return True, ""

    def _quiet_trigger_block(self, bid: str = "") -> str:
        """手动触发要真发出去时，安静时段这一道硬闸的说明（空串＝可以发）。

        v2.0.6（issue #3）：心跳在安静时段整轮不挑人（见 try_once），手动触发要是还能
        发，那道闸就只是装饰——凌晨点一下照样把人叫醒。提前拦住并把「想现在看效果
        怎么办」直接写在回执里，比挨个候选人试过去、最后甩一句「候选都试过了」有用。

        **只给真会发消息的 `trigger_once` 用**：`/主动消息预览` 是 dry run（不发送、
        不记账），任何时段都该能用，不能连它一起拦。

        `special_care_ignore_quiet=True` 时不拦：那条路本来就要放行特别关心的人。
        """
        try:
            if SocialEngine._special_care_ignore_quiet_on(self):
                return ""
            _q_now, _q_why = SocialEngine._quiet_state(self, bid, self._time())
        except Exception as exc:
            logger.debug(f"[autonomous_social] 手动触发的安静时段判定失败（放行）: {exc}")
            return ""
        if not _q_now:
            return ""
        return (
            f"{_q_why}，不打扰——手动触发和心跳走的是同一道闸。"
            "想现在看效果：把 quiet_start 与 quiet_end 填成同一个值即可关闭安静时段，"
            "或用 /主动消息预览（只生成不发送，任何时候都能用）。"
        )

    async def preview_once(self, bid: str, uid_filter: str = "") -> str:
        """只生成、不发送：看一眼她此刻想对谁开口、打算说出一句什么。

        全程不开「正在输入」、不消费由头、不记账、不动冷却——就是一次 dry run。
        可选带一个人 ID「主动消息预览 12345」只看那个人。

        `settle_minds` 会**就地**结算念头与冷落（写 urge/interest，settle_pending
        还可能把「被冷落」提前定案），所以预览前把该角色的用户子树深拷一份，
        不管从哪条路退出都原样还原。也不在这里 flush（本来就没有真改动要落盘）。
        """
        ok, why = await self._trigger_precheck(bid)
        if not ok:
            return why
        now = self._time()
        users = self.state.bot(bid).get("users", {})
        if not users:
            return "还没有可预览的用户（都没人私聊过 bot，且历史导入与播种名单都是空的）。"

        # dry run：保存用户子树，结束后还原——预览不该改变任何人的念头/兴趣/冷落。
        #
        # 还原必须**逐人就地写回**，不能把整棵 `users` 换掉：`_preview_run` 里有 LLM
        # 调用（秒级 await），这期间真实心跳与 `observe` 完全可能给**别人**记了账
        # （last_sent、proactive_log、conversation、last_seen）。整树替换会把这些
        # 真实改动一起抹掉 —— 而它们已经记进内存、还没落盘，抹掉就永久丢了。
        users_snapshot = copy.deepcopy(users)
        try:
            return await self._preview_run(bid, now, uid_filter)
        finally:
            live = self.state.bot(bid).get("users")
            if isinstance(live, dict):
                for uid, snap in users_snapshot.items():
                    cur = live.get(uid)
                    # 预览没动过这个人（dict 完全相等）就一个字都不碰：`_preview_run`
                    # 里的 `settle_minds` 会遍历**所有**用户，逐人还原会把并发进来
                    # 的真实记账一起抹掉。只有真被改过的那几个人才需要还原。
                    if not isinstance(cur, dict) or cur == snap:
                        continue
                    # **逐字段就地还原，不换 dict**：`live[uid] = snap` 会把 live 树里
                    # 那个 dict 换成快照副本，而并发 `_speak_inner` 手里还攥着旧引用
                    # （它在锁外跑两次 LLM），后续所有 per-user 记账会写进一个已经不在
                    # 树里的 dict，然后被 GC —— 用户收到了消息，一半记账在盘上、一半蒸发。
                    cur.clear()
                    cur.update(snap)

    async def _preview_run(self, bid: str, now: float, uid_filter: str) -> str:
        """（预览实现，无副作用）拼上下文、调模型拿一句，不发送不改状态。"""
        core_root = SocialEngine._read_core_root(self)
        bot_state = SocialEngine._body_state(self, bid, core_root)
        if bot_state:
            self._remember_clock(bid, bot_state)
            SocialEngine._remember_night(self, bid, bot_state)

        ranked = self.settle_minds(
            bid, now, self._moment_of(bid, now), core_root, bot_state, min_urge=0.0
        )
        if not ranked:
            return "没有可预览的用户（都没有会话来源，或都还在刚聊完的窗口里）。"
        ordered = sorted(ranked, key=lambda x: x[2], reverse=True)
        target = str(uid_filter or "").strip()
        if target:
            filtered = [row for row in ordered if str(row[0]) == target]
            if not filtered:
                # C1：说清「现在为什么发不出去」——把这个人单独过一遍闸门。
                try:
                    why = self._why_not_sending(bid, target, now, preview=True)
                except Exception:
                    why = ""
                if why:
                    _chain = SocialEngine._outreach_chain_text(
                        self, bid, target, now, why, preview=True
                    )
                    return f"{target} 此刻不会收到主动消息：{why}\n\n{_chain}"
                return f"名单里没有 {target}，或 TA 还没有可用的会话来源。"
            ordered = filtered

        # v3.1.1：预览必须与真实一轮同口径。真实一轮在定向池命中时只从池里挑人，
        # 普通榜不补发；预览若还按念头降序取第一个人，就会出现「预览说是 4.00 的
        # 别人、真发时却是被指定的那一位」这种两套结果（同类毛病见 3.0.9 那句预览
        # 「念头 4.00——只生成、没有发送」）。这里只做候选范围收敛，不投递。
        _pool_uids: List[str] = []
        try:
            _dhits, _ = SocialEngine._directed_pool(self, bid, now)
        except Exception:
            _dhits = []
        if _dhits:
            _pool_uids = [h[0] for h in _dhits]
            ordered = [row for row in ordered if str(row[0]) in _pool_uids]
        tried: List[str] = []
        for uid, u, urge in ordered[:TRIGGER_CANDIDATE_LIMIT]:
            if history_ingest.umo_kind(str(u.get("umo", "") or "")) == "group":
                continue
            # 与 trigger_once 同一道「正在热聊」过滤：刚聊过的人真实不会开口，
            # 预览也不该拿它当样例。
            seen_gap = now - _num(u.get("last_seen", 0) or 0)
            if seen_gap < HOT_CHAT_THRESHOLD:
                tried.append(f"{uid}：刚聊过，现在不会开口")
                continue
            try:
                text = await self._preview_one(bid, uid, u, urge, now, core_root)
            except Exception as e:
                tried.append(f"{uid} 出错：{e}")
                continue
            if text:
                _pool_note = (
                    "，定向池指定" if _pool_uids and str(uid) in _pool_uids else ""
                )
                head = (
                    f"[预览] {uid}（念头 {urge:.2f}{_pool_note}）"
                    "——只生成、没有发送："
                )
                tail = f"\n\n（前面 {len(tried)} 位没生成出来，才轮到 TA）" if tried else ""
                return head + "\n" + text + tail
            tried.append(f"{uid}：这次没生成出内容")
        return "候选都试过了，没生成出内容：" + "；".join(tried)

    def _outreach_chain_text(
        self, bid: str, uid: str, now: float, why: str = "", *, preview: bool = False
    ) -> str:
        """v3.0.8：把「找谁、谁在找、按哪条规矩、上一次怎么被拦」一次说清。

        用户的原话是「没有这些，我还是会觉得插件又没管」。所以这里不复述整个
        面板，只把这一次主动联系的关键事实按顺序列出来：角色 → 目标 → 权限矩阵
        → 两道间隔 → 上一轮重写/保留 → 当前结论。只读，不改任何状态。
        """
        _u: Optional[Dict[str, Any]] = None
        try:
            _u = self.state.find_user(bid, uid)
        except Exception:
            _u = None
        if not isinstance(_u, dict):
            _u = {}
        _pid = ""
        try:
            _pid = SocialEngine._record_persona(self, bid, uid, _u)
        except Exception:
            _pid = ""
        _inst = ""
        try:
            _inst = identity.session_instance(_u.get("umo")) or SocialEngine._account_platform(
                self, bid
            )
        except Exception:
            _inst = ""
        _lines = ["【主动链路】"]
        _role = _pid or bid or "（未知角色）"
        _lines.append(f"- 角色：{_role}" + (f"（实例 {_inst}）" if _inst else ""))
        _plat = ""
        try:
            _plat = SocialEngine._account_platform(self, bid)
        except Exception:
            _plat = ""
        _lines.append(f"- 目标：{uid}" + (f"（{_plat}）" if _plat else ""))
        try:
            _policy = identity.describe_care_policy_for(
                getattr(self.cfg, "care_policy", None),
                bid=str(bid or ""), uid=str(uid or ""),
                persona_id=_pid, instance=_inst,
            )
        except Exception as exc:
            _policy = (f"（权限矩阵读不出来：{type(exc).__name__}）",)
        for _i, _row in enumerate(_policy or ()):
            _lines.append(("- 权限矩阵：" if _i == 0 else "  ") + str(_row))
        _gap1 = int(getattr(self.cfg, "private_proactive_gap_seconds", 0) or 0)
        _gap2 = int(getattr(self.cfg, "private_same_target_gap_seconds", 0) or 0)
        _lines.append(
            f"- 间隔：这个角色自己的节奏 {_gap1} 秒（0=关；旧键 "
            f"global_proactive_gap_seconds 的值已沿用，现在只表示这个角色自己两次"
            f"私聊主动的最小间隔，不再压住其他角色）；"
            f"不同角色找同一个人 {_gap2} 秒（0=关）"
        )
        _lines.append(
            "- 权限矩阵是一票否决：special_care_targets 只决定「想找谁」，"
            "改不了 reply_only / blocked / quiet 的判定；这三档都不影响被 @ 和普通回复"
        )
        _rem = {}
        try:
            _rem = self.state.last_remedy(_u) or {}
        except Exception:
            _rem = {}
        _run_rec = {}
        try:
            _run_rec = (self._m.get("remedy_by_user") or {}).get(f"{bid}:{uid}") or {}
        except Exception:
            _run_rec = {}
        _run_tries = 0
        try:
            _run_tries = int(_run_rec.get("attempts", 0) or 0) if isinstance(_run_rec, dict) else 0
        except (TypeError, ValueError):
            _run_tries = 0
        if _run_tries:
            _lines.append(
                f"- 本轮被拦后重写：{_run_tries} 次"
                f"（最后一次原因 {(_run_rec.get('code') if isinstance(_run_rec, dict) else '') or '?'}）"
            )
        elif isinstance(_rem, dict) and _rem.get("attempts"):
            _lines.append(
                f"- 本轮被拦后重写：没有（上一轮重写过 "
                f"{int(_rem.get('attempts') or 0)} 次，原因 {_rem.get('code') or '?'}）"
            )
        else:
            _lines.append("- 本轮被拦后重写：没有（第一版就过了，或者没走到重写那一步）")
        _hold = {}
        try:
            _hold = self.state.infra_hold(_u) or {}
        except Exception:
            _hold = {}
        _held_total = 0
        try:
            _seen_uids = set()
            for _hb, _hp, _hu, _hr in self.state.iter_users(bid=bid):
                _key = str(_hu or "")
                if not _key or _key in _seen_uids:
                    continue
                _seen_uids.add(_key)
                if isinstance(_hr, dict) and self.state.infra_hold(_hr):
                    _held_total += 1
        except Exception as exc:
            logger.debug(f"[autonomous_social] 统计基础设施保留失败: {exc}")
            _held_total = 0
        _lines.append(f"- 基础设施保留：{_held_total} 个候选")
        _held_this = isinstance(_hold, dict) and bool(_hold.get("code"))
        if _held_this:
            _raw_detail = str(_hold.get("detail") or "")
            _detail = SocialEngine._squash(_raw_detail)
            # note_infra_hold 存盘时就截到 160 字，到这里已经无法知道是不是被切过；
            # 长度到顶就补一个省略号，不装作这就是原文。
            if len(_raw_detail) >= 160:
                _detail = _detail.rstrip("…") + "…"
            _lines.append(f"- 就是这条：{_hold.get('code')}（{_detail}）")
            _lines.append("- 下一轮优先补：是（这条排在候选最前面）")
        else:
            _lines.append("- 下一轮优先补：否（这一轮没有基础设施失败留下的候选）")
        try:
            _rank_line = SocialEngine._pick_rank_text(self, bid, uid, now)
        except Exception:
            _rank_line = ""
        _pool_lines: List[str] = []
        _pool_hit_me = False
        try:
            _phits, _pnotes = SocialEngine._directed_pool(self, bid, now)
            _pool_hit_me = str(uid or "") in {h[0] for h in _phits}
            _pool_lines = SocialEngine._directed_pool_lines(
                self, bid, str(uid or ""), now, hits=_phits, notes=_pnotes
            )
        except Exception as _pool_exc:
            _pool_lines = [
                f"- 定向池：读不出来（{type(_pool_exc).__name__}）"
            ]
        if _rank_line and _pool_hit_me:
            # 她已经由定向池指定，普通榜顺序不再是「为什么没选她」的理由。
            # 两句话挨着摆会自相矛盾（3.0.9 预览那句「念头 4.00——只生成、
            # 没有发送」就是同一类毛病），这里只留排名、去掉判决。
            if "；为什么没选她：" in _rank_line:
                _rank_line = _rank_line.split("；为什么没选她：", 1)[0] + (
                    "（这一轮由定向池指定，不看这个顺序）"
                )
        if _rank_line:
            _lines.append(_rank_line)
        for _pool_line in _pool_lines:
            _lines.append(_pool_line)
        _conclusion = why or (
            "预览只读，本轮只生成、不投递；规则闸未发现拦截"
            if preview
            else "规则闸未发现拦截"
        )
        if _held_this and (not why or why.startswith("上一轮不是她的判断")):
            _conclusion = (
                "上一轮不是她的判断，原因见上面的「就是这条」；"
                "由头已经留着，这一轮排在候选最前面"
            )
        _lines.append(f"- 当前结论：{_conclusion}")
        return "\n".join(_lines)

    @staticmethod
    def _squash(text: Any, limit: int = 160) -> str:
        """把一段原因压成一行：去换行、去多余空格，超长只在结尾加省略号。

        v3.0.9：以前这里写 detail[:60]，中文常被截在句子中间（「…本轮未）」），
        看着像插件自己说话说一半。宁可给长一点，也不要给半句。
        """
        out = " ".join(str(text or "").split())
        if len(out) > limit:
            out = out[:limit].rstrip() + "…"
        return out

    @staticmethod
    def _fire_gate_for(u: Optional[Dict[str, Any]]) -> float:
        """v3.1.0：这个人此刻真正生效的发出门槛，与发送判定同源。

        只有一个来源：desire.effective_gate(user, cap)，cap 就是 settle_minds
        用的 desire.URGE_CEILING。以前文案里手写 FIRE_THRESHOLD(2.10)，而每人
        门槛在 2.10–2.85 抖动、还会按 no_reply_streak 抬高，于是「现在 4.00，
        要到 2.10」这种自相矛盾的话就出现了。
        """
        try:
            return float(desire.effective_gate(u or {}, desire.URGE_CEILING))
        except Exception:  # pragma: no cover - 记录坏掉时退回基础门槛
            return float(desire.FIRE_THRESHOLD)

    def _why_not_sending(
        self, bid: str, uid: str, now: float, *, preview: bool = False
    ) -> str:
        """C1：这个人此刻为什么发不出去——把各道闸门的理由串起来。

        预览时用来回答「我明明设了，为什么不发」。取不到就返回空串。

        **只读**：这里绝不能走 `state.user(bid, uid)`——那个访问器在记录不存在时
        会新建一条，而 `/主动消息预览` 允许带一个任意用户 ID（打错字、复制错了、
        或干脆查一个从没聊过的人）。原来拿它来查「为什么发不出去」，于是每查一个
        不存在的 ID，state.json 里就永久多出一条空壳用户：状态页的「候选用户」
        多一个、清理与遍历多一个，而它永远发不出任何东西。预览是只读动作，
        查询本身不该改变被查对象。同理 `is_send_blocked` 也走 `state.user()`，
        这里直接从记录里读那个字段。
        """
        # v3.0.0：先走 state.find_user（只查不建，能穿过实例桶与人格共享表），
        # 拿不到再退回旧版扁平表——否则升级后预览一律说「名单里没有这个人」。
        u = None
        find_user = getattr(self.state, "find_user", None)
        if callable(find_user):
            try:
                u = find_user(bid, uid)
            except Exception:
                u = None
        if not isinstance(u, dict):
            try:
                bots = self.state.data.get("bots")
                bot = bots.get(bid) if isinstance(bots, dict) else None
                users = bot.get("users") if isinstance(bot, dict) else None
                u = users.get(uid) if isinstance(users, dict) else None
            except Exception:
                return ""
        if not isinstance(u, dict):
            # 不在名单里 ≠ 被闸门挡住：这是「根本没这个人」，说清楚比说「发不出去」有用
            return "名单里没有这个人（TA 没私聊过 bot，历史导入与播种名单里也没有）"
        if not u.get("umo"):
            return "还没有可用的会话来源（TA 没私聊过 bot）"
        # v3.0.8：上一轮是基础设施失败（模型不可用/超时），不是她的判断，也不是
        # 这条由头的问题。先说清这个，再说「这一轮会优先补」。
        try:
            _hold = self.state.infra_hold(u) or {}
        except Exception:
            _hold = {}
        if isinstance(_hold, dict) and _hold.get("code"):
            return (
                f"上一轮不是她的判断：{_hold.get('code')}"
                f"（{self._squash(_hold.get('detail'))}）；已经保留由头，"
                "这一轮排在候选最前面优先补"
            )
        try:
            if float(u.get("send_blocked_until", 0) or 0) > now:
                return "发送隔离中（之前发给 TA 失败过）"
        except (TypeError, ValueError):
            pass
        try:
            why = self.gate_reason(bid, uid, u, now)
        except Exception:
            why = ""
        if why:
            return why
        try:
            urge = _num(u.get("urge", 0.0) or 0.0)
        except (TypeError, ValueError):
            urge = 0.0
        # v3.1.0：这里原来写死「闸门都过了，只是念头还没攒够（…要到 2.10）」，
        # 从不比较念头与门槛，也不看每人真实的 fire_gate。预览会列到门槛以上的
        # 人（min_urge=0.0），于是出现「念头 4.00 …还没攒够（要到 2.10）」。
        gate = SocialEngine._fire_gate_for(u)
        if urge >= gate:
            if preview:
                return (
                    f"闸门都过了，念头也够（现在 {urge:.2f}，这个人的门槛 {gate:.2f}）；"
                    "本轮是预览，只生成、不投递"
                )
            # 非预览走到这里：规则闸这一路没拦住，但候选没被选中（额度/本轮次数/
            # 心流等别的环节）。不能说「马上要发」，只陈述没有拦截。
            return f"规则闸未发现拦截（现在 {urge:.2f}，这个人的门槛 {gate:.2f}）"
        return (
            f"念头还没到（现在 {urge:.2f}，这个人的门槛 {gate:.2f}，"
            "含被冷落抬高的部分）"
        )

    def _intimacy_pick(
        self,
        bid: str,
        now: float,
        body: Optional[Dict[str, Any]],
        core_root: Optional[Dict[str, Any]],
    ) -> List[Tuple[str, Dict[str, Any]]]:
        """「想要了」通道：只对**真的做过色色**、且此刻**欲望涨上来**的人，主动问一句可不可以。

        「做过色色」是硬门槛（ccb_done_count>0）——填 ID 不够，好感高也不够；
        「欲望涨上来」是当下状态——有过亲密史也不免检，否则一旦有过就变成一直触发。
        """
        out: List[Tuple[str, Dict[str, Any]]] = []
        for uid, u in self.state.bot(bid).get("users", {}).items():
            if not u.get("umo") or self.state.is_send_blocked(bid, uid, now):
                continue
            _sc_here = SocialEngine._special_care_now(self, uid, u, bid=bid)
            # P2-01：亲密通道的睡眠/安静豁免同样受开关约束。
            _waive_quiet = _sc_here and SocialEngine._special_care_ignore_quiet_on(self)
            if not _waive_quiet and _body_asleep(body):
                continue
            if not _waive_quiet and SocialEngine._quiet_at(self, bid, now):
                continue
            try:
                if sleep_signal(u, now):
                    continue
            except Exception:
                pass
            try:
                if self.gate_reason(bid, uid, u, now, body):
                    continue
            except Exception as e:
                # 闸门自己出错时**绝不能当「过了」**：原来这里 `except: pass`，
                # 等于一个坏字段就让「想要了」这条通道整体绕过闸门。
                # 宁可这个人这一轮不选，也不能绕过。
                if throttle.allow(f"intimacy.gate.{bid}"):
                    logger.warning(
                        f"[autonomous_social][{bid}] {uid} 的闸门判断出错，"
                        f"跳过这个人（不绕过闸门）：{e}"
                        + throttle.summary(f"intimacy.gate.{bid}")
                    )
                continue
            snap = None
            try:
                snap = SocialEngine._core_snapshot(self, bid, uid, root=core_root) if core_root else None
            except Exception:
                snap = None
            if not isinstance(snap, dict):
                continue
            try:
                aff = _num(snap.get("affection") or 0.0)
            except (TypeError, ValueError):
                aff = 0.0
            if aff < float(getattr(self.cfg, "intimacy_affection_min", 70) or 70):
                continue
            mood = snap.get("mood") if isinstance(snap.get("mood"), dict) else {}
            try:
                lib = _num(mood.get("libido", 0.0) or 0.0)
                # 同 gate_reason 的 `base_aggression`：基线常常就是 0（她从没什么欲望），
                # `base_libido or lib` 会把 0 当缺失、base 变成当前值，「欲望涨上来」这道
                # 硬门槛于是永不成立——整条「想要了」通道形同不存在。
                raw_base = mood.get("base_libido")
                base_lib = lib if raw_base is None or raw_base == "" else _num(raw_base, lib)
            except (TypeError, ValueError):
                lib = base_lib = 0.0
            try:
                done = _num(snap.get("ccb_done_count") or 0.0)
            except (TypeError, ValueError):
                done = 0.0
            if done <= 0:
                continue
            rise = float(getattr(self.cfg, "intimacy_libido_rise", 6.0) or 6.0)
            if (lib - base_lib) < rise:
                continue
            try:
                last = _num(u.get("intimacy_asked_at", 0.0) or 0.0)
            except (TypeError, ValueError):
                last = 0.0
            cool = float(getattr(self.cfg, "intimacy_cooldown_hours", 48) or 48) * 3600.0
            if last > 0 and now - last < cool:
                continue
            # v1.28.11：把 Core 算好的「她这会儿想不想」带进生成侧（没有就空）。
            # 复制一份再挂 _want_line，绝不往 state.json 里写生成侧字段。
            want_line = ""
            try:
                want_line = self._ccb_want_line(bid, uid)
            except Exception:
                want_line = ""
            if want_line:
                u = dict(u)
                u["_want_line"] = want_line
            out.append((uid, u))
        return out

    async def _preview_one(
        self, bid: str, uid: str, u: Dict[str, Any], urge: float, now: float,
        core_root: Optional[Dict],
    ) -> str:
        """（预览实现）拼出与真实发送同一份上下文与由头，只调模型拿文本，不发送。

        u 传的是 settle_minds 返回的副本，但拼上下文要读最新那份，所以进锁后重新取。
        """
        async with self._user_lock(bid, uid):
            u = self.state.user(bid, uid)
            umo = str(u.get("umo", "") or "")
            if not umo:
                return ""
            # v3.0.5：预览结尾附证据卡清单。只读：不发送、不写记忆、不记账。
            def _finish(text: str) -> str:
                tail = SocialEngine._preview_cards_text(self, bid, uid, at=now)
                try:
                    chain = SocialEngine._outreach_chain_text(
                        self,
                        bid,
                        uid,
                        now,
                        SocialEngine._why_not_sending(self, bid, uid, now, preview=True),
                        preview=True,
                    )
                except Exception as exc:
                    chain = f"【主动链路】读不出来：{type(exc).__name__}"
                body = "\n\n".join([x for x in (text, tail, chain) if x])
                return body

            tier, aff, warmth = self._tier_of(bid, uid, u, core_root, now)
            user_core = None
            core_context = ""
            try:
                if core_root:
                    user_core = SocialEngine._core_snapshot(self, bid, uid, root=core_root)
            except Exception as e:
                self.log(f"预览加载用户 {uid} Core 快照失败: {e}")
            u_copy = dict(u)
            affection = user_core.get("affection") if user_core else None
            if affection is None:
                try:
                    msgs = int(_num(u.get("message_count", 0) or 0))
                except (TypeError, ValueError):
                    msgs = 0
                blended = (
                    AFFECTION_INTEREST_WEIGHT * _num(u.get("interest", 0.35) or 0.35)
                    + AFFECTION_FAMILIAR_WEIGHT * desire.familiarity(msgs)
                )
                affection = round(blended * 100, 1)
            u_copy["_affection"] = affection
            u_copy["_tier"] = tier
            u_copy["_tier_note"] = anchors.tier_note(tier, aff, warmth)
            u_copy["_proactive_growth_context"] = True
            u_copy["_last_interaction"] = user_core.get("last_interaction") if user_core else None
            if user_core:
                u_copy["_nickname"] = str(user_core.get("nickname") or "")
                u_copy["_said"] = list(user_core.get("said") or [])
                u_copy["_mood_tag"] = str(user_core.get("mood_tag") or "")
                u_copy["_attention"] = user_core.get("attention")
            # 预览必须和真实发送走同一份上下文（门面 brief 也接在这里），
            # 否则预览看到的名字/好感与真发时不一致，等于白预览。
            # 与 `_speak_inner` 同一原因显式走类调用：预览路径同样会被只挂了少数
            # 依赖的轻量引擎桩调用（没有 `_core_brief` / `_core_facade`）。
            brief = SocialEngine._core_brief(
                self, bid, uid, user_name=_brief_text(u.get("name"))
            )
            SocialEngine._apply_core_brief(
                u_copy, brief, user_core, u, cfg=getattr(self, "cfg", None), uid=uid
            )
            # P2-13：预览必须与真实发送看到同一份背景状态（brief 派生行也在内）。

            session_history = await self._load_session_history(umo)
            u_copy["conversation"] = self._generation_conversation(u, session_history)
            recent_pro = self.state.recent_proactive(bid, uid, now)
            u_copy["_recent_proactive"] = [
                str(e.get("text", "") or "").strip()
                for e in recent_pro
                if str(e.get("text", "") or "").strip()
            ]
            # 预览路径同样要告诉模型「上一条主动消息没人接」（见 _speak_inner 处长注释）。
            u_copy["_proactive_unanswered"] = bool(
                _num(u.get("last_proactive_sent", 0) or 0) > 0
                and not u.get("last_proactive_replied", True)
            )
            u_copy["_proactive_unanswered_hours"] = (
                round(max(0.0, now - _num(u.get("last_proactive_sent", 0) or 0)) / 3600.0, 1)
                if u_copy["_proactive_unanswered"]
                else 0.0
            )
            reason, reason_meta = generate_reason(
                u_copy,
                now,
                self._moment_of(bid, now).hour,
                intent_layer=self.cfg.intent_layer,
            )
            try:
                _persona_name, persona_prompt = await self._persona(umo, bid)
            except Exception as e:
                self.log(f"预览解析人格失败: {e}")
                persona_prompt = ""
            mind = self._mind(bid, u, now, urge)
            memory_note = await SocialEngine._fetch_memory_note(self, bid, umo, uid, query=reason)
            decision = None
            if self.cfg.llm_gate:
                try:
                    decision = await self.generator.decide(
                        umo, u_copy, core_context, reason, reason_meta, persona_prompt, mind,
                        at=now, clock_offset=self._clock_offset_for(bid), memory_note=memory_note,
                    )
                except Exception as e:
                    self.log(f"预览判断该不该说时出错: {e}")
                if decision is not None and not decision.send:
                    return _finish(f"（她想了想，觉得现在不该开口：{decision.why_not}）")
            if decision is not None and decision.parts:
                return _finish(str(decision.parts[0]))
            try:
                parts = await self.generator.generate(
                    umo, u_copy, core_context, reason, reason_meta, persona_prompt, mind,
                    at=now, clock_offset=self._clock_offset_for(bid), memory_note=memory_note,
                )
            except Exception as e:
                self.log(f"预览生成消息出错: {e}")
                parts = None
            if not parts:
                return _finish(self._preview_failure_text())
            return _finish(str(parts[0]))

    def _preview_cards_text(self, bid: str, uid: str, *, at: float) -> str:
        """v3.0.5：列出这一轮真正能用的证据卡，以及因过期被丢掉的。

        以前预览只给一段正文，用户分不清「说得空」是因为手里没材料，还是材料
        拿到了却被判过期。清单直接报出来；只读，不发送、不写记忆、不记账。
        """
        dropped: List[Dict[str, Any]] = []
        background: List[Dict[str, Any]] = []
        try:
            cards = SocialEngine._collect_cards(
                self, bid, uid, at=at, limit=5, dropped=dropped, background=background
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 预览取证据卡失败: {exc}")
            cards, dropped, background = [], [], []
        # v3.0.6：_collect_cards 把背景卡接在 live 后面，这里分成两段念：
        # 能当证据的、只能顺话头的。
        live = [
            c for c in cards if not (isinstance(c, dict) and c.get("background"))
        ]
        lines: List[str] = ["【本次可用证据卡】"]
        if not live:
            lines.append(
                "· 手里没有未过期的卡：这条只能靠人设与对话上下文开口"
                "（不算错，但容易空泛）"
            )
        for card in live:
            label = str(card.get("title") or "").strip() or str(
                card.get("detail") or ""
            ).strip()
            label = label[:48] or "（无正文）"
            kind = str(card.get("kind") or "")
            source = str(card.get("source") or "")
            tail = f"[{kind}/{source}]" if kind or source else ""
            exp = _num(card.get("expires_at", 0) or 0)
            if exp:
                try:
                    tail += f" 有效至 {self._moment_of(bid, exp).strftime('%m-%d %H:%M')}"
                except Exception:
                    pass
            lines.append(f"· {label}　{tail}".rstrip())
        conv = sum(1 for c in live if str(c.get("kind") or "") == "conversation")
        if conv:
            lines.append(
                f"· 其中 {conv} 张是你们最近说过的原话"
                "（只取最近一段，6 小时后不再当证据）"
            )
        if background:
            lines.append(
                f"【已过期但还能当背景 {len(background)} 张"
                "（只说顺话头，不算证据、不拿来核事实）】"
            )
            for card in background[:5]:
                label = str(card.get("title") or "").strip() or str(
                    card.get("detail") or ""
                ).strip()
                label = label[:40] or "（无正文）"
                exp = _num(card.get("expired_at", 0) or card.get("expires_at", 0) or 0)
                when = ""
                if exp:
                    try:
                        when = "，" + self._moment_of(bid, exp).strftime("%m-%d %H:%M") + " 过期"
                    except Exception:
                        when = ""
                lines.append(f"· {label}（{card.get('source') or '未知来源'}{when}）")
        if dropped:
            lines.append(f"【过期太久已丢弃 {len(dropped)} 张（不会拿它当证据）】")
            for row in dropped[:5]:
                label = str(row.get("title") or "")[:40] or "（无标题）"
                exp = _num(row.get("expires_at", 0) or 0)
                when = "已过期"
                if exp:
                    try:
                        when = self._moment_of(bid, exp).strftime("%m-%d %H:%M") + " 就过期了"
                    except Exception:
                        pass
                lines.append(f"· {label}（{row.get('source') or '未知来源'}，{when}）")
        lines.append("（只读：预览不发送、不写回记忆）")
        return "\n".join(lines)

    def _preview_failure_text(self) -> str:
        """v3.0.2：预览没生成出正文时，把真实现场说出来。

        以前这里直接 return ""，主人只看到「预览：」后面空着，分不清是模型
        不想说、被长度上限硬拒、还是通道全熔断了。generator 每条生成路径都会
        写 generation_issue（stage / code / detail，例如 part_too_long 带
        第几段、实际字数、上限字数），直接拿来用，不另猜一份。
        """
        issue = None
        try:
            fn = getattr(self.generator, "generation_issue", None)
            if callable(fn):
                issue = fn()
        except Exception as exc:
            logger.debug(f"[autonomous_social] 取生成诊断失败: {exc}")
        if not isinstance(issue, dict) or not issue:
            return (
                "（预览没生成出正文：模型这次没给可用文本，也没有留下失败码，"
                "详细原因看日志）"
            )
        detail = str(issue.get("detail") or "").strip() or "原因未记录"
        code = str(issue.get("code") or "").strip()
        stage = str(issue.get("stage") or "").strip()
        where = {"output": "输出被本地规则拒掉", "provider": "模型通道"}.get(stage, "")
        tail = "｜".join(x for x in (where, f"码 {code}" if code else "") if x)
        return f"（预览没生成出正文：{detail}" + (f"｜{tail}" if tail else "") + "）"

    async def trigger_once(self, bid: str) -> str:
        """手动触发一次主动联系：绕过念头是否攒满，直接挑最想说的人说一句。

        仍然避开「对方正在热聊」的情况 —— 主人要看效果，不代表可以去打扰正在聊天的人。

        Args:
            bid: 发起命令的 bot ID

        Returns:
            结果描述文本（供命令回显）
        """
        ok, why = await self._trigger_precheck(bid)
        if not ok:
            return why

        now = self._time()
        # 连点限频：一次触发最多 3 个候选、每个要跑两轮 LLM，连点会把这些调用成倍放大，
        # 而且看到的还是**同一批候选人**（念头不会因为你多点几下就攒满）。
        # 用 getattr 容错：这是节流而不是正确性要求，对象上没有这个属性时就不限频。
        last_trigger = getattr(self, "_last_trigger_at", None)
        if last_trigger is not None:
            since = now - last_trigger
            if 0 <= since < TRIGGER_MIN_INTERVAL_SECONDS:
                return (
                    f"刚触发过，{int(TRIGGER_MIN_INTERVAL_SECONDS - since)} 秒后再试"
                    "（连点只会把同一批候选人的生成重复一遍）"
                )
        # P3-10：限频时间戳不能在这里写——下面还有「没有可联系用户」「安静时段」
        # 两个早退，那两次根本没发消息，却会烧掉一次限频额度（见函数后半段的赋值）。
        if now - self._last_flush > FLUSH_INTERVAL_SECONDS:
            self.state.flush()
            self._last_flush = now

        users = self.state.bot(bid).get("users", {})
        if not users:
            return (
                "还没有可联系的用户（都没人私聊过 bot，且历史导入与播种名单都是空的）。"
                "可先和 bot 说句话，或在配置里打开 history_ingest / 填 seed_users。"
            )
        # v2.0.6（issue #3）：安静时段对「手动触发」同样成立——这里是真正会发消息的那条路。
        _quiet_block = SocialEngine._quiet_trigger_block(self, bid)
        if _quiet_block:
            return _quiet_block
        # P3-10：限频时间戳要等所有「这次根本不会发」的早退都过了再记。
        # 原来在查 users / 安静时段之前就写，用户在安静时段里点一下、或还没有
        # 可联系用户时点一下，都会被算作「刚触发过」，接下来 3 分钟真能发时反而
        # 被自己的限频挡住——限频是防连点，不该惩罚没发出去的那一次。
        self._last_trigger_at = now

        core_root = SocialEngine._read_core_root(self)
        bot_state = SocialEngine._body_state(self, bid, core_root)
        if bot_state:
            self._remember_clock(bid, bot_state)
            SocialEngine._remember_night(self, bid, bot_state)

        # min_urge=0：不管攒没攒满都列出来，手动触发挑念头最高的那个
        ranked = self.settle_minds(
            bid, now, self._moment_of(bid, now), core_root, bot_state, min_urge=0.0
        )
        if not ranked:
            return "没有可联系的用户（都没有会话来源，或都还在刚聊完的窗口里）。"

        # 回退：按念头从高到低挨个试，第一个发不出去就换下一个。
        # 手动触发的目的是「看一眼效果」，模型挂一次、平台抖一下就直接把失败
        # 原样甩回给主人，等于白点一次；换个人往往就成了。
        ordered = sorted(ranked, key=lambda x: x[2], reverse=True)
        tried: List[str] = []
        for uid, u, urge in ordered[:TRIGGER_CANDIDATE_LIMIT]:
            seen_gap = now - _num(u.get("last_seen", 0) or 0)
            if seen_gap < HOT_CHAT_THRESHOLD:
                tried.append(
                    f"{uid} 正在热聊（{int(seen_gap / 60)} 分钟前还在说话），跳过"
                )
                continue
            try:
                # 取 per-(bot,uid) 锁：手动触发与并发心跳可能同时挑中同一个人，
                # 两边都过 gap/pending 检查就会各发一条（也绕过 observe 的互斥）。
                # 手动触发本身有 20 秒限频（TRIGGER_MIN_INTERVAL_SECONDS），锁内跑一次 LLM 可以接受。
                async with self._user_lock(bid, uid):
                    u = self.state.user(bid, uid)
                    sent, note = await self._speak(
                        bid, uid, u, urge, now, allow_veto=False
                    )
            except Exception as e:
                # 单个人失败不该让整次触发报废：记一笔，继续试下一个
                self.log(f"手动触发 {uid} 异常：{e}")
                tried.append(f"{uid} 出错：{e}")
                continue
            if sent:
                self.log(f"手动触发 {uid}：{note}")
                if tried:
                    return note + f"（前面 {len(tried)} 位没轮到，才轮到 TA）"
                return note
            tried.append(f"{uid}：{note}")
        return "候选都试过了，没发出去：" + "；".join(tried)

    async def _send_message(self, target: str, text: str) -> None:
        """发送消息，兼容多种 API。

        Args:
            target: 目标（统一消息来源）
            text: 消息文本

        Raises:
            _SendFailed: 发送失败。unknown=True 表示投递结果未知，不能再发一遍
        """
        if not target:
            raise _SendFailed("unified_msg_origin 为空，无法发送主动消息")
        # v2.1.2：明显不合法的 umo 不往外发。AstrBot 会在解析 session 时抛
        # 「不合法的 session 字符串」，那条日志看不出是谁、也修不了，白白烧掉一次生成。
        _why_bad_umo = _bad_umo(target)
        if _why_bad_umo:
            raise _SendFailed(f"这条会话地址不合法，跳过：{_why_bad_umo}")

        # V8 / P2-03 纵深防御：**底层入口自己也查一次按人发送失败冷却**。
        # 上层 `_speak_inner`、连发补发都已查过，但冷却这道闸要开在真正发送之前，
        # 这样未来任何新调用方都无法绕过它；按 umo 找不到这个人时跳过，
        # 不改变既有语义（群 umo / 已清理的记录都走跳过分支）。
        _cooldown_user = SocialEngine._resolve_send_user(self, target)
        if _cooldown_user is not None:
            _cool_left = SocialEngine._send_fail_left(self, _cooldown_user)
            if _cool_left > 0:
                raise _SendFailed(
                    f"这个人还在发送失败冷却里（还剩 {int(_cool_left / 60)} 分钟），"
                    "本轮不再尝试"
                )

        # 方式1: AstrBot 官方主动消息 API —— 优先使用 MessageChain
        if hasattr(self.context, "send_message"):
            chain = None
            if MessageChain is not None:
                try:
                    chain = MessageChain().message(text)
                except Exception as e:
                    # 构造是**纯本地**操作，失败就确定没发出去，回退纯文本是安全的。
                    logger.warning(
                        f"[autonomous_social] MessageChain 构造失败，回退纯文本: {e}"
                    )
                    chain = None
            if chain is not None:
                try:
                    ok = await self.context.send_message(target, chain)
                    if ok is False:
                        # 框架只说「没发出去」，没说是谁的問題：可能 umo 失效，也可能平台
                        # 压根不支持主动消息。这两种都不该当成「这个人发不了」
                        raise _SendFailed(
                            "send_message 返回 False：未找到匹配的会话平台"
                            "（umo 可能已失效，或该平台不支持主动消息）"
                        )
                    return
                except _SendFailed:
                    raise
                except (asyncio.TimeoutError, ConnectionError, OSError) as e:
                    # 投递结果未知：请求可能已经到了平台并被转发，只是回执没回来。
                    # 这里回退到纯文本再发一次，就是给用户发两条一样的消息
                    raise _SendFailed(
                        f"发送超时或连接中断，结果未知（不重发）: {type(e).__name__}: {e}",
                        unknown=True,
                    ) from e
                except (TypeError, ValueError, AttributeError, KeyError) as e:
                    # 本地/类型层面的问题（多半是这版 AstrBot 不认 MessageChain 这个参数），
                    # 消息不可能已经发出去 —— **只有这几类**才回退纯文本。
                    logger.warning(
                        f"[autonomous_social] MessageChain 不被接受，回退纯文本: {e}"
                    )
                except Exception as e:
                    _err_text = str(e)
                    if self._is_unreachable_error(_err_text):
                        # 平台明确说「这个人发不了」（不是好友 / 会话已失效）：
                        # 消息**确定没送达**，可以据此隔离该用户，也不存在重复投递。
                        # `permanent`：不是好友 / 已被移出群聊时是**永久**隔离
                        # （见 `_PERMANENT_DEAD_MARKERS`）——这两种错不会自愈，
                        # 24h 隔离只是让下一轮再撞一次同一面墙。
                        # 用模块级函数而不是 `self.`：这个方法的调用点有的只装配了
                        # 部分依赖（测试桩只塞 `_is_unreachable_error`）。
                        raise _SendFailed(
                            f"context.send_message 调用失败: {_err_text}",
                            peer_unreachable=True,
                            permanent=_permanent_dead(_err_text),
                        ) from e
                    # 其余异常来自发送本身（平台侧风控/限流/序列化之后才炸）：
                    # **结果未知，绝不能回退重发** —— 那时消息可能已经送达，
                    # 用户会收到两条一样的。与 docstring 里 unknown=True 的契约一致。
                    raise _SendFailed(
                        f"context.send_message 调用失败（结果未知，不重发）: {_err_text}",
                        unknown=True,
                    ) from e
            # 部分兼容版本可能接受纯文本
            try:
                ok = await self.context.send_message(target, text)
                if ok is False:
                    raise _SendFailed(
                        "send_message 返回 False：未找到匹配的会话平台"
                        "（umo 可能已失效，或该平台不支持主动消息）"
                    )
                return
            except _SendFailed:
                raise
            except (asyncio.TimeoutError, ConnectionError, OSError) as e:
                raise _SendFailed(
                    f"发送超时或连接中断，结果未知（不重发）: {type(e).__name__}: {e}",
                    unknown=True,
                ) from e
            except Exception as e:
                # 与 MessageChain 路径同构：这里异常发生在**调用之后**（回执处理/
                # 序列化阶段才炸），消息可能已经送达 —— 标 `unknown=True`，
                # `_send_with_retry` 就不会再发一遍（否则用户收到两条一样的话）。
                _err = str(e)
                raise _SendFailed(
                    f"context.send_message 调用失败（结果未知，不重发）: {_err}",
                    peer_unreachable=self._is_unreachable_error(_err),
                    permanent=_permanent_dead(_err),
                    unknown=True,
                ) from e

        # 方式2: 通过 platform 客户端发送（旧版兼容）
        if hasattr(self.context, "platform") and hasattr(self.context.platform, "send_message"):
            # 与方式1 同构的异常分类。原来这里是**裸 await**：旧版部署走这条路时，
            # 「非好友/已注销」变成通用异常 → `_send_with_retry` 视为可重试且
            # `peer_unreachable=False` → 该用户永不被隔离（每轮重试、每轮一次 LLM），
            # 同时把 bid 级熔断累到让整个角色停发。
            try:
                await self.context.platform.send_message(target, text)
                return
            except (asyncio.TimeoutError, ConnectionError, OSError) as e:
                # 投递结果未知：消息可能已经送达，不能再发一遍。
                raise _SendFailed(
                    f"platform.send_message 发送超时或连接中断，结果未知（不重发）: "
                    f"{type(e).__name__}: {e}",
                    unknown=True,
                ) from e
            except Exception as e:
                _err_text = str(e)
                if self._is_unreachable_error(_err_text):
                    # 平台明确说「这个人发不了」：消息**确定没送达**，据此隔离该用户。
                    raise _SendFailed(
                        f"platform.send_message 调用失败: {_err_text}",
                        peer_unreachable=True,
                        permanent=_permanent_dead(_err_text),
                    ) from e
                # 其余异常来自发送本身：结果未知，不重发（否则用户收到两条一样的）。
                raise _SendFailed(
                    f"platform.send_message 调用失败（结果未知，不重发）: {_err_text}",
                    unknown=True,
                ) from e

        # 方式3: 兜底
        raise _SendFailed("无法找到可用的发送消息 API")

    def _quiet_send_block(self, bid: str, target: str = "") -> str:
        """发信口上的安静时段闸：返回拒绝理由，空串表示可以发。

        特别关心（且 `special_care_ignore_quiet=True`）照旧放行——那是主人明确说过
        的「就算凌晨给我发也不会有事」。群会话的 umo 解析不到具体的人，就按「不是
        特别关心」处理。
        """
        _u = None
        if target:
            try:
                _u = SocialEngine._resolve_send_user(self, target, bid)
            except Exception:
                _u = None
        if isinstance(_u, dict) and _u:
            try:
                if SocialEngine._special_care_now(
                    self, str(_u.get("__uid") or ""), _u, bid=bid
                ) and SocialEngine._special_care_ignore_quiet_on(self):
                    return ""
            except Exception:
                pass
        try:
            is_quiet, why = SocialEngine._quiet_state(self, bid, self._time())
        except Exception:
            return ""
        if not is_quiet:
            return ""
        return f"现在是安静时段（{why}），不打扰"

    def _care_policy_gate(
        self, bid: str, uid: str, u: Optional[Dict[str, Any]] = None
    ) -> Tuple[str, str]:
        """v3.0.8：角色联系权限矩阵（allowed/preferred/reply_only/blocked/quiet）。

        只管「主动联系」这一面：被叫到、被回复、普通对话一律不经过这里，
        reply_only 也不是失能，只是不主动开口。规则为空时返回空串，也就是
        和 3.0.7 完全一样（旧配置不迁移、不改写）。

        冲突不静默：多级别同时命中时返回 care_policy_conflict，并把冲突原文
        带进原因里，状态页能照原样念给主人看。

        Returns:
            (原因码, 中文原因)。两个都为空表示放行。
        """
        raw = getattr(getattr(self, "cfg", None), "care_policy", None)
        if not raw:
            return "", ""
        if not isinstance(u, dict):
            u = {}
        try:
            _inst = identity.session_instance(u.get("umo")) or SocialEngine._account_platform(
                self, bid
            )
            _pid = SocialEngine._record_persona(self, str(bid or ""), str(uid or ""), u)
            policy = identity.care_policy_for(
                raw,
                bid=str(bid or ""),
                uid=str(uid or ""),
                instance=_inst,
                persona_id=_pid,
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 权限矩阵解析异常（按旧行为放行）: {exc}")
            return "", ""
        _source = str(getattr(policy, "source", "") or "")
        if _source == "conflict" or str(getattr(policy, "level", "") or "") == "" and _source == "conflict":
            _detail = "；".join(str(x) for x in (getattr(policy, "conflict", None) or []) if str(x).strip())
            return (
                "care_policy_conflict",
                "这个人的联系权限在矩阵里冲突，先不主动：" + (_detail or "（规则文本为空）"),
            )
        level = str(getattr(policy, "level", "") or "")
        if level in ("", "allowed", "preferred"):
            return "", ""
        _rule = str(getattr(policy, "rule_text", "") or "")
        _suffix = f"（规则：{_rule}）" if _rule else ""
        if level == "blocked":
            return "care_policy_blocked", f"权限矩阵：这个角色对这个人不许主动{_suffix}"
        if level == "quiet":
            return "care_policy_quiet", f"权限矩阵：这个角色对这个人暂时静默{_suffix}"
        if level == "reply_only":
            return "care_policy_reply_only", f"权限矩阵：这个角色对这个人只回话、不主动{_suffix}"
        logger.debug(f"[autonomous_social] 权限矩阵出现未知等级 {level!r}（按旧行为放行）")
        return "", ""

    def _private_proactive_gate(
        self, now: float, *, bid: str = "", uid: str = "", u: Optional[Dict[str, Any]] = None
    ) -> Tuple[str, str]:
        """v3.0.8：私聊面的主动间隔，按「目标 + 角色 + 会话面」拆开。

        旧行为（v2.2.52 起的 global_proactive_gap_seconds）：任意角色刚开过口，
        其余角色一律在 120 秒内闭嘴——连对**另一个**人都不许，线上就是「把某个
        人指定给某个角色也没用，全被别的角色截胡」。3.0.8 把它拆成两件事：

        1. 同一个角色自己的节奏（private_proactive_gap_seconds，沿用旧键取值）：
           换了目标也不抢拍，防止一个角色在一分钟内轮番找好几个人；
        2. 不同角色找**同一个人**的最短间隔（private_same_target_gap_seconds，
           默认 60 秒）：只防「同一秒轮番找同一个人」。这不是角色关系机制，
           真正的防刷屏由 user_cooldown_minutes / special_care_gap_minutes /
           awaiting_reply / pending_unanswered / 内容去重 / 权限矩阵承担。

        群聊面完全不受影响（群侧本来就是按同一个群记账的）。

        Returns:
            (原因码, 中文原因)。两个都为空表示放行。
        """
        _code, _text = SocialEngine._care_policy_gate(self, bid, uid, u)
        if _text:
            return _code, _text
        if not (bid and uid):
            return "", ""
        gap = int(getattr(self.cfg, "private_proactive_gap_seconds", 0) or 0)
        if gap > 0:
            try:
                _last = float((self.state.bot(bid) or {}).get("last_global_send", 0.0) or 0.0)
            except Exception:
                _last = 0.0
            if _last > 0 and 0.0 <= now - _last < gap:
                return (
                    "private_same_role_gap",
                    f"这个角色 {int(max(0.0, now - _last))} 秒前刚主动说过一句"
                    f"（私聊角色最小间隔 {gap} 秒），先缓一缓",
                )
        gap2 = int(getattr(self.cfg, "private_same_target_gap_seconds", 0) or 0)
        if gap2 > 0:
            try:
                _rows = self.state.recent_private_proactive_to(
                    uid,
                    platform=SocialEngine._account_platform(self, bid),
                    now=now,
                    window=float(gap2),
                )
            except Exception:
                _rows = []
            for _row in _rows or []:
                try:
                    _ts, _row_bid = float(_row[0]), str(_row[1] or "")
                except Exception:
                    continue
                if not _row_bid or _row_bid == str(bid):
                    continue
                if not identity.usable_account(_row_bid):
                    continue
                return (
                    "private_same_target_gap",
                    f"另一个角色 {int(max(0.0, now - _ts))} 秒前刚找过这个人"
                    f"（不同角色找同一个人最小间隔 {gap2} 秒），先错开",
                )
        return "", ""

    def _global_proactive_block(
        self, now: float, *, bid: str = "", uid: str = "", u: Optional[Dict[str, Any]] = None
    ) -> str:
        """兼容包装：只返回中文原因，真正的判定在 _private_proactive_gate。

        3.0.8 起这个名字只是给老调用点/老测试留的门，语义已经不是「全局」了。
        面板和日志里请显示「私聊角色最小间隔」，别再说「跨角色主动发言冷却」。
        """
        try:
            _code, _text = SocialEngine._private_proactive_gate(
                self, now, bid=bid, uid=uid, u=u
            )
        except Exception as exc:
            logger.debug(f"[autonomous_social] 私聊主动间隔判定异常（放行）: {exc}")
            return ""
        if _text:
            logger.debug(f"[autonomous_social] 私聊主动间隔拦截（{_code}）: {_text}")
        return _text

    async def _send_with_retry(
        self, target: str, text: str, bid: str = ""
    ) -> Tuple[bool, str, bool]:
        """发送一条消息，失败自动重试。返回 (是否成功, 最后错误, 是否「对这个人发不了」)。

        第三个值才决定要不要隔离该用户：它只在平台明确说「不是好友/会话失效」时为真。
        平台没就绪、adapter 未加载、结果未知这些一概不算——那不是这个人的错。

        「结果未知」的失败不重试：可能已经送到了，再发一次就是给同一个人发两条一样的。

        **「目标已经不存在」也不重试**：好友删了/群散了不会因为重试就好，
        重试只是把同一面墙再撞一次（还多等一个重试间隔）。

        无论成败都会更新熔断计数：连续发不出去时，下一轮就不再先写一遍消息再失败了。
        """
        # v2.0.6（issue #3）：真正的发信口上再放一道。上面各层都是「挑人时」的判断，
        # 一条 job 可能在被挑中之后排队几十秒才轮到自己；连发补发更是分好几段、
        # 每段隔几秒到几十秒。只在挑人处查表，等于给「跨过整点」留了一道缝。
        _quiet_block = SocialEngine._quiet_send_block(self, bid, target)
        if _quiet_block:
            _gate_note(self, "quiet_send_block", _quiet_block, target=str(target or ""))
            return _SendResult(False, _quiet_block, False, local_skip=True)
        # V8 / P2-03 纵深防御：直接调用这个底层入口的路径也受按人冷却约束。
        # 这里**不进重试循环、不记熔断**：冷却是我们自己主动设的，再撞一次只是浪费。
        _cooldown_user = SocialEngine._resolve_send_user(self, target, bid)
        if _cooldown_user is not None:
            _cool_left = SocialEngine._send_fail_left(self, _cooldown_user)
            if _cool_left > 0:
                _cool_text = f"上次发给 TA 没发出去，{int(_cool_left / 60)} 分钟内不再试"
                _gate_note(self, 
                    "send_cooldown", _cool_text, left_seconds=round(_cool_left, 1)
                )
                return _SendResult(False, _cool_text, False, local_skip=True)
        # v2.1.2：umo 一眼不合法的，重试也没有意义（同一串字符，同一面墙）。
        # 不进重试循环、不记熔断：这是那一条会话地址写坏了，不是链路故障。
        _why_bad_umo = _bad_umo(target)
        if _why_bad_umo:
            _bad_text = f"这条会话地址不合法，跳过：{_why_bad_umo}"
            _gate_note(self, "bad_umo", _bad_text, umo=str(target or "")[:80])
            return _SendResult(False, _bad_text, False, local_skip=True)
        # v2.1.5 平台熔断：所有发送路径最终都经过这里，开在发信口上才没有漏网的
        # （群聊、被动回复、连发补发都走这条路）。
        _circuit_open, _circuit_text = SocialEngine._platform_circuit(self)
        if _circuit_open:
            _gate_note(self, "platform_circuit", _circuit_text, umo=str(target or "")[:80])
            return _SendResult(False, _circuit_text, False, local_skip=True)
        last_err = ""

        peer_unreachable = False
        # P3-09：原来写死 range(1)，SEND_RETRY_COUNT 这个常量完全不起作用
        # （配成 3 也只发一次）。range(1 + N) 让常量真正生效；默认 0 时仍是
        # range(1)，线上行为与旧版一致，不会因为「顺手修好」就突然多发。
        for attempt in range(1 + max(0, int(SEND_RETRY_COUNT))):
            try:
                await self._send_message(target, text)
                self._note_send_ok(bid)
                return True, "", False
            except _SendFailed as e:
                last_err = _exc_text(e, "发送失败（原因未知）")
                peer_unreachable = peer_unreachable or e.peer_unreachable
                # 平台明说这个目标没了：立刻收手。`_send_message` 已经把
                # permanent 置上（它同时带着 peer_unreachable），这里只需要
                # 认出「这次失败是永久档」就不再进重试循环。
                if _permanent_dead(last_err):
                    self._note_send_failure(bid, last_err, True)
                    return False, last_err, True
                if e.unknown:
                    # 异常消息可能是空的（框架把异常 repr 吞了的时候），那时只打
                    # 「结果未知: 」后面什么都没有，排查时等于没有信息。补上异常类型，
                    # 至少能分清是 ApiNotAvailable（没连上）还是别的东西。
                    _detail = str(e).strip()
                    if not _detail:
                        _detail = f"{type(e).__name__}（无消息，通常是适配器未就绪或连接抖动）"
                    if throttle.allow(f"send.unknown.{bid or '-'}"):
                        logger.warning(
                            f"[autonomous_social] 发送结果未知（不重试，避免重复投递）: {_detail}"
                            + throttle.summary(f"send.unknown.{bid or '-'}")
                        )
                    self._note_send_failure(bid, last_err, peer_unreachable)
                    # 第三个值必须原样带出去：`_send_message` 的纯文本回退路径会同时
                    # 置 unknown 与 peer_unreachable（「调用失败，结果未知」+ 平台说
                    # 这个人不是好友）。这里写死 False 的话，平台明说的「不是好友」
                    # 永远传不到 `_speak_inner`，那个人就不会被隔离 24 小时——每轮
                    # 心跳仍然花一次 LLM 生成再失败，退避也走通用档而不是隔离档。
                    return False, last_err, peer_unreachable
            except Exception as e:
                # 异常文本可能是空的（线上 73 条），补类型名，别让日志只剩一个冒号。
                last_err = _exc_text(e)
            if attempt < SEND_RETRY_COUNT:
                # 中间的重试不再单独打日志：一次发送失败只留最后那一条，
                # 免得一次失败就刷好几行（手机端一行警告就占满屏）。
                await asyncio.sleep(SEND_RETRY_DELAY)
            elif throttle.allow(f"send.failed.{bid or '-'}"):
                _retried = f"（已重试{SEND_RETRY_COUNT}次）" if SEND_RETRY_COUNT else ""
                logger.warning(
                    f"[autonomous_social] 发送失败{_retried}: {last_err}"
                    + throttle.summary(f"send.failed.{bid or '-'}")
                )
        self._note_send_failure(bid, last_err, peer_unreachable)
        return False, last_err, peer_unreachable

    def _breaker_slot(self, bid: str) -> Dict[str, Any]:
        """取该角色的熔断格。bid 为空时归到一个公共格（拿不到角色的调用点用）。"""
        return self._send_breaker.setdefault(
            bid or "", {"streak": 0, "until": 0.0, "err": ""}
        )

    def send_breaker_left(self, bid: str = "") -> float:
        """这个角色还剩多少秒熔断。0 = 没在熔断。"""
        return max(0.0, float(self._breaker_slot(bid).get("until", 0.0)) - self._time())

    def _note_send_failure(self, bid: str, err: str, peer_unreachable: bool) -> None:
        """连续发不出去就把生成也停下来：写好的消息送不出去，那次调用就是纯浪费。

        但**只在故障是全局的时候**才停：一个失效的 umo 失败三次，不该让整个角色
        停 15 分钟（线上就是这样，每轮都在熔断里空转，健康的人一条也收不到）。
        """
        # v2.1.5：平台级拒发单独记一笔。必须在这几个 early return 之前——
        # 「平台拒发」往往同时命中 _target_problem，放在后面就永远记不上，
        # 熔断也就永远不会触发。
        SocialEngine._note_platform_failure(self, bid, err)
        if peer_unreachable:
            # 平台明说「这个人发不了」：是这一个用户的事，不该把所有人一起停掉
            return
        if _umo_problem(err):
            # 这条 umo 自己废了：冷却已经按人记在 `_mark_send_failed` 里，
            # 不该再拿它去熔断整个角色。
            return
        if _target_problem(err):
            # 平台拒发给**这一个**目标（禁言/风控/retcode 1200）：同一次心跳里
            # 别的目标照常能发出，按目标退避就够了，不熔断整个角色。
            return
        if not _global_problem(err):
            # 认不出来是什么原因（线上真出现过异常文本为空：`str(e) == ""`）：
            # 按目标级处理。熔断判错的代价是**所有人**收不到消息，宁可不熔断。
            return
        slot = self._breaker_slot(bid)
        slot["streak"] = int(slot.get("streak", 0)) + 1
        slot["err"] = str(err or "")
        if slot["streak"] < SEND_BREAKER_TRIP:
            return
        # 指数也要封顶。`streak` 本身不封顶是对的（它记录真实失败次数），但
        # `2 ** (streak - TRIP)` 在 streak 上千时会抛 `OverflowError: int too large
        # to convert to float`——而抛点就在这里，由 `_send_with_retry` 的 except 分支
        # 调用，异常会冒泡出 `_speak_inner`，把这次失败的记账（streak / until / err）
        # 连同 `_mark_send_failed`、`_note_giveup` 一起丢掉，且此后每次失败都复发。
        # 2**16 已经远超 SEND_BREAKER_MAX_SECONDS，再大没有意义。
        delay = min(
            SEND_BREAKER_BASE_SECONDS
            * (2 ** min(slot["streak"] - SEND_BREAKER_TRIP, _BREAKER_EXP_CAP)),
            SEND_BREAKER_MAX_SECONDS,
        )
        slot["until"] = self._time() + delay
        # 节流 key 带 bid：A 的故障不该把 B 的熔断日志一起静默掉
        if throttle.allow(f"send.breaker.{bid or '-'}"):
            logger.error(
                f"[autonomous_social][{bid or '默认'}] 连续 {slot['streak']} 次发不出去，"
                f"暂停生成 {int(delay / 60)} 分钟（到期自动恢复，期间一条 token 都不花）："
                f"{err or '原因未知'}" + throttle.summary(f"send.breaker.{bid or '-'}")
            )

    def _note_send_ok(self, bid: str) -> None:
        # v2.1.5：一次成功即清平台熔断——circuit_state 只看最后一次成功之后的失败。
        SocialEngine._platform_event(self, True)
        slot = self._breaker_slot(bid)
        if slot.get("streak"):
            logger.info(
                f"[autonomous_social][{bid or '默认'}] 发送已恢复"
                f"（此前连续失败 {slot['streak']} 次），主动消息继续"
            )
        # 只清自己那一格：以前是「任何一次成功就全局清零」，于是 B 每发成一条就把 A
        # 的失败计数抹掉，A 的熔断永远攒不满阈值。
        slot["streak"] = 0
        slot["until"] = 0.0
        slot["err"] = ""
        throttle.reset(f"send.breaker.{bid or '-'}")

    def _note_giveup(self, u: Dict[str, Any], bid: str, now: float) -> None:
        """连着 GIVEEUP_TRIES 次发不出去就算了——真人不会一直追一个不回话的人。

        只有**低档**才停。中高档停掉没道理：她常聊的那个人某天没回，不代表明天也不回。
        停发状态由 `_quiesced` 判定，解除条件只有一个——对方先说话。
        """
        tier, _aff, _warmth = self._tier_of(bid, str(u.get("__uid", "")), u, None, now)
        if tier != anchors.TIER_LOW:
            return
        try:
            n = int(_num(u.get("giveup_count", 0) or 0)) + 1
        except (TypeError, ValueError):
            n = 1
        u["giveup_count"] = n
        if n >= GIVEEUP_TRIES:
            u["quiesced_at"] = now
            self.log(f"{u.get('__uid', '')} 连着 {n} 次发不出去，先不主动找 TA 了（等 TA 先开口）")

    def _resolve_send_user(self, target: str, bid: str = "") -> Optional[Dict[str, Any]]:
        """按 umo 找到「这个人」的用户记录（底层发送入口做冷却检查用）；找不到返回 None。

        为什么按 umo 反查而不是给 `_send_message` 加参数：底层入口的签名被测试桩与
        多处调用点共用，加参数会破坏兼容；而 umo 在插件里是这条会话的稳定来源，
        反查一次是 O(用户数) 的纯内存扫描（真实部署 5000 人约 0.2ms，一次发送才一次）。
        拿不到（群 umo / 记录已清理 / 轻量测试桩没有 state.data）时返回 None，
        调用方跳过检查——**不改变既有语义**。
        """
        umo = str(target or "")
        if not umo:
            return None
        try:
            bots = self.state.data.get("bots")
        except Exception:
            return None
        if not isinstance(bots, dict):
            return None
        # v3.0.0：会话反查同样要先看实例桶与人格共享表（同一个人可能在 persona
        # 层拿到记录，扁平表里没有），并且这个函数只能读、不能把记录建出来。
        iter_users = getattr(self.state, "iter_users", None)
        if callable(iter_users):
            found: Optional[Dict[str, Any]] = None
            try:
                for row_bid, _platform, _uid, record in iter_users():
                    if not isinstance(record, dict):
                        continue
                    if str(record.get("umo") or "") != umo:
                        continue
                    if bid and str(row_bid) == str(bid):
                        return record
                    if found is None:
                        found = record
            except Exception:
                found = None
            if found is not None:
                return found
        order: List[str] = []
        if bid and str(bid) in bots:
            order.append(str(bid))
        order.extend(str(key) for key in bots.keys() if str(key) not in order)
        for key in order:
            bot = bots.get(key)
            users = bot.get("users") if isinstance(bot, dict) else None
            if not isinstance(users, dict):
                continue
            for user in users.values():
                if isinstance(user, dict) and str(user.get("umo") or "") == umo:
                    return user
        return None

    def _send_fail_left(self, u: Any) -> float:
        """这个人还有多久才该再试发送（所有发送入口统一读它，P2-03）。

        `send_fail_until` 是发送失败后的**按人**冷却（平台侧 30 分钟起步、×4 升档、
        12 小时封顶；普通失败 30 分钟起步、8 小时封顶）。以前只有 `_speak_inner`
        的候选筛选读它，连发补发（`_send_burst_followup`）等发送路径绕过了这道闸，
        于是「已经知道发不出去」的人还会被继续写、继续发。统一从这里读。

        时间源缺失（轻量测试桩）或字段是脏值时返回 0：宁可照旧发一次，也不要因为
        读不出冷却就让整条发送路径停摆。
        """
        try:
            until = _num((u or {}).get("send_fail_until", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            return 0.0
        if until <= 0:
            return 0.0
        try:
            now_fn = getattr(self, "_time", None)
            now = float(now_fn()) if callable(now_fn) else 0.0
        except Exception:
            return 0.0
        if now <= 0:
            return 0.0
        return max(0.0, until - now)

    @staticmethod
    def _clear_send_failure(u: Dict[str, Any]) -> None:
        """这次发送成功了（或对方先开口了）：清掉按人的发送失败账（P2-03）。

        四个字段必须一起清：只清 `send_fail_until` 会把升档计数留给下一次失败，
        只清计数又会让状态页一直显示一条早就过去的故障原因。
        """
        try:
            u["send_fail_count"] = 0
            u["send_fail_until"] = 0.0
            u["platform_fail_count"] = 0
            u["send_blocked_reason"] = ""
        except (TypeError, AttributeError):
            pass

    def _mark_send_failed(
        self, u: Dict[str, Any], platform_side: bool = False, reason: str = ""
    ) -> None:
        """这个人的发送刚失败过：往后推一段，别下一轮心跳又给他写一遍。

        **平台侧的问题不记在这个人头上**：适配器没就绪、平台不支持主动消息这类失败
        与「他」无关，而原来一律走同一套指数退避（1800s 起、封顶 28800s）—— 一次平台
        抖动就让这个人在接下来最多 8 小时里彻底收不到消息，而且退避计数还挂在他身上
        继续累加（下一轮再失败就再翻倍）。平台侧只给一个短而固定的冷却。

        `send_blocked_reason` 以前**从来没有被写过**（只有清理时置空），于是状态页那一
        栏永远是空的：用户看到「这个人不发消息」却查不到为什么。现在把失败原文记在
        这个人身上，下一轮成功时由 `_note_send_ok` 那条路清掉。
        """
        if platform_side:
            # 升档而不是固定冷却：见 `SEND_FAIL_PLATFORM_COOLDOWN` 上面那段。
            try:
                n = int(_num(u.get("platform_fail_count", 0) or 0)) + 1
            except (TypeError, ValueError):
                n = 1
            delay = SEND_FAIL_PLATFORM_COOLDOWN * (4 ** min(n - 1, 6))
            if delay > SEND_FAIL_PLATFORM_MAX:
                delay = SEND_FAIL_PLATFORM_MAX
            u["platform_fail_count"] = n
            u["send_fail_until"] = self._time() + delay
            u["send_blocked_reason"] = f"平台侧（与TA无关）：{(reason or '原因未知')[:80]}"
            self.state.mark_dirty()
            return
        try:
            n = int(_num(u.get("send_fail_count", 0) or 0)) + 1
        except (TypeError, ValueError):
            n = 1
        delay = SEND_FAIL_COOLDOWN_BASE * (2 ** (n - 1))
        if delay > SEND_FAIL_COOLDOWN_MAX:
            delay = SEND_FAIL_COOLDOWN_MAX
        u["send_fail_count"] = n
        u["send_fail_until"] = self._time() + delay
        if reason:
            u["send_blocked_reason"] = str(reason)[:80]
        self.state.mark_dirty()

    def _schedule_burst(self, bid: str, uid: str, rest: List[str],
                        waits: List[float], sent_ts: float) -> None:
        """把连发的后续几条挂成后台任务，不阻塞主循环与命令回显。"""
        task = asyncio.create_task(self._send_burst_followup(bid, uid, rest, waits, sent_ts))
        self._burst_tasks.add(task)
        task.add_done_callback(self._burst_tasks.discard)

    async def _send_burst_followup(
        self, bid: str, uid: str, rest: List[str],
        waits: List[float], sent_ts: float,
    ) -> None:
        """按该 Bot 分段设置的间隔逐条补发剩余段；对方回话或插件停止则停下。

        隔多久由 `pacing.part_interval`（框架同款算法）算好；对方回了话就停——TA 已经
        接上了，再把剩下的旧话发过去就是答非所问。
        """
        if not _private_gate(self):
            return
        try:
            for idx, text in enumerate(rest):
                wait = waits[idx] if idx < len(waits) else random.uniform(1.5, 3.5)
                await asyncio.sleep(max(0.0, wait))
                # 与群版（`_send_group_burst_followup`）一致：插件停了**或已停用**
                # 都不该再补发。只查 `self.running` 时，配置里关掉 enabled
                # 也照样把剩下的旧话一条条发出去。
                if not self.running or not self.cfg.enabled:
                    return
                if self.send_breaker_left(bid) > 0:
                    return
                u = self.state.user(bid, uid)
                # v2.0.6（issue #3）：补发的每一段也要看表——第一段可能是 22:59 发
                # 出去的，这一段已经跨过 23:00。这条路径原来只查熔断与失败冷却。
                if SocialEngine._quiet_send_block(self, bid, str(u.get("umo", "") or "")):
                    self.log(f"已进入安静时段，取消给 {uid} 的连发补充")
                    return
                if _num(u.get("last_seen", 0)) > sent_ts:
                    self.log(f"用户 {uid} 已有新消息，取消连发补充")
                    return
                # P2-03：连发补发也必须尊敬「按人发送失败冷却」。首段发送成功后
                # 才排的连发，但后续段失败/冷却开始后，剩下的段不该继续撞同一面墙。
                fail_left = SocialEngine._send_fail_left(self, u)
                if fail_left > 0:
                    self.log(
                        f"用户 {uid} 还在发送失败冷却里（{int(fail_left / 60)} 分钟），"
                        "取消剩下的连发补充"
                    )
                    return
                umo = str(u.get("umo", "") or "")
                if not umo:
                    return
                _send_res = await self._send_with_retry(umo, text, bid)
                ok, err, _peer = _send_res
                if not ok:
                    if _is_local_skip(_send_res):
                        # 连发补发遇到本地闸（安静时段/冷却/坏 umo/熔断）：这条没试，
                        # 也不是「目标没了」，记日志收手即可；当成永久死会误隔离。
                        self.log(f"连发补充本轮跳过（本地闸）：{err}")
                        return
                    # 补发这一条时才发现「目标已经不在了」：立刻永久隔离，
                    # 别让后面的补发一条条去撞同一面墙。
                    if self._is_permanent_dead_error(err):
                        self.state.block_send(
                            bid, uid, self._time() + _PERMANENT_DEAD_SECONDS, err
                        )
                        logger.warning(
                            f"[autonomous_social] {uid}（bid={bid}）连发补发时平台报告"
                            f"目标已不存在，永久丢弃：{err}"
                        )
                    return
                self.state.record_outgoing(
                    bid, uid, text, count_proactive=False,
                    store_text=self.cfg.store_message_text,
                )
                self._persist_proactive_to_history(bid, uid, umo, text)
                await self._persist_state()
                self.log(f"已连发补充给 {uid}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[autonomous_social] 连发补充失败: {e}")

    def _schedule_group_burst(
        self, bid: str, gid: str, umo: str, rest: List[str],
        waits: List[float], sent_ts: float,
    ) -> None:
        """把群聊心流连发的后续几句挂成后台任务，不阻塞观察链路。"""
        task = asyncio.create_task(
            self._send_group_burst_followup(bid, gid, umo, rest, waits, sent_ts)
        )
        self._burst_tasks.add(task)
        task.add_done_callback(self._burst_tasks.discard)

    async def _send_group_burst_followup(
        self, bid: str, gid: str, umo: str, rest: List[str],
        waits: List[float], sent_ts: float,
    ) -> None:
        """按该 Bot 的分段间隔逐条补发心流连发的剩余句子。

        这几句不再各自过心流闸/计额（算同一次插话），只写进自己的近期发言供下一句参考。
        插件停了、群被隔离就不再补。

        **群里有人新说话就停**：连发是同一个念头的拆分，群里别人插话后继续补旧句，
        观感就是“她不管别人说什么，自己一口气发一堆”——私聊侧早就有这道闸，群侧漏了。
        """
        if not _group_gate(self):
            return
        try:
            for idx, text in enumerate(rest):
                wait = waits[idx] if idx < len(waits) else random.uniform(1.5, 3.5)
                await asyncio.sleep(max(0.0, wait))
                if not self.running or not self.cfg.enabled:
                    return
                if self.send_breaker_left(bid) > 0:
                    return
                now = self._time()
                if self.state.is_group_blocked(bid, gid, now):
                    return
                # 群里有人（非 bot）在本次连发首句之后说过话：取消剩下的补发
                g = self.state.group(bid, gid)
                if _num(g.get("last_human_at", 0) or 0) > sent_ts:
                    self.log(f"群 {gid} 有新群友发言，取消连发补充")
                    return
                # V8 / P2-03 纵深防御：底层入口也查一次按人冷却。群连发的 umo 是
                # 群会话，通常解析不到具体的人——那一步就跳过（群侧另有隔离闸）。
                _cooldown_user = SocialEngine._resolve_send_user(self, umo, bid)
                if _cooldown_user is not None:
                    _cool_left = SocialEngine._send_fail_left(self, _cooldown_user)
                    if _cool_left > 0:
                        self.log(
                            f"群 {gid} 连发的目标还在发送失败冷却里"
                            f"（{int(_cool_left / 60)} 分钟），取消剩下的补发"
                        )
                        return
                # v2.0.6（issue #3）：群心流连发的后续句子同样不能跨进安静时段。
                if SocialEngine._quiet_send_block(self, bid, umo):
                    self.log(f"群 {gid} 已进入安静时段，取消剩下的连发补充")
                    return
                _send_res = await self._send_with_retry(umo, text, bid)
                ok, err, _peer = _send_res
                if not ok:
                    if _is_local_skip(_send_res):
                        # 同私聊侧：本地闸没试过这条，别当永久死隔离群。
                        self.log(f"群 {gid} 连发补充本轮跳过（本地闸）：{err}")
                        return
                    # 同私聊侧：补发时才发现已被移出群聊 → 永久隔离，
                    # 别让剩下的补发一条条去撞同一面墙。
                    if self._is_permanent_dead_error(err):
                        self.state.block_group(
                            bid, gid, self._time() + _PERMANENT_DEAD_SECONDS, err
                        )
                        logger.warning(
                            f"[autonomous_social] 群 {gid}（bid={bid}）心流连发补发时平台报告"
                            f"已不在群，永久隔离：{err}"
                        )
                    return
                self.state.record_group_self_text(
                    bid, gid, text, now,
                    sample_cap=self.cfg.group_ref_sample_size,
                    store_text=self.cfg.group_store_message_text,
                )
                await self._persist_state()
                self.log(f"群 {gid} 心流连发补充→ {text}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[autonomous_social] 群心流连发补充失败: {e}")

    # ─── 后台循环 ───────────────────────────────────────

    async def _seed_tick(self, force: bool = False) -> None:
        """播种用户：把还没进插件状态的人补进来（历史导入 + 播种名单）。

        历史导入是启动一次 + 每半小时一次：数据库在长，插件状态里的「认识的人」
        要跟上。已经在 state.json 里的用户一律不动，实时数据永远比旧快照新。

        会话库扫描（sqlite 全表 + 逐段 json.loads）搬到线程里跑：这段原本是同步的，
        而它既跑在启动路径上（卡住插件加载）也跑在心跳里（300 个会话就是几百毫秒到
        数秒，期间 AstrBot 对所有消息都不响应）。写 state 仍然留在主循环。
        """
        if not (force or self._time() - self._last_seed >= SEED_INTERVAL_SECONDS):
            return
        self._last_seed = self._time()
        if not self.cfg.history_ingest and not self.cfg.seed_users:
            return
        added = 0
        import_diag = ""
        try:
            if self.cfg.history_ingest:
                # 找不到会话库是「装了不认人」最常见的原因，必须大声说出来，
                # 不能静默 return 0 让面板上看不出识别到底跑没跑
                db_path = history_ingest.find_astrbot_db(self._data_dir)
                if not db_path:
                    import_diag = (
                        f"历史导入：会话库未找到（data_dir={self._data_dir or '未解析'}），"
                        "装之前的聊天对象导不进来！"
                    )
                    if throttle.allow("seed.no_db"):
                        logger.warning(
                            f"[autonomous_social] {import_diag}"
                            + throttle.summary("seed.no_db")
                        )
                rows = await asyncio.to_thread(
                    history_ingest.collect_from_history,
                    self._data_dir,
                    # v2.2.47：这行原来读 `private_only`，而那一项已改成「只主动私聊」。
                    # 用 getattr 兜底：老配置没有新键时按 True（旧行为）处理。
                    private_only=bool(
                        getattr(self.cfg, "history_private_only", True)
                    ),
                    store_text=self.cfg.store_message_text,
                    existing_uids=history_ingest.existing_uids(self.state),
                    target_bid=history_ingest.seed_target_bid(self.state),
                    now=self._time(),
                )
                added += history_ingest.apply_history_rows(self.state, rows)
            if self.cfg.seed_users:
                added += history_ingest.apply_seed_list(
                    self.state,
                    self.cfg.seed_users,
                    self.cfg.seed_platform,
                    now=self._time(),
                )
            if added:
                await self._persist_state()
                n_list = len(
                    history_ingest.normalize_seed_entries(
                        self.cfg.seed_users, self.cfg.seed_platform
                    )
                )
                logger.info(
                    f"[autonomous_social] 播种用户：新导入/新增 {added} 人"
                    f"（历史导入{'开' if self.cfg.history_ingest else '关'}，"
                    f"名单 {n_list} 人）"
                )
                self._last_import_note = f"最近一次导入：新增 {added} 人"
            elif import_diag:
                self._last_import_note = import_diag
        except Exception as e:
            self._last_import_note = f"最近一次导入：失败 {e}"
            logger.warning(f"[autonomous_social] 播种用户失败: {e}")

    def _prune_expired(self) -> None:
        """每小时最多扫一次，把长期不活跃用户的历史正文从状态文件里清掉。

        启动后首次调用会立即执行一次，升级后能把已有的膨胀文件缩回去。
        """
        now = self._time()
        if now - self._last_prune < PRUNE_INTERVAL_SECONDS:
            return
        self._last_prune = now
        try:
            _sample_days = getattr(self.cfg, "group_message_retention_days", 30)
            _samples_pruned = self.state.prune_group_samples(_sample_days, now)
            if _samples_pruned:
                logger.info(
                    f"[autonomous_social] 已清理 {_samples_pruned} 条过期或无效群聊正文样本"
                )
        except Exception as e:
            logger.warning(f"[autonomous_social] 群聊正文样本清理失败: {e}")
        # 永久删除：很久不说话、她发过去也没人回的会话，连记录一起丢掉（私聊 + 群）。
        # 放在历史清理**之前**：清完历史就分不清它当初到底有没有人回过。
        try:
            _days = float(getattr(self.cfg, "purge_inactive_user_days", 0) or 0)
            if _days > 0:
                _gone = 0
                for _bid, _bot in (self.state.data.get("bots") or {}).items():
                    _users = (_bot or {}).get("users") or {}
                    for _uid in list(_users):
                        if isinstance(_users.get(_uid), dict) and _silent_too_long(_users[_uid], now, _days):
                            _users.pop(_uid, None)
                            _gone += 1
                    _groups = (_bot or {}).get("groups") or {}
                    for _gid in list(_groups):
                        if isinstance(_groups.get(_gid), dict) and _silent_too_long(_groups[_gid], now, _days):
                            _groups.pop(_gid, None)
                            _gone += 1
                if _gone:
                    self.state.mark_dirty()
                    self._m["purged_sessions_total"] = int(self._m.get("purged_sessions_total", 0)) + _gone
                    logger.info(
                        f"[autonomous_social] 已永久删除 {_gone} 个长期不回（超过 {int(_days)} 天且无回复）的会话"
                    )
        except Exception as e:
            logger.warning(f"[autonomous_social] 永久删除长期不回的会话失败: {e}")

        try:
            pruned = self.state.prune_expired(self.cfg.user_retention_days, now)
        except Exception as e:
            logger.warning(f"[autonomous_social] 过期数据清理失败: {e}")
            return
        if pruned:
            logger.info(
                f"[autonomous_social] 已清理 {pruned} 个长期不活跃用户的历史对话数据"
            )
        # 长期没见消息的群（被踢/退群/解散）连样本一起丢，也确保不再对它破冰
        try:
            gone = self.state.prune_stale_groups(self.cfg.group_stale_days, now)
            if gone:
                logger.info(f"[autonomous_social] 已清理 {gone} 个长期不活跃的群（很可能已不在群）")
        except Exception as e:
            logger.warning(f"[autonomous_social] 群数据清理失败: {e}")
        self._prune_user_locks()

    def _prune_user_locks(self) -> int:
        """丢掉已经没有对应用户条目的 per-user 锁。

        `_user_locks` 原来只增不减，原注释说「量级和 state 里的用户条目相同，可以接受」
        —— 但 state 里的用户条目会被过期清理与幽灵清扫删掉，锁不会：于是它的量级是
        「**曾经见过**的用户数」，在人多的大群里只增不减。
        """
        if not self._user_locks:
            return 0
        # 替身/旧桩可能只挂了 state 与 _user_locks，没有这个方法，退回未绑定调用。
        _slots = getattr(self, "_lock_live_slots", None)
        live, live_pairs = _slots() if callable(_slots) else SocialEngine._lock_live_slots(self)
        # **正在被持有的锁一律不丢**：丢掉之后另一个协程会拿到一把新锁，
        # 两把锁同时放行，互斥就没了。
        stale = [
            key for key, lock in self._user_locks.items()
            if tuple(key) not in live
            and (str(key[0]), str(key[-1])) not in live_pairs
            and not lock.locked()
        ]
        for key in stale:
            self._user_locks.pop(key, None)
        return len(stale)

    def _lock_live_slots(self) -> Tuple[Set[Tuple[str, str, str]], Set[Tuple[str, str]]]:
        """返回「还活着」的用户槽位：三元组 (bid, platform, uid) 与兜底两元组 (bid, uid)。

        v3.0.0：锁键是 (bid, platform, uid)，判活必须按同一个三元组来。旧代码在这里
        只拼 (bid, uid) 两元组，与锁键永远对不上——于是**每一把**没被持有的锁都算
        「过期」，正在聊的用户每次清理都换一把新锁。

        两元组是兜底：锁建好之后账号才出现平台桶（或反过来）时三元组对不上，
        但这个人确实还在，不能当成过期锁扔掉。

        state 少了 iter_users（替身、旧桩、外部塞进来的假 state）时退回直接扫 data，
        而不是像以前那样 except Exception 就 return 0，静悄悄地什么都不清理。
        """
        live: Set[Tuple[str, str, str]] = set()
        live_pairs: Set[Tuple[str, str]] = set()
        iter_users = getattr(self.state, "iter_users", None)
        if callable(iter_users):
            try:
                for bid, platform, uid, _rec in iter_users():
                    live.add((str(bid), str(platform), str(uid)))
                    live_pairs.add((str(bid), str(uid)))
                return live, live_pairs
            except Exception as exc:  # noqa: BLE001 - 退到原始字典扫描，别整轮不清理
                if throttle.allow("locks.prune.fallback", window=600.0):
                    logger.warning(
                        "[autonomous_social] 清理用户锁时读取用户表失败，"
                        f"改用原始记录扫描: {_exc_text(exc)}"
                    )
        bots = getattr(self.state, "data", None)
        bots = bots.get("bots") if isinstance(bots, dict) else None
        if not isinstance(bots, dict):
            return live, live_pairs
        for bid, bot in bots.items():
            if not isinstance(bot, dict):
                continue
            buckets = bot.get("_user_platforms")
            if isinstance(buckets, dict):
                for platform, users in buckets.items():
                    if not isinstance(users, dict):
                        continue
                    for uid in users:
                        live.add((str(bid), str(platform), str(uid)))
                        live_pairs.add((str(bid), str(uid)))
            flat = bot.get("users")
            if isinstance(flat, dict):
                for uid in flat:
                    live_pairs.add((str(bid), str(uid)))
        return live, live_pairs

    async def run(self) -> None:
        """后台主循环。"""
        logger.info("[autonomous_social] 后台循环已启动")
        # v2.2.36：时区配错不会报错、只会让她「活在你的昨天/明天」，启动时喊一次。
        try:
            _tz_note = self._tz_mismatch_note()
        except Exception:
            _tz_note = ""
        if _tz_note:
            logger.warning("[autonomous_social] " + _tz_note)
        # P2-11：这两步原来在 while 的 try 之外。`_prune_expired` 要遍历所有用户，
        # `_heartbeat_range` 要读配置；任一步抛异常（某条记录字段类型不对、配置被改成
        # 坏值）run() 就永久退出，而 main.py 没有重启逻辑——插件看着还在，后台再也
        # 不动了，用户只感觉「她不说话了」。先给安全默认值，预热失败只告警；
        # 循环里每轮再算一次，配置修好之后自己恢复。
        lo, hi = MIN_HEARTBEAT_SECONDS, max(MIN_HEARTBEAT_SECONDS, 15 * 60)
        try:
            self._prune_expired()
            lo, hi = self._heartbeat_range()
        except Exception as warm_exc:
            if throttle.allow("loop.warmup_failed"):
                logger.warning(
                    f"[autonomous_social] 启动预热失败（先用默认心跳区间继续）: {warm_exc}"
                    + throttle.summary("loop.warmup_failed")
                )
        # 连续异常时的退避：原来不管三七二十一 sleep(30) 就再来一轮，
        # try_once 一直抛就是每 30 秒跑一次完整心跳（还刷一条日志），
        # 心跳被拖成 30 秒一轮，压力和日志都是原子的好几倍。
        crash_streak = 0
        while self.running:
            try:
                # P2-11：每轮重算心跳区间。启动时那次可能失败（已退回默认值），
                # 配置改好之后不该等到重启才生效。
                lo, hi = self._heartbeat_range()
                # v1.28.16：这一觉如果跨过静音结束点，就睡到结束点附近再评估，
                # 别让「终于能开口」被剩下那半段随机睡眠再拖 8–30 分钟。
                # 不在安静时段时 `_cap_delay_for_quiet_end` 原样返回，行为与旧版一致。
                delay = self._cap_delay_for_quiet_end(random.randint(lo, hi))
                await asyncio.sleep(delay)
                if not self.running:
                    break
                self._prune_expired()
                await self._seed_tick()
                await self.try_once()
                crash_streak = 0
            except asyncio.CancelledError:
                logger.info("[autonomous_social] 后台循环被取消")
                raise
            except Exception as e:
                crash_streak += 1
                if throttle.allow("loop.crash"):
                    logger.warning(
                        f"[autonomous_social] 后台循环异常（连续 {crash_streak} 次）: {e}"
                        + throttle.summary("loop.crash")
                    )
                # 30s → 2min → 8min → 封顶 30min
                await asyncio.sleep(min(1800.0, 30.0 * (4 ** min(crash_streak - 1, 6))))
        logger.info("[autonomous_social] 后台循环已退出")

    # ─── 状态展示 ───────────────────────────────────────

    def _core_status_text(self) -> str:
        """检查 Humanoid Core 联动状态，返回描述文本。

        降级必须写清楚「哪些能力停了」。只说「未找到 Core」而不说少了什么，主人
        看到的就是一个「装了却好像没装」的插件，既不知道少了什么也不知道该做什么。
        """
        degraded = _DEGRADED_NOTE
        if self.cfg.mode == "standalone":
            return "独立模式（不联动 Core）" + degraded
        # P2-12：on 模式 = 主动消息只走门面、不读 state.json。这里不能再读文件
        # 给出「未找到 Core state.json」这种误导结论，真实连接状态看下一行门面。
        if SocialEngine._facade_only(self):
            return (
                "门面模式（use_core_facade=on）：主动消息只走门面、不读 state.json；"
                "连接状态与能力见「门面」一行"
            )

        # V12（P2-12 单一入口）：`_read_core_root` 是主动链路读 state.json 的唯一入口，
        # on 模式它返回 None（上面已提前返回），auto/off 的返回值与旧行为一致；
        # 读取失败的限流告警由那个入口负责，这里不再直接碰 core bridge 的读盘方法。
        root = self._read_core_root()
        if not root:
            return "❌ 未找到 Core state.json" + degraded

        roles = list(root.get("roles", {}).keys())
        our_bots = set(self.state.data.get("bots", {}).keys())
        matched = our_bots & set(roles)

        if not matched:
            our_bot_list = list(our_bots)[:3]
            return (
                f"⚠️ Core 已找到但角色不匹配（Core: {roles[:3]}..., 本插件: {our_bot_list}）"
                + degraded
            )

        # 读到契约 v1 才能用身体轴；否则只能退回两个标量，主动消息的把关会差一大截。
        contract_v = None
        contract_note = ""
        for bid in matched:
            try:
                view = self.core.bot_self_state(bid, root=root)
            except Exception:
                view = None
            if view and view.get("contract_v"):
                contract_v = view["contract_v"]
                # P2-10 联动显示（行为已由 core_bridge 处理：过期契约的「此刻状态」
                # 会被清空，这里只把「为什么看起来没数据」说出来，免得用户以为坏了）。
                contract_note = SocialEngine._contract_view_note(view)
                break
        if contract_v:
            # 契约里的 persona 是 Core 排日程时用的那个人格，社交层用的是按会话
            # 解析出来的 AstrBot 人格。两者不是同一条链，对不上就说明两个插件
            # 在扮演不同的人——原来这里一律报「联动正常」。
            tz_note = "" if any(
                self._city_offset.get(b) is not None for b in matched
            ) else _NO_TZ_NOTE
            mismatch = self._persona_mismatch_note(root, matched)
            if mismatch:
                return (
                    f"⚠️ 联动中但人设对不上：Core 角色 {len(roles)} 个，匹配 {len(matched)} 个，"
                    f"契约 v{contract_v}；{mismatch}{tz_note}"
                )
            return (
                f"✅ 联动正常（Core 角色 {len(roles)} 个，匹配 {len(matched)} 个；"
                f"契约 v{contract_v}，身体轴参与决策）{tz_note}{contract_note}"
            )
        return (
            f"⚠️ 联动中但降级：Core 角色 {len(roles)} 个，匹配 {len(matched)} 个，"
            "但没读到契约快照（旧版 Core），只剩精力与社交能量两个标量。"
            "升级 Core 到 v2.14+ 才能用上睡意/饥饿/时区/句长约束。"
        )

    @staticmethod
    def _contract_view_note(view: Dict[str, Any]) -> str:
        """把契约新鲜度/握手校验的结果拼成一句状态页备注（P2-10 显示侧，空串=不显示）。

        行为层面过期契约的「此刻状态」已经被 core_bridge 清空；面板若只说「联动正常」，
        用户会以为 day/wake 突然丢了是插件坏了。这里把原因说出来。
        """
        if not isinstance(view, dict):
            return ""
        notes: List[str] = []
        if view.get("contract_stale"):
            age = view.get("contract_age_seconds")
            try:
                minutes = int(float(age) / 60) if age is not None else 0
            except (TypeError, ValueError):
                minutes = 0
            notes.append(
                f"⚠️ 契约已过期 {minutes} 分钟（此刻状态不参与判断；"
                "门面现算的值不受影响）"
            )
        handshake = view.get("contract_handshake")
        if isinstance(handshake, dict) and handshake.get("ok") is False:
            problems = handshake.get("problems")
            count = len(problems) if isinstance(problems, list) else 0
            notes.append(f"⚠️ 契约握手校验未通过（{count} 项）")
        return "；" + "；".join(notes) if notes else ""

    def _facade_status_text(self) -> str:
        """门面（契约 v2 同进程只读接口）这一路的状态。

        单独一行是刻意的：读文件和走门面是**两条路**，一条坏了另一条可能还在，
        混成一句「联动正常」等于把「正在用哪条路」这件事藏起来——而排查时最需要
        知道的恰恰是这个。

        P2-09：先走一次 `_core_facade()`。它的存活探测会在 Core 热重载后自动断开
        旧对象并重连；面板显示的是**探测后的真实状态**，不是缓存里的旧结论。
        P2-12：on 模式的措辞说准确——是「主动消息只走门面、不读 state.json」，
        而不是假装门面连不上时还有文件回退。
        """
        mode = str(getattr(self.cfg, "use_core_facade", "auto") or "auto").lower()
        if mode == "off":
            return "门面：已关闭（use_core_facade=off，与 1.27.38 行为一致）"
        try:
            SocialEngine._core_facade(self)  # 触发存活探测 / 热重载后自动重连（P2-08/P2-09）
        except Exception as exc:
            logger.debug(f"[autonomous_social] 状态页刷新门面状态失败: {exc}")
        info = core_facade.status()
        if info.get("connected"):
            caps_list = list(info.get("capabilities") or [])
            caps = "、".join(caps_list) or "（无）"
            # `user` 是 Core 2.29 起新增的子能力：有它，称呼/好感/说过的话（以及她
            # 自己的名字 identity）才是门面直给的；没有就仍然读 state.json。
            # 主动消息能不能叫出名字，第一眼就能在这里看出来。
            caller = "；主动消息的上下文改由 Core 直接给"
            if "user" in caps_list:
                caller += "（含称呼/好感/说过的话）"
            alive = info.get("alive")
            stale = ""
            if alive is False:
                stale = "；⚠️ 存活探测未通过（Core 可能刚重载），已触发重连"
            return (
                f"✅ 门面：已连接（Core API v{info.get('api_version')}；能力：{caps}）"
                + caller
                + stale
            )
        reason = str(info.get("reason") or "还没查过")
        if mode == "on":
            return (
                f"❌ 门面：未连接（{reason}）；use_core_facade=on：主动消息只走门面、"
                "不读 state.json（不会静默退回文件）"
            )
        return f"⚠️ 门面：未连接（{reason}）；已退回读 state.json"

    def _provider_status_text(self) -> str:
        """主动消息用哪个模型，以及**配的专供 ID 到底能不能解析**（P3-10）。

        不说的后果很具体：那一行会是「跟会话走」，而实际行为是「本轮不开口」——
        用户以为模型选错了，实际是 ID 打错了、而插件按设计静默不发。docstring 一直
        承诺「一个都取不到时必须说出来」，实现却只回显配置；现在接生成器的
        `proactive_provider_health()`（provider-config 提供，注意它保证不抛）做预检，
        明确报 N/M 可用；拿不到这个方法时退回旧的只回显文案。
        """
        health_fn = getattr(self.generator, "proactive_provider_health", None)
        if callable(health_fn):
            try:
                health = health_fn()
            except Exception as exc:
                logger.debug(f"[autonomous_social] provider 预检失败（退回回显）: {exc}")
                health = None
            if isinstance(health, dict):
                detail = str(health.get("detail") or "").replace("\n", " ").strip()
                if detail:
                    return detail
                # 兼容只有数字没有 detail 的实现
                try:
                    total = int(health.get("total", 0) or 0)
                    usable = int(health.get("resolvable", 0) or 0)
                except (TypeError, ValueError):
                    total = usable = 0
                if total:
                    return f"模型：主动消息专用 → {usable}/{total} 可解析"
        ids = list(getattr(self.cfg, "proactive_provider_ids", []) or [])
        if not ids:
            return "模型：未指定专用模型，跟着当前会话的 provider 走"
        return "模型：主动消息专用 → " + " → ".join(ids)

    def startup_summary(self) -> List[str]:
        """启动时打一段只读配置摘要（v3.0.7）。

        升级后没人会主动去跑 /配置自检，而最容易踩的四个坑都在配置里：
        special_care_targets 没配（还按旧 UID 名单发，多角色共用同一 UID 会互相截胡）、
        group_targets 没配（多角色同群时谁先跑到谁发）、strict 开着（专供全失败就不发）、
        模型顺序写反。这里只读：不探活、不改配置、不写状态。
        """
        lines: List[str] = ["[ASC 配置摘要] 只读提示，不会改任何配置；细节跑 /配置自检"]
        try:
            raw_targets = getattr(self.cfg, "special_care_targets", None) or []
            targets = identity.parse_care_targets(raw_targets)
            legacy = [
                str(x) for x in (getattr(self.cfg, "special_care_uids", None) or [])
                if str(x).strip()
            ]
            if targets:
                lines.append(f"- special_care_targets：{len(targets)} 条（按角色/实例匹配）")
            elif legacy:
                lines.append(
                    f"- special_care_targets：未配置（仍按旧 UID 名单 {len(legacy)} 个；"
                    "多角色共用同一 UID 时谁先跑到谁发）"
                )
            else:
                lines.append(
                    "- special_care_targets：未配置，也没有旧 UID 名单（没有谁是特别关心）"
                )
        except Exception as exc:
            lines.append(f"- special_care_targets：读不出来（{exc}）")
        try:
            groups = [
                str(x) for x in (getattr(self.cfg, "group_targets", None) or [])
                if str(x).strip()
            ]
            if groups:
                lines.append(f"- group_targets：{len(groups)} 条")
                if not getattr(self.cfg, "allow_group_chat", False):
                    lines.append("  ⚠ 但 allow_group_chat 关着：群侧全停，绑定不生效")
            else:
                lines.append("- group_targets：未配置（多角色同群时谁先跑到谁发）")
        except Exception as exc:
            lines.append(f"- group_targets：读不出来（{exc}）")
        try:
            health_fn = getattr(self.generator, "proactive_provider_health", None)
            health = health_fn() if callable(health_fn) else {}
            if not isinstance(health, dict):
                health = {}
            ids = [str(x) for x in (health.get("ids") or []) if str(x).strip()]
            lines.append(
                "- strict_proactive_provider：true（专供全失败时不发，不回退会话模型）"
                if health.get("strict") else
                "- strict_proactive_provider：false（专供不可用会退回会话模型）"
            )
            lines.append(
                "- 主动模型顺序：" + " → ".join(" ".join(x.split()) for x in ids)
                if ids else "- 主动模型顺序：未指定（跟着当前会话的模型走）"
            )
        except Exception as exc:
            lines.append(f"- 模型：读不出来（{exc}）")
        try:
            on = bool(getattr(self.cfg, "memory_bridge_enabled", True))
            tools_on = bool(getattr(self.cfg, "memory_tools_enabled", True))
            lines.append(
                f"- 记忆桥：{'开启' if on else '关闭'}"
                f"（记忆工具 {'开启' if tools_on else '关闭'}）；"
                "对面桥是否接上，跑 /记忆联动自检"
            )
        except Exception as exc:
            lines.append(f"- 记忆桥：读不出来（{exc}）")
        return lines

    def _memory_status_text(self) -> str:
        """状态页【联动】的记忆桥一块（P2-07 / v3.0.1）：开关、发现、能力、实测结果分开报。

        「装了个寂寞」与「压根没装」必须能在面板上分开：优先用多行
        `memory_bridge.memory_status_text()`（带中文修复路径），拿不到再退单行的
        `status_text()`，最后才退 `status()/last_error()`。
        """
        enabled = bool(getattr(self.cfg, "memory_bridge_enabled", False))
        if not enabled:
            return "记忆：已关闭（memory_bridge_enabled=false）"
        # v3.0.0：桥自己会按开关、实连状态、最近读/写结果给出一份多行说明——
        # 「开关开了但对面没开桥/能力不兼容」在这份说明里是分开报的。以前这里只调
        # 旧版一行的 status_text()，装了但没接上和压根没装在面板上几乎一样。

        # v3.0.1：优先用多行诊断（memory_status_text）——把 ASC 自己的两个开关、发现状态、
        # 作用域读/搜索/写能力和最近一次实测结果分开报，并在没接上时给出中文修复路径。
        # 旧的单行 status_text 只在拿不到多行版时兜底。
        _detail = getattr(memory_bridge, "memory_status_text", None)
        if callable(_detail):
            try:
                _lines = str(
                    _detail(
                        getattr(self, "context", None),
                        enabled=True,
                        tools_enabled=bool(getattr(self.cfg, "memory_tools_enabled", False)),
                    ) or ""
                ).strip()
            except Exception as exc:
                logger.debug(f"[autonomous_social] memory_bridge.memory_status_text() 失败: {exc}")
                _lines = ""
            if _lines:
                # 面板是「- 」开头的单条，续行对齐两个空格，别把整段挤成一坨。
                return _lines.replace("\n", "\n  ")
        _scoped_text = getattr(memory_bridge, "status_text", None)
        if callable(_scoped_text):
            try:
                _lines = str(_scoped_text(enabled=enabled) or "").strip()
            except Exception as exc:
                logger.debug(f"[autonomous_social] memory_bridge.status_text() 失败: {exc}")
                _lines = ""
            if _lines:
                return _lines.replace("\n", "\n  ")
        bridge = None
        try:
            bridge = SocialEngine._memory_bridge(self)  # 会按 TTL 重试，见该方法
        except Exception as exc:
            logger.debug(f"[autonomous_social] 解析记忆桥失败: {exc}")
        text_fn = getattr(memory_bridge, "status_text", None)
        if callable(text_fn):
            try:
                line = str(text_fn(enabled=True) or "").strip()
            except Exception as exc:
                logger.debug(f"[autonomous_social] memory_bridge.status_text() 失败: {exc}")
                line = ""
            if line:
                return line
        status_fn = getattr(memory_bridge, "status", None)
        if callable(status_fn):
            try:
                info = status_fn()
            except Exception as exc:
                logger.debug(f"[autonomous_social] memory_bridge.status() 失败: {exc}")
                info = None
            if isinstance(info, dict):
                state = str(info.get("state") or "").strip()
                reason = str(info.get("reason") or info.get("last_error") or "").strip()
                if bridge is not None and state in ("", "connected", "resolved"):
                    return "✅ 记忆：已连接（memory_companion）"
                labels = {
                    "missing": "未安装 memory_companion",
                    "disabled": "对面关闭了记忆桥（private_companion_bridge.enabled=false）",
                    "unresolved": "还没解析到（对面可能还没加载完）",
                    "error": "连接失败",
                }
                label = labels.get(state, state or "未连接")
                if reason:
                    return f"⚠️ 记忆：{label}：{reason}"
                return f"⚠️ 记忆：{label}"
        if bridge is not None:
            return "✅ 记忆：已连接（memory_companion）"
        last = ""
        try:
            last = str(memory_bridge.last_error() or "").strip()
        except Exception:
            last = ""
        if last:
            return f"⚠️ 记忆：未连接（{last}）"
        return "⚠️ 记忆：未连接（memory_companion 未安装，或对面没开桥接）"

    def _per_bot_status_text(self) -> str:
        """按角色分行：念头、冷却、发送、熔断、退避各自一格。

        状态页原来是一锅粥——多 Bot 装了等于看不出任何一个角色的真实情况，
        而「哪个角色坏了」恰恰是排查时要的第一眼。
        """
        # 走 _bot_items()：非 dict 的 bot 条目（手改/旧版残留）在这里必须被滤掉，
        # 否则 `(bot or {}).get(...)` 对字符串/列表条目照样抛 AttributeError，
        # 面板整段变成「获取状态失败」。
        bot_rows = self._bot_items()
        if not bot_rows:
            return "（还没有角色记录）"
        now = self._time()
        self._refresh_clocks()
        lines: List[str] = []
        # v3.0.0：每个角色的人数与念头都按「账号 + 实例 + 人格」的权威视图统计，
        # 否则多实例账号在面板上永远是「0 人」，而私聊明明在发生。
        rows_by_bid: Dict[str, List[Tuple[str, str, Dict[str, Any]]]] = {}
        for _rb, _rp, _ru, _rec in self._user_rows():
            rows_by_bid.setdefault(_rb, []).append((_rp, _ru, _rec))
        for bid, bot in bot_rows[:8]:
            user_rows = rows_by_bid.get(bid, [])
            groups = bot.get("groups") if isinstance(bot.get("groups"), dict) else {}
            hot = 0
            last_send = 0.0
            streak = 0
            gap_left = 0.0
            for _platform, uid, u in user_rows:
                try:
                    hot += 1 if _num(u.get("urge", 0.0) or 0.0) >= desire.FIRE_THRESHOLD else 0
                    last_send = max(last_send, _num(u.get("last_sent", 0) or 0))
                    streak = max(streak, int(_num(u.get("no_reply_streak", 0) or 0)))
                except (TypeError, ValueError):
                    continue
                # P3-11：面板原来用全局 min_gap_minutes 一刀切，但真实闸门是按关系档
                # 和「特别关心」分开算的（_gap_left）。于是面板常显示「可以开口了」，
                # 真到发送却被档位闸挡住——用户会以为插件坏了。这里取所有用户里
                # 最长的剩余冷却，与真实闸门同一口径。
                try:
                    _tier = self._tier_of(bid, str(uid), u, None, now)[0]
                    gap_left = max(
                        gap_left,
                        self._gap_left(
                            u, _tier, now,
                            special_care=SocialEngine._special_care_now(
                                self, str(uid), u
                            ),
                        ),
                    )
                except Exception:
                    pass
            when = self._stamp_text(last_send, bid) if last_send else "还没发过"
            left = "—"
            if last_send:
                left = f"{int(gap_left / 60)} 分钟后" if gap_left > 0 else "可以开口了"
            label = self._bot_label(bid)
            persona = self._last_persona.get(bid, "") or "（没读到人设）"
            slot = self._breaker_slot(bid)
            breaker = (
                f"熔断{int(max(0.0, float(slot.get('until', 0.0)) - now) / 60)}分"
                if float(slot.get("until", 0.0) or 0.0) > now else "正常"
            )
            lines.append(
                f"  {label}：{len(user_rows)} 人 / {len(groups)} 群｜人设 {persona}｜"
                f"念头够了 {hot} 人｜冷落最多 {streak} 次｜上次发送 {when}"
                f"（{left}）｜发送 {breaker}"
            )
        return "\n".join(lines)

    def _send_status_text(self) -> str:
        """各角色发送通道健康度。熔断是 per-bot 的，混成一句会看不出是哪一路坏了。"""
        lines: List[str] = []
        for bid, slot in sorted(self._send_breaker.items()):
            left = max(0.0, float(slot.get("until", 0.0)) - self._time())
            streak = int(slot.get("streak", 0) or 0)
            if left > 0:
                lines.append(
                    f"{self._bot_label(bid)} ⚠️ 熔断中（还剩 {int(left / 60)} 分钟，"
                    f"连着 {streak} 次发不出去，已停止生成以免白烧 token；"
                    f"最后一次错误：{slot.get('err') or '未知'}）"
                )
            elif streak:
                lines.append(f"{self._bot_label(bid)} ⚠️ 上次发送失败过（连续 {streak} 次）")
        return "；".join(lines) or "✅ 发送正常"

    def _note_cross_role_release(self, bid: str, uid: str, ts: float) -> None:
        """v3.0.9：只读计数——「另一个角色找另一个人」在本轮被放行了多少次。

        用户担心的是「会不会几个角色同时来找我」。这里只记账、只展示，
        不参与任何闸门判定，也不改发送节奏。
        """
        try:
            rec = self._m.get("cross_role_release")
            if not isinstance(rec, dict):
                rec = {"count": 0, "last": None}
                self._m["cross_role_release"] = rec
            last = rec.get("last")
            if isinstance(last, dict):
                _b = str(last.get("bid") or "")
                _u = str(last.get("uid") or "")
                _t = _num(last.get("ts") or 0.0)
                if _b and _u and _b != str(bid or "") and _u != str(uid or ""):
                    rec["count"] = int(_num(rec.get("count", 0) or 0)) + 1
                    rec["gap"] = round(max(0.0, float(ts) - _t), 1)
            rec["last"] = {"bid": str(bid or ""), "uid": str(uid or ""), "ts": float(ts)}
        except Exception as exc:
            logger.debug(f"[autonomous_social] 跨角色放行计数失败: {exc}")

    def _metrics_text(self) -> str:
        """运行指标：回答「她到底跑起来没、卡在哪」。

        状态页原来只有「心跳：每 8~15 分钟一次」这种静态说明，于是「没触发」时
        分不清是没到时间、provider 取不到、用户被隔离、模型否决、平台失败，
        还是后台循环压根没跑。这里把上一次心跳的时间与每一步的人数写出来，
        一眼就能定位到是哪一步之后就不再往下走。

        口径纪律（v1.28.8）：凡是从 state.json 的 `_runtime` 接回来的累计量都写
        「历史累计」，凡只活在本进程的都写「本次运行」。「最后心跳」这种 `last_*`
        不从盘上接，所以它一定属于本次运行——标出来是为了让它旁边的累计数字
        不再被误读。
        """
        m = self._m
        now = self._time()
        # dry-run 也算「跑过了」：启动后 3 秒那次就是给部署验证用的，
        # 那时候主循环还在睡第一个心跳间隔，不该显示成「还没跑过」
        hb_at = _num(m.get("last_heartbeat") or 0.0)
        dry_at = _num(m.get("dry_run_at") or 0.0)
        last_run = hb_at or dry_at
        if not last_run:
            return "⏳ 后台循环还没跑过第一轮（启动后会先等一个心跳间隔）"
        since_hb = now - _num(last_run)
        stale = since_hb > (self.cfg.heartbeat_max_minutes * 60 * 2)
        hb = _ago_text(last_run, now)
        # 标「本次运行」不是啰嗦：`last_*` 不从 state.json 接回（见 __init__），
        # 所以它只可能是这次进程的。可它旁边紧挨着的是跨重启的累计数字，
        # 不标清楚就会被读成「这台机器一直在跑」。
        if hb_at:
            hb_line = f"最后心跳（本次运行）：{hb}"
        else:
            hb_line = f"最后心跳：本次运行还没跑过心跳，只跑过启动自检（{hb}）"
        if stale:
            hb_line += "（⚠️ 超过两个心跳间隔还没跑，后台循环可能卡住了）"
        settled = _num(m.get("last_settled") or 0.0)
        settle_txt = (
            f"{_ago_text(settled, now)}，{m.get('last_settled_users', 0)} 人"
            if settled > 0 else "还没结算过"
        )
        # 自检会把 `last_settled` 改写成「刚刚」，于是「上一次真实心跳什么时候结算的」
        # 只能从 `prev_settled`（dry_run 覆盖前存下来的那一刻）看。没有就不写。
        prev_settled = _num(m.get("prev_settled") or 0.0)
        prev_txt = (
            f"；自检前那次心跳结算：{_ago_text(prev_settled, now)}"
            if prev_settled > 0 else ""
        )
        last_sent = _num(m.get("last_sent") or 0.0)
        sent_txt = "本次运行还没发出去过" if last_sent <= 0 else (
            f"{_ago_text(last_sent, now)}"
            f"（{self._stamp_text(last_sent, self._single_bot_id())}）"
        )
        sent_run = int(_num(m.get("sent_run", 0) or 0))
        total_sent = int(_num(m.get("sent_total", 0) or 0))
        rounds_run = int(_num(m.get("rounds_run", 0) or 0))
        rounds_total = int(_num(m.get("rounds", 0) or 0))
        nxt = int(max(0, (self.cfg.heartbeat_min_minutes * 60) - since_hb) / 60)
        lines = [
            hb_line,
            f"最后结算：{settle_txt}{prev_txt}｜念头够了 {m.get('last_ready', 0)} 人"
            f"｜候选 {m.get('last_candidate', 0)} 个",
            f"最后发送：{sent_txt}",
            # 这一行是用户要的：「这次起来到底发了几条」。`sent_total` 是跨重启累计，
            # 光看它分不清「刚发了 900 条」和「上辈子发过 900 条、今天一条没有」。
            f"本进程发送：{sent_run} 条（只算这次启动之后；历史累计 {total_sent} 条）",
            f"心跳轮数：本进程 {rounds_run} 轮｜历史累计 {rounds_total} 轮（含重启前）",
        ]
        fail = str(m.get("last_failure") or "")
        if fail:
            lines.append(f"最后卡住：{fail}")
        # 「没发出去」要分清三种，混成一个数就看不出是哪道防线在起作用
        vetoed = int(_num(m.get("veto_total", 0) or 0))
        if vetoed:
            lines.append(
                f"模型否决：历史累计 {vetoed} 次（她说此刻不该找这个人——由头留着，"
                f"下轮状态变了还可以说）"
            )
        rejected = int(_num(m.get("rejected_total", 0) or 0))
        if rejected:
            lines.append(
                f"验收拦下：历史累计 {rejected} 条（这由头她驾驭不了，已消耗；"
                f"念头保留，下轮还能再试）"
            )
            last_rej = str(m.get("last_rejected") or "")
            if last_rej:
                lines.append(f"  最近一条被拦的是：{last_rej[:60]}")
        # v3.0.8：重写次数要能看见，否则「被拦了但补了一版」和「被拦了直接放弃」
        # 在面板上一模一样。
        remedy = int(_num(m.get("remedy_total", 0) or 0))
        if remedy:
            lines.append(
                f"被拦后重写：本次运行 {remedy} 次（软内容闸拦下后带着原因重生成，"
                f"不是硬塞同一句）"
            )
        # v3.0.9：用户问「几个角色会不会一起找我」。只报事实，不加闸。
        _cr = m.get("cross_role_release")
        if isinstance(_cr, dict) and int(_num(_cr.get("count", 0) or 0)) > 0:
            _cr_last = _cr.get("last") or {}
            _cr_gap = _cr.get("gap")
            _cr_tail = f"，与上一条相隔 {_cr_gap} 秒" if _cr_gap is not None else ""
            lines.append(
                f"本轮不同角色放行：{int(_num(_cr.get('count', 0) or 0))} 次"
                f"（最近一次角色 {_cr_last.get('bid') or '?'} → 目标 "
                f"{_cr_last.get('uid') or '?'}{_cr_tail}；只计数，不影响发送）"
            )
        else:
            lines.append(
                "本轮不同角色放行：0 次（还没有出现「另一个角色同时找另一个人」）"
            )
        # 没发出去的都去了哪：按理由分组。这是唯一能回答「这一轮为什么一条都没发」
        # 的地方——以前只知道总数，调阈值全凭感觉。
        #
        # 口径必须分开：`blocked_reasons` 从 state.json 的 `_runtime` 接回、跨重启
        # 只增不减，`blocked_reasons_run` 随启动清零。以前把累计那张表当「近 N 轮」
        # 展示，于是重启十次之后「安静时段 900 次」还挂在那里，看着像刚刚发生。
        run_blocked = m.get("blocked_reasons_run") or {}
        hist_blocked = m.get("blocked_reasons") or {}
        has_run_block = isinstance(run_blocked, dict) and bool(run_blocked)
        has_hist_block = isinstance(hist_blocked, dict) and bool(hist_blocked)
        if has_run_block or has_hist_block:
            lines.append("没发出去的去向（两个口径分开看，别混）：")
            if has_run_block:
                total_run = sum(int(_num(v or 0)) for v in run_blocked.values())
                lines.append(f"  本次运行 {total_run} 次（这次启动以来）：")
                for cat, cnt in sorted(
                    run_blocked.items(), key=lambda kv: -_num(kv[1] or 0)
                )[:6]:
                    lines.append(f"    {cat}：{int(_num(cnt))} 次")
            if has_hist_block:
                total_blocked = sum(int(_num(v or 0)) for v in hist_blocked.values())
                lines.append(f"  历史累计 {total_blocked} 次（含重启前，不是「近 N 轮」）：")
                for cat, cnt in sorted(
                    hist_blocked.items(), key=lambda kv: -_num(kv[1] or 0)
                )[:8]:
                    lines.append(f"    {cat}：{int(_num(cnt))} 次")
        # 关系档位与「多久没回」
        tier_rows = []
        for bid in sorted(self.state.data.get("bots", {})):
            for uid, u in (self.state.bot(bid).get("users") or {}).items():
                gap_h = u.get("reply_gap_hours")
                if gap_h is None:
                    continue
                tier_rows.append(f"  {uid}：上次联系时 TA 已 {gap_h} 小时没回")
        if tier_rows:
            lines.append("对方多久没回（记在主动发送那一刻）：")
            lines.extend(tier_rows[:8])
            if len(tier_rows) > 8:
                lines.append(f"  ……另有 {len(tier_rows) - 8} 人")
        cleaned = int(_num(self.state.data.get("_sanitized_users", 0) or 0))
        if cleaned:
            lines.append(
                f"正文清洗：已洗过 {cleaned} 个用户（之前录进过框架注入内容，"
                "升级后不会再有）"
            )
        if nxt > 0:
            lines.append(f"预计下一轮：约 {nxt} 分钟后")
        return "\n".join(lines)

    def _gate_text(self) -> str:
        """最近 24 小时被闸门拦下的原因码排行，给 /自主社交状态 用。

        为什么单独成段、不塞进 _metrics_text：那边在「后台循环还没跑过第一轮」时会
        提前 return 一整句提示，新装的引擎永远走不到后面的段落；而原因码恰恰是排障
        第一眼要看的东西，不能跟着指标一起被跳过。所以这里只负责拼文本，挂不挂由
        status_text 决定。
        展示失败一律 fail-open：返回空串，整页状态照常出，不能因为统计坏了看不到状态。
        """
        try:
            gr = self.gate_report()
        except Exception as exc:  # 展示失败不能把整页状态带崩
            logger.debug(f"[autonomous_social] 原因码汇总失败（跳过展示）: {exc}")
            return ""
        if not isinstance(gr, dict):
            return ""
        top = gr.get("top") or []
        _st_lines = self._same_target_lines(gr)
        if not top and not _st_lines:
            return ""
        lines = []
        win = gr.get("window_hours", GATE_REPORT_HOURS)
        tot = int(_num(gr.get("total_today", 0)))
        lines.append(f"最近 {win} 小时拦下的原因码（今天累计 {tot} 次）：")
        for row in top[:8]:
            try:
                code, cnt = str(row[0]), int(_num(row[1]))
            except (IndexError, TypeError, ValueError):
                continue
            lines.append(f"    {code}：{cnt} 次")
        rec = gr.get("recent") or []
        last = rec[-1] if rec and isinstance(rec[-1], dict) else {}
        lt = str(last.get("text") or "")
        if lt:
            lines.append(f"  最近一条：{lt[:50]}")
        lines.extend(_st_lines)
        return "\n".join(lines)

    def _boot_text(self) -> str:
        """「本次运行多久了」——面板顶上的时间参照物。

        重启后 state.json 里还躺着上一轮的 `last_*` 与累计计数。没有起点的话，
        「最后心跳 3 分钟前」可能是上一个进程留下的，读起来像刚跑过。
        """
        boot = _num(self._m.get("boot_at") or 0.0)
        if boot <= 0:
            return ""
        uptime = max(0.0, self._time() - boot)
        if uptime < 60:
            span = "不到 1 分钟"
        elif uptime < 3600:
            span = f"{int(uptime / 60)} 分钟"
        elif uptime < 86400:
            span = f"{uptime / 3600:.1f} 小时"
        else:
            span = f"{uptime / 86400:.1f} 天"
        return f"{span}（{self._stamp_text(boot)} 启动）"

    def _core_intimacy_capability(self) -> str:
        """Core 门面有没有 `intimacy` 能力——这是「ccb 兼容性」唯一的硬证据。

        不拿版本号猜：门面没连上时「旧版 Core」和「Core 没起来」在用户眼里是
        同一种症状，都只能让面板去看 state.json 的静态字段。
        """
        try:
            facade = self._core_facade()
        except Exception:
            facade = None
        if facade is None:
            return "Core 门面未连接，只能读 state.json（落盘后就不再更新的静态字段）"
        # `capabilities()` 是门面唯一的版本谈判方式（API_VERSION 只加不改），
        # 统一走 `core_facade.has_capability`，别在调用点各写一份 `in list`。
        if core_facade.has_capability(facade, "intimacy"):
            return "Core 门面具备 intimacy 能力（能按需读到场景 / 亲近欲）"
        return "Core 门面没有 intimacy 能力（Core < 2.28.6），只能读 state.json 的静态字段"

    def _ccb_want_line(self, bid: str, uid: str) -> str:
        """Core 门面给的「她这会儿想不想」（只有 ccb_proactive 开着才有那句）。

        场景中返回空：她正在那一场里，不该再发一条「想要了」打断。
        门面不可用 / 老 Core / 抛异常 → 空串，行为与 1.28.10 一致。
        """
        try:
            facade = self._core_facade()
        except Exception:
            return ""
        if facade is None:
            return ""
        _, route = SocialEngine._core_route(self, bid, uid)
        if not route.role_id:
            return ""
        data = core_facade.intimacy(facade, route.role_id, str(uid or ""))
        if not isinstance(data, dict) or not data:
            return ""
        if data.get("in_scene"):
            return ""
        return str(data.get("want_line") or "").strip()

    def _probe_ccb_proactive(self, bid: str, uid: str) -> str:
        """能确认才说：门面的 `intimacy()` 只有 `ccb_proactive` 开着才会给「想不想」那句。

        空串代表「它没给我」——可能是关着，也可能是她这会儿没那个心思，分不清，
        所以只报确认到的那一种。没有具体 uid 时不问（门面 API 是按人取的）。
        """
        if not bid or not uid:
            return ""
        try:
            facade = self._core_facade()
        except Exception:
            facade = None
        if facade is None:
            return ""
        fn = getattr(facade, "intimacy", None)
        if not callable(fn):
            return ""
        try:
            _, route = SocialEngine._core_route(self, bid, uid)
            data = fn(route.role_id, str(uid)) if route.role_id else None
        except Exception:
            return ""
        if isinstance(data, dict) and str(data.get("want_line") or "").strip():
            return "- ccb_proactive：开着（Humanoid Core 门面给出了「她这会儿想不想」那句）"
        return ""

    def _intimacy_capability_line(self) -> str:
        """能力/配置侧的一行：本插件「想要了」通道的门槛 + 门面兼容性。"""
        aff = getattr(self.cfg, "intimacy_affection_min", 70)
        rise = getattr(self.cfg, "intimacy_libido_rise", 6.0)
        cool = getattr(self.cfg, "intimacy_cooldown_hours", 48)
        return (
            f"- 能力：想要了通道＝好感≥{aff}、亲近欲比基线涨≥{rise:g}、"
            f"同一人 {cool} 小时内只问一次（够不够由 Core 的 ccb 判定，这里只报门槛）；"
            f"{self._core_intimacy_capability()}"
        )

    @staticmethod
    def _any_ccb_user(root: Dict[str, Any], bid: str) -> bool:
        """这套部署的 state.json 里有没有任何人带 ccb 字段。

        只用来决定「要不要显示能力段」：读不到具体对话者时，至少确认 Core 在记
        这条线。扫描有上限——状态页是给人看的，不该为它把上千用户全走一遍。
        """
        roles = root.get("roles") if isinstance(root, dict) else None
        if not isinstance(roles, dict):
            return False
        role_ids = [bid] if bid and bid in roles else []
        if not role_ids:
            role_ids = list(roles)[:8]
        for rid in role_ids:
            role = roles.get(rid)
            if not isinstance(role, dict):
                continue
            users = role.get("users")
            if not isinstance(users, dict):
                continue
            for user in list(users.values())[:800]:
                if _ccb_present(user):
                    return True
        return False

    def _intimacy_person_text(self, snap: Dict[str, Any], bid: str = "",
                              uid: str = "") -> str:
        """带具体对话者的【亲密】段：场景、亲近欲、历史、余韵。"""
        now = self._time()
        lines = [
            "【亲密】她这会儿的亲密状态（读自 Humanoid Core 落盘的 state.json；"
            "Core 不写盘时这里会是上一次落盘的样子）"
        ]
        stage = int(_num(snap.get("ccb_stage", 0) or 0))
        satisfy = _num(snap.get("ccb_satisfy", 0) or 0)
        turns_raw = snap.get("ccb_turns")
        has_turns = turns_raw is not None
        turns = int(_num(turns_raw or 0))
        if stage > 0:
            scene = f"进行中 · 阶段 {stage} · 满足 {satisfy:g}/100"
            if has_turns:
                scene += f" · 今日 {turns} 次"
        else:
            scene = "这会儿不在场景里"
            if has_turns and turns > 0:
                scene += f"（今日 {turns} 次）"
        lines.append(f"- 场景：{scene}")
        libido = snap.get("libido")
        if libido is not None:
            lib = _num(libido)
            line = f"- 亲近欲：{lib:g}/50"
            base_libido = snap.get("base_libido")
            if base_libido is not None:
                base = _num(base_libido)
                diff = lib - base
                if abs(diff) >= 0.5:
                    line += (
                        f"（基线 {base:g}，比平时{'高' if diff > 0 else '低'} "
                        f"{abs(diff):g}）"
                    )
                else:
                    line += f"（基线 {base:g}，跟平时差不多）"
            else:
                line += "（Core 没给基线）"
            lines.append(line)
        last_at = _num(snap.get("ccb_last_at") or 0.0)
        done = int(_num(snap.get("ccb_done_count") or 0))
        bits: List[str] = []
        if last_at > 0:
            bits.append(f"上次 {_ago_text(last_at, now)}")
        if done > 0:
            bits.append(f"一共 {done} 次")
        if bits:
            lines.append("- 历史：" + " · ".join(bits))
        until = _num(snap.get("ccb_aftercare_until") or 0.0)
        if until > now:
            lines.append(
                f"- 余韵：还剩 {max(0, int((until - now) / 60))} 分钟（刚收场，"
                f"这会儿人还是软的）"
            )
        probed = self._probe_ccb_proactive(bid, uid)
        if probed:
            lines.append(probed)
        lines.append(self._intimacy_capability_line())
        return "\n".join(lines)

    def _intimacy_capability_text(self, bid: str = "", uid: str = "") -> str:
        """拿不到具体对话者的 ccb 数据时，只给能力/配置侧——不拿别人的数字充数。"""
        lines = [
            "【亲密】（没有具体对话者：只报能力与配置，不显示任何人的数字）",
            self._intimacy_capability_line(),
        ]
        probed = self._probe_ccb_proactive(bid, uid)
        if probed:
            lines.append(probed)
        lines.append(
            "- ccb_proactive：是 Humanoid Core 侧的总开关，本插件读不到它的配置；"
            "关着时 Core 不会把「想不想」外传，本插件也就不会据此主动问"
        )
        lines.append("- 想看具体状态：在私聊里发本指令（拿得到对话者 ID 时才带场景/亲近欲）")
        return "\n".join(lines)

    def _intimacy_text(self, bid: str = "", uid: str = "") -> str:
        """【亲密】段的入口：有 ccb 数据才出，没有就整段不出。

        三条纪律：
        1. 只读 Humanoid Core 写进 state.json 的用户级字段（ccb_* 与
           mood.libido/base_libido），本插件不推算、不编数字；
        2. `ccb 关闭` / 没装 Core / 老版本 Core 时**一个字都不加**——面板与以前
           逐字等价。这三件事在 state.json 里长得一样（都没有 ccb 键），所以只认
           「已经有数据」这一种证据；
        3. 有具体 uid 就报那个人的状态；没有就退回能力/配置，绝不拿别人顶替。

        P2-12：on 模式只走门面，本段不读 state.json（ccb 状态没有门面入口，故整段不显示）。
        """
        if SocialEngine._facade_only(self):
            return ""
        root = SocialEngine._read_core_root(self)
        if not root:
            return ""
        bid = str(bid or "")
        uid = str(uid or "")
        snap = None
        if bid and uid:
            try:
                snap = SocialEngine._core_snapshot(self, bid, uid, root=root)
            except Exception:
                snap = None
        if isinstance(snap, dict) and _ccb_present(snap):
            return self._intimacy_person_text(snap, bid=bid, uid=uid)
        if self._any_ccb_user(root, bid):
            return self._intimacy_capability_text(bid, uid)
        return ""

    def _signals_status_text(self) -> str:
        """写回 Core 的信号。写不进去要说出来——原来静默，表现是两边像没装。"""
        err = ""
        try:
            err = str(self.signals.last_error() or "")
        except Exception as exc:
            err = str(exc)
        if err:
            return f"❌ 写入失败：{err}（Core 那边会一直报「没对接」）"
        return "正常（被冷落计数与刚主动联系过谁）"

    def _persona_mismatch_note(self, root: Dict[str, Any], matched: set) -> str:
        """Core 排日程用的 persona 与会话里实际生效的 persona 对不上时给一句说明。

        契约里 persona 的用途写得很明白：让社交层确认两边用的是同一个人。以前读进来
        就丢，于是角色配错了也照样报「联动正常」——两个插件各演各的，还看不出来。
        """
        problems: List[str] = []
        for bid in sorted(matched)[:5]:
            try:
                view = self.core.bot_self_state(bid, root=root)
            except Exception:
                view = None
            core_persona = str((view or {}).get("persona") or "").strip()
            if not core_persona:
                continue
            local = str(self._last_persona.get(bid, "") or "").strip()
            if local and local != core_persona:
                problems.append(f"{bid}：Core 侧「{core_persona}」vs 会话侧「{local}」")
        return "；".join(problems)

    def _llm_status_text(self) -> str:
        """LLM 调用健康度。退避中要一眼看见，而不是只翻日志。"""
        gen = self.generator
        notes: List[str] = []
        for scope, until in sorted(getattr(gen, "_llm_skip_until", {}).items()):
            try:
                left = float(gen.llm_backoff_remaining(scope))
            except Exception:
                left = 0.0
            if left > 0:
                notes.append(f"{scope} 暂停中（还剩 {int(left // 60)} 分钟）")
        if notes:
            return "⚠️ LLM 连续失败，暂停调用中：" + "；".join(notes)
        worst = 0
        for scope, n in sorted(getattr(gen, "_llm_fail_streak", {}).items()):
            if int(n or 0) > worst:
                worst = int(n or 0)
        if worst:
            return f"⚠️ LLM 上次失败过（连续 {worst} 次）"
        bad = [f"{self._bot_label(b)} {v}" for b, v in sorted(self._last_llm_error.items()) if v]
        if bad:
            return "⚠️ 上次 LLM 异常：" + "；".join(bad)
        return "✅ LLM 调用正常"

    async def _persona_by_role_text(self) -> str:
        """按角色列出主动消息实际会用到的 AstrBot 人格。

        人格是按目标会话的 umo 解析的，所以这里取每个角色最近互动过的那个会话作代表；
        同一角色的不同会话如果绑了不同人设，这里会跟着变。
        """
        bot_rows = self._bot_items()
        if not bot_rows:
            return "  暂无角色记录（还没人私聊过 bot）"
        # v3.0.0：代表会话从权威用户视图里挑。记录现在按「账号 + 实例 + 人格」分层，
        # 裸读扁平 users 在升级后会读到空表，所有角色一律显示「无法判定」。
        rows_by_bid: Dict[str, List[Dict[str, Any]]] = {}
        for _rb, _rp, _ru, _rec in self._user_rows():
            rows_by_bid.setdefault(_rb, []).append(_rec)
        lines: List[str] = []
        for bid, _bot in bot_rows[:8]:
            users = rows_by_bid.get(bid, [])
            rep_umo = ""
            rep_ts = -1.0
            for u in users:
                umo = str(u.get("umo", "") or "")
                if not umo:
                    continue
                try:
                    ts = _num(u.get("last_seen", 0) or 0)
                except (TypeError, ValueError):
                    ts = 0.0
                if ts > rep_ts:
                    rep_ts, rep_umo = ts, umo
            if not rep_umo:
                lines.append(f"  · {bid}：没有可用的会话来源，无法判定")
                continue
            name, _ = await self._persona(rep_umo, bid)
            lines.append(f"  · {bid}：{name or '未取到人设（用插件默认口吻）'}")
        if len(bot_rows) > 8:
            lines.append(f"  …另有 {len(bot_rows) - 8} 个角色未列出")
        return "\n".join(lines)

    def _bot_label(self, bid: str) -> str:
        """把 bot 的账号配上它此刻的人设名，一眼看出是哪个角色在社交。

        人设名取自最近一次用到的缓存（发过主动消息或看过状态后就有）；拿不到就只回账号。
        """
        name = str(self._last_persona.get(bid, "") or "").strip()
        if name and name != bid:
            return f"{name}·{bid}"
        return bid

    def urge_panel_text(self, limit: int = 6) -> str:
        """列出此刻念头最重的几个人（状态面板用）。"""
        now = self._time()
        rows: List[Tuple[str, str, float, float, str, float, Dict[str, Any]]] = []
        # v3.0.0：念头面板走权威用户视图（含实例桶与人格共享记录），
        # 不再只数旧版扁平表——否则升级后这里永远是「还没有用户记录」。
        for bid, _platform, uid, u in self._user_rows():
            try:
                urge = _num(u.get("urge", 0) or 0)
                interest = _num(u.get("interest", 0) or 0)
            except (TypeError, ValueError):
                continue
            rows.append((
                bid, uid, urge, interest,
                str(u.get("pending_result", "") or ""),
                _num(u.get("last_seen", 0) or 0),
                u,
            ))
        if not rows:
            return "  还没有用户记录（没人说过话，也没播种进来任何人）"
        rows.sort(key=lambda x: -x[2])
        lines: List[str] = []
        for bid, uid, urge, interest, pend, seen, u_record in rows[:limit]:
            hours = (now - seen) / 3600.0 if seen else 0.0
            state = {"waiting": "等回复中", "replied": "接了话", "ignored": "没接话"}.get(pend, "")
            bar = "★想说" if urge >= desire.FIRE_THRESHOLD else ""
            lines.append(
                f"  · {uid}（{self._bot_label(bid)}）念头 {urge:.2f}/{desire.FIRE_THRESHOLD:.0f}"
                f" 在意 {interest:.2f} 多久没说话 {hours:.1f}h {state}{bar}"
                f"{self._thread_mark(bid, uid, now, u_record)}"
            )
        if len(rows) > limit:
            lines.append(f"  …另有 {len(rows) - limit} 人未列出")
        return "\n".join(lines)

    def _thread_mark(self, bid: str, uid: str, now: float,
                     u: Optional[Dict[str, Any]] = None) -> str:
        """状态面板上标出「话正断着 / 还挂着哪件没回访的事 / 对方沉默多久」。

        沉默与几个窗口一律用同一套来源算：以前这里自己算一份、选人那里算另一份，
        两边单位还不一样（分钟 vs 秒），面板那列会静默永远空白。

        v3.0.0：面板只读。原来这里调 `state.user(bid, uid)`，在账号有多个实例桶时
        会**新建**一个空平台桶和一个默认用户记录——看一次面板就把账本写脏，显示的
        数字也不再是那个人真实的数。现在优先用调用方已经拿到的记录，退路也只查不建。
        """
        if not isinstance(u, dict):
            find_user = getattr(self.state, "find_user", None)
            u = find_user(bid, uid) if callable(find_user) else None
        if not isinstance(u, dict):
            return ""
        bits: List[str] = []
        # v4.0.0：这里以前写「回避中」。沉默已经不再停发，只是放慢节奏，
        # 再叫「回避」会让主人以为她生气了——改成把天数念出来，说明是「放慢中」。
        _silent_days = SocialEngine.silent_giveup_days(self, u, now)
        if _silent_days:
            bits.append(f"｜对方已 {int(_silent_days)} 天没开口（放慢中）")
        last_said = self._last_said(u)
        probe, presence, ceiling, context, continue_after, continue_max = self._thread_windows()
        if (self.cfg.followup_enabled or continue_max > 0) and last_said > 0:
            silence = now - last_said          # 秒
            # 上界取两者较大的：接话窗口（默认 12 小时）比追问窗口（默认 180 分钟）长得多，
            # 只按追问上界算的话，「她回完、对方消失」这一段在面板上永远不显示。
            if min(probe, presence) <= silence <= max(ceiling, continue_max):
                kind, _ = thread_reason(
                    u,
                    now,
                    probe_after_seconds=probe,
                    presence_after_seconds=presence,
                    max_seconds=ceiling,
                    context_seconds=context,
                    presence_floor_seconds=presence,
                    continue_after_seconds=continue_after,
                    continue_max_seconds=continue_max,
                )
                # followup 关掉时只标接话：与 `_thread_pick` 同一口径，否则面板会说
                # 「话断了（追问）」而那条路其实已经关掉了。
                if not self.cfg.followup_enabled and kind != "continue":
                    kind = ""
                if _num(u.get("thread_for", 0) or 0) == last_said:
                    bits.append(f"｜话断了 {silence / 60:.0f} 分钟（已接过一回）")
                elif kind:
                    why = self.thread_gate(bid, uid, u, now, kind=kind)
                    label = {"probe": "追问", "continue": "接话"}.get(kind, "问在不在")
                    bits.append(
                        f"｜话断了 {silence / 60:.0f} 分钟（{label if not why else f'不接：{why}'}）"
                    )
        about = live_loop(u, now)
        if about:
            bits.append(f"｜记着「{about[:14]}」该回访")
        if self.cfg.closer_enabled and str(u.get("pending_result", "") or "") == "waiting":
            sent = _num(u.get("last_sent", 0) or 0)
            waited = (now - sent) / 3600.0 if sent else 0.0
            if waited >= self.cfg.closer_after_hours:
                bits.append(f"｜那句没人回已 {waited:.0f} 小时（该收场）")
        return "".join(bits)

    def last_contact_text(self) -> str:
        """最近一次主动联系的结果与当时否决的理由。"""
        now = self._time()
        best: Optional[Tuple[float, str, str, str]] = None
        skip: Optional[Tuple[float, str, str, str]] = None
        # v3.0.0：走权威用户视图，升级后记录在实例桶/人格共享表里，
        # 裸读扁平 users 会让这一行永远说「还没有主动联系过任何人」。
        for bid, _platform, uid, u in self._user_rows():
            sent = _num(u.get("last_sent", 0) or 0)
            if sent and (best is None or sent > best[0]):
                text = ""
                for m in reversed(u.get("conversation") or []):
                    if m.get("dir") == "out":
                        text = str(m.get("text", ""))[:40]
                        break
                best = (sent, bid, uid, text)
            skipped = _num(u.get("last_skip_at", 0) or 0)
            if skipped and (skip is None or skipped > skip[0]):
                skip = (skipped, bid, uid, str(u.get("last_skip_reason", ""))[:60])
        lines: List[str] = []
        if best:
            lines.append(
                f"  上次主动找：{best[2]}（{self._bot_label(best[1])} → {int((now - best[0]) / 60)} 分钟前）「{best[3]}」"
            )
        if skip and (best is None or skip[0] > best[0]):
            lines.append(
                f"  上次想过没说：{skip[2]}（{self._bot_label(skip[1])} → {int((now - skip[0]) / 60)} 分钟前）{skip[3]}"
            )
        base = "\n".join(lines) if lines else "  还没有主动联系过任何人"
        return base + "\n" + self.timeline_text()

    def _bot_items(self) -> List[Tuple[str, Dict[str, Any]]]:
        """state.json 里所有**有效**的 bot 条目（只保留 dict 值的）。

        面板与日志这几条路径必须用它，不能裸写
        `self.state.data.get("bots", {}).items()`：手改、旧版残留、外部工具写入都可能
        留下 `bots[bid] = null`，而只要有一个非 dict 条目，`bot.get("users")` 就抛
        AttributeError —— 三条管理指令会一起只剩「获取失败: 'NoneType' object has no
        attribute 'get'」，面板从此打不开，偏偏那正是需要看面板的时候。
        同一个文件的 `try_once` 早就为此加过守卫（见那里的注释），面板这几处漏了。
        """
        bots = self.state.data.get("bots")
        if not isinstance(bots, dict):
            return []
        return [(str(bid), bot) for bid, bot in bots.items() if isinstance(bot, dict)]

    def _user_rows(self) -> List[Tuple[str, str, str, Dict[str, Any]]]:
        """面板统一入口：(bid, platform, uid, 用户记录)。

        v3.0.0 起用户记录按「账号 + 实例 + 人格」分层存放，裸读
        bots[bid]["users"] 只拿到旧版扁平表——面板于是在升级后显示「候选用户 0」、
        「还没有用户记录」，人明明还在聊。state.iter_users() 才是权威视图（含
        人格共享记录与本账号本地记录），这里再兜一层给替身/旧桩用。
        """
        rows: List[Tuple[str, str, str, Dict[str, Any]]] = []
        iter_users = getattr(self.state, "iter_users", None)
        if callable(iter_users):
            try:
                for bid, platform, uid, record in iter_users():
                    if isinstance(record, dict):
                        rows.append((str(bid), str(platform), str(uid), record))
                return rows
            except Exception as exc:  # noqa: BLE001 - 退到原始字典扫描
                if throttle.allow("panel.user_rows.fallback", window=600.0):
                    logger.warning(
                        "[autonomous_social] 面板读取用户表失败，改用原始记录扫描: "
                        + _exc_text(exc)
                    )
        for bid, bot in self._bot_items():
            buckets = bot.get("_user_platforms") if isinstance(bot.get("_user_platforms"), dict) else {}
            for platform, users in buckets.items():
                for uid, record in (users or {}).items():
                    if isinstance(record, dict):
                        rows.append((bid, str(platform), str(uid), record))
            for uid, record in (bot.get("users") or {}).items():
                if isinstance(record, dict):
                    rows.append((bid, "", str(uid), record))
        return rows

    def proactive_log_text(
        self,
        uid_filter: str = "",
        limit_users: int = 6,
        limit_each: int = 15,
        *,
        bid: str = "",
        platform: str = "",
    ) -> str:
        """按用户列出最近 7 天发过的主动消息（按 bid,uid 隔离不串台），供主人审计。

        uid_filter 非空时只看那个用户；为空时列最近发过主动消息的几个人。

        bid/platform 是**调用方视角的作用域**（`/主动消息记录` 在哪个会话里敲的）：
        多角色共用一个 uid 时，不按 bid 收口就会把别的角色的记录一起端出来。
        platform 只用来区分同一 bid 的两个实例；旧记录没有 __platform 字段时
        按兼容处理（放行），因为那些记录本来就分不清实例。
        """
        now = self._time()
        want = str(uid_filter or "").strip()
        scope_bid = str(bid or "").strip()
        scope_platform = str(platform or "").strip()
        rows: List[Tuple[float, str, str, List[Dict[str, Any]]]] = []
        # v3.0.0：用户记录按「账号 + 实例」分层，裸迭代 bots[*]["users"] 在多实例下
        # 只会看到空表（记录都在 _user_platforms 桶里），指令就报「最近 7 天还没给
        # 任何人发过」。这里按 state 报出来的账号作用域逐个进作用域读，作用域外
        # 的旧扁平记录由 state 自己按 umo 前缀认领。
        scopes = [
            (row_bid, row_platform)
            for row_bid, row_platform in self._account_scopes()
            if not scope_bid or row_bid == scope_bid
        ]
        if not scopes and scope_bid:
            scopes = [(scope_bid, scope_platform)]
        for row_bid, row_platform in scopes:
            if scope_platform and row_platform and row_platform != scope_platform:
                continue
            with self._account_scope(row_bid, scope_platform or row_platform):
                # 必须先快照：作用域里 `bot["users"]` 是按 uid 惰性解析的视图，
                # 循环体里 recent_proactive() 调 state.user() 会往同一张表插新记录，
                # 直接迭代视图就是 "dictionary changed size during iteration"。
                visible = list((self.state.bot(row_bid).get("users") or {}).items())
                for uid, u in visible:
                    if want and str(uid) != want:
                        continue
                    if scope_platform:
                        record_platform = str((u or {}).get("__platform") or "") if isinstance(u, dict) else ""
                        if record_platform and record_platform != scope_platform:
                            continue
                    log = self.state.recent_proactive(row_bid, uid, now)
                    if not log:
                        continue
                    last_ts = max((_num(e.get("ts", 0) or 0) for e in log), default=0.0)
                    rows.append((last_ts, row_bid, uid, log))
        if not rows:
            if want:
                return f"  {want}：最近 7 天没给 TA 发过主动消息"
            return "  最近 7 天还没给任何人发过主动消息"
        rows.sort(key=lambda x: -x[0])
        # 标题由调用方（`/主动消息记录` 的回显）给：这里再写一遍，用户看到的就是
        # 「最近 7 天主动消息记录（按用户隔离）：」下面紧跟「【最近 7 天主动消息】
        # 按用户隔离」两行同义标题。空表那两种分支本来就没有标题，所以标题只能
        # 有一个出处——放在指令回显那边，三种分支就都带上了。
        lines: List[str] = []
        for _last, row_bid, uid, log in rows[:limit_users]:
            name = str(self.state.user(row_bid, uid).get("name", "") or uid)
            lines.append("")
            lines.append(f"◆ {name}（{uid}·{self._bot_label(row_bid)}）共 {len(log)} 条")
            for e in log[-limit_each:]:
                try:
                    ts = _num(e.get("ts", 0) or 0)
                except (TypeError, ValueError):
                    ts = 0.0
                when = self._stamp_text(ts, row_bid) if ts else "??"
                text = str(e.get("text", "") or "").strip()
                why = str(e.get("why", "") or "").strip()
                lines.append(f"   {when}　{text}")
                if why:
                    lines.append(f"           └ {why}")
        if len(rows) > limit_users:
            lines.append("")
            lines.append(f"…另有 {len(rows) - limit_users} 人未列出（用「主动消息记录 <用户ID>」看单个人）")
        return "\n".join(lines)

    def group_status_text(self, limit: int = 20) -> str:
        """列出各角色在管的群：最近活跃、心流窗口、是否被隔离，供主人核对“精准识别”与踢群是否真停。"""
        now = self._time()
        self._refresh_clocks()
        on, off = "开", "关"
        lines = [
            "【群聊主动】",
            f"- 心流接话：{on if self.cfg.group_flow_enabled else off}"
            f"　破冰：{on if self.cfg.group_icebreak_enabled else off}"
            f"　发言参考库：{on if self.cfg.group_ref_lib_enabled else off}",
        ]
        # v3.0.2：群聊侧以前只写「最近说话/样本/隔离」，于是「为什么这个群一直
        # 没动静」永远查不出来——绑错了角色、被跨 bot 间隔挡住、生成失败都一样
        # 安静。现在把绑定口径和当天拦截原因摆出来。
        _targets = list(getattr(self.cfg, "group_targets", None) or [])
        if _targets:
            lines.append(
                f"- 角色绑定：已配置 {len(_targets)} 条（只有命中的角色能在对应群主动，"
                "其它角色在群里只回话；两条规则命中同一个群时都不发）"
            )
            # v3.0.3：只写「已配置 N 条」等于没说——不知道哪条管哪个群、有没有
            # 写实例、是不是写错了账号。逐条念出来，绑错了一眼就能看见。
            try:
                _desc = identity.describe_group_targets(getattr(self.cfg, "group_targets", None))
            except Exception:
                _desc = ()
            for _line in _desc[:8]:
                lines.append(f"    · {_line}")
            if len(_desc) > 8:
                lines.append(f"    · …另有 {len(_desc) - 8} 条未列出")
            try:
                _ids: Dict[str, set] = {}
                for _t in identity.parse_group_targets(getattr(self.cfg, "group_targets", None)):
                    _ids.setdefault(_t.gid, set()).add((_t.kind, _t.identity))
                _clash = sorted(g for g, ids in _ids.items() if len(ids) > 1)
            except Exception:
                _clash = []
            if _clash:
                lines.append(
                    "    ⚠ 冲突：这些群被多条规则指向，任何角色都不会主动："
                    + "、".join(_clash[:6])
                    + (f"（另有 {len(_clash) - 6} 个）" if len(_clash) > 6 else "")
                )
        else:
            lines.append(
                "- 角色绑定：未配置（任何角色都能在任何群主动；要限定哪个角色管哪个群，"
                "填 group_targets，例如 3989477337:123456789）"
            )
        try:
            _ggap = int(getattr(self.cfg, "group_proactive_gap_seconds", 0) or 0)
            _xgap = int(getattr(self.cfg, "group_cross_bot_gap_seconds", 0) or 0)
        except (TypeError, ValueError):
            _ggap = _xgap = 0
        lines.append(
            f"- 错峰：本角色跨群 {(_ggap or '不限')}"
            + (" 秒" if _ggap else "")
            + f"　同群其它角色 {_xgap} 秒"
            + "（群聊不再被私聊面的 global_proactive_gap_seconds 挡）"
        )
        rows: List[Tuple[float, str]] = []
        for bid, bot in self._bot_items():
            for gid, g in (bot.get("groups") or {}).items():
                seen = _num(g.get("last_seen", 0) or 0)
                idle_h = (now - seen) / 3600.0 if seen > 0 else -1
                flow_open = _num(g.get("flow_open_until", 0) or 0) > now
                blocked = _num(g.get("blocked_until", 0) or 0) > now
                name = str(g.get("name", "") or gid)
                mark = "⛔" if blocked else ("🟢" if flow_open else "○")
                idle_txt = f"{idle_h:.1f} 小时前" if idle_h >= 0 else "未知"
                extra = "　隔离中（" + str(g.get('blocked_reason', ''))[:20] + "）" if blocked else ""
                # v3.0.2：当天额度 + 上一次真正开口 + 上一次被拦的原因，三行一次说清。
                try:
                    _day = self._moment_of(bid, now).strftime("%Y-%m-%d")
                    _used = int(self.state.group_send_count(bid, _day) or 0)
                except Exception:
                    _used = 0
                try:
                    _cap = int(getattr(self.cfg, "group_daily_total_cap", 0) or 0)
                except (TypeError, ValueError):
                    _cap = 0
                _quota = f"{_used}/{_cap}" if _cap > 0 else f"{_used}（不限）"
                # v3.0.3：这个群绑给谁（同步粗判；persona 规则只能标「运行期解析」）
                try:
                    _pv = identity.group_route_preview(
                        getattr(self.cfg, "group_targets", None), bid=bid, gid=gid
                    )
                except Exception:
                    _pv = "open"
                _pv_txt = {
                    "open": "不限角色",
                    "conflict": "规则冲突，谁都不发",
                    "owner_bot": "只本角色",
                    "persona_rule": "角色规则（运行期解析）",
                    "other": "别的角色",
                }.get(_pv, _pv)
                # v3.0.3：心流接话最近为什么没接。与 last_block 分开记，否则活跃群
                # 里破冰与心流互相覆盖，永远只剩最后那一条。
                _fblk_txt = ""
                try:
                    _fb = self.state.last_group_flow_block(bid, gid)
                except Exception:
                    _fb = {}
                if isinstance(_fb, dict) and str(_fb.get("text") or "").strip():
                    _fat = _num(_fb.get("at", 0) or 0)
                    _fago = ""
                    if _fat > 0 and now >= _fat:
                        _fs = now - _fat
                        _fago = (
                            f"{int(_fs / 60)} 分钟前"
                            if _fs < 3600
                            else f"{_fs / 3600.0:.1f} 小时前"
                        )
                    _fblk_txt = (
                        "\n      心流上次没接（" + _fago + "）："
                        + str(_fb.get("text"))[:60]
                    )
                # v3.0.6：上次心流接的是谁的话。只知道「她接了一句」没用，状态页
                # 要能说清对象，主人才判断得出有没有接错人。
                _frto_txt = ""
                try:
                    _frt = self.state.last_flow_reply_to(bid, gid)
                except Exception:
                    _frt = {}
                if isinstance(_frt, dict) and str(_frt.get("name") or "").strip():
                    _rat = _num(_frt.get("at", 0) or 0)
                    _rago = ""
                    if _rat > 0 and now >= _rat:
                        _rs = now - _rat
                        _rago = (
                            f"{int(_rs / 60)} 分钟前"
                            if _rs < 3600
                            else f"{_rs / 3600.0:.1f} 小时前"
                        )
                    _frto_txt = (
                        "\n      心流上次接的是 "
                        + str(_frt.get("name"))[:20] + " 的话（" + _rago + "）"
                    )
                try:
                    _last = float(self.state.last_group_proactive(bid) or 0.0)
                except Exception:
                    _last = 0.0
                # 几十秒前说成「0.0 小时前」等于没说，一小时以内按分钟念。
                if _last > 0 and now >= _last:
                    _ago_s = now - _last
                    _last_txt = (
                        f"{int(_ago_s / 60)} 分钟前" if _ago_s < 3600 else f"{_ago_s / 3600.0:.1f} 小时前"
                    )
                else:
                    _last_txt = "还没开过口"
                _blk = g.get("last_block")
                _blk_txt = ""
                if isinstance(_blk, dict) and str(_blk.get("text") or "").strip():
                    _when = _num(_blk.get("at", 0) or 0)
                    if _when > 0 and now >= _when:
                        _blk_s = now - _when
                        _ago = (
                            f"{int(_blk_s / 60)} 分钟前"
                            if _blk_s < 3600
                            else f"{_blk_s / 3600.0:.1f} 小时前"
                        )
                    else:
                        _ago = ""
                    # 路径名直接给中文：状态页是给人看的，"topic" 得再想一下。
                    _mode_txt = {
                        "icebreak": "破冰",
                        "topic": "起话头",
                        "silence_followup": "静默续接",
                    }.get(str(_blk.get("mode") or ""), "自动")
                    _blk_txt = (
                        f"\n      上次没发出去（{_ago}{_mode_txt}）："
                        f"{str(_blk.get('text'))[:60]}"
                    )
                # v3.1.0：心流状态机一行——这一波谁在说、说完没有、上次为什么没接。
                # 与「上次接的是谁」分开：那个说我们接了谁，这个说现在轮到谁、能不能接。
                _flow_state_txt = ""
                try:
                    _fu = self.state.flow_utter(bid, gid, now)
                except Exception:
                    _fu = {}
                if isinstance(_fu, dict) and str(_fu.get("speaker") or "").strip():
                    _fu_age = _num(_fu.get("age", 0) or 0)
                    _fu_cnt = int(_num(_fu.get("count", 0) or 0))
                    _fu_done = "说完了" if _fu.get("done") else "还没说完"
                    _fu_mode = str(g.get("flow_turn_mode") or "")
                    _fu_mode_txt = ""
                    if _fu_mode:
                        _fu_mode_txt = "，模式 " + (
                            "接一句" if _fu_mode == "flow_single" else "接力"
                        )
                    _flow_state_txt = (
                        f"\n      心流这一波：{str(_fu.get('speaker'))[:20]} "
                        f"{int(_fu_age)} 秒前说过（第 {_fu_cnt} 句），"
                        f"{_fu_done}{_fu_mode_txt}"
                    )
                _flow_skip_txt = ""
                try:
                    _fs_at = _num(g.get("flow_skip_at", 0) or 0)
                    _fs_txt = str(g.get("flow_skip_reason") or "")
                except Exception:
                    _fs_at, _fs_txt = 0.0, ""
                if _fs_txt and _fs_at > 0:
                    _flow_skip_txt = f"\n      心流上次没接：{_fs_txt[:60]}"
                rows.append((
                    seen,
                    f"  {mark} {name}（{gid}·{self._bot_label(bid)}）\n"
                    f"      最近说话 {idle_txt}　样本 {len(g.get('samples') or [])} 条{extra}\n"
                    f"      绑定 {_pv_txt}　今天群主动 {_quota}　本角色上次在群里开口："
                    f"{_last_txt}{_blk_txt}{_fblk_txt}{_frto_txt}"
                    f"{_flow_state_txt}{_flow_skip_txt}",
                ))
        if not rows:
            lines.append("- 还没在任何群里观察到消息（群里有人说话后才会出现在这里）。")
            return "\n".join(lines)
        rows.sort(key=lambda x: -x[0])
        lines.append(f"【在管的群】共 {len(rows)} 个")
        lines.append("（🟢 关注窗口开着　○ 静着　⛔ 被隔离）")
        lines.extend(r for _s, r in rows[:limit])
        if len(rows) > limit:
            lines.append(f"  …另有 {len(rows) - limit} 个群未列出")
        # v3.0.2：群侧今天的拦截合计与前三名，回答「是没机会，还是全被挡了」。
        try:
            _rep = self.gate_report()
            _gtotal = int(_rep.get("total_today_group", 0) or 0)
            _gtop = _rep.get("top_group") or []
        except Exception:
            _rep, _gtotal, _gtop = {}, 0, []
        if _gtotal:
            # 保留完整码（group_binding 而不是 binding）：状态页要能直接拿去
            # 对照 CHANGELOG 与日志，削掉前缀只剩半个词。
            _rank = "、".join(f"{code}×{cnt}" for code, cnt in _gtop[:3])
            lines.append(f"- 今天群聊侧被拦 {_gtotal} 次" + (f"（{_rank}）" if _rank else ""))
        else:
            lines.append("- 今天群聊侧还没有被拦下过（没发多半是没到时机，不是被挡）")
        # v3.0.3：心流单独一行。「有人说话她没接」和「没人说话她没开口」是两回事，
        # 混在同一行里看不出是时机没到还是被挡，也说不出被哪道闸挡的。
        _ftotal = int((_rep or {}).get("total_today_flow", 0) or 0)
        _ftop = (_rep or {}).get("top_flow") or []
        if _ftotal:
            _frank = "、".join(f"{code}×{cnt}" for code, cnt in _ftop[:3])
            lines.append(
                f"- 今天心流接话被拦 {_ftotal} 次" + (f"（{_frank}）" if _frank else "")
            )
        return "\n".join(lines)

    def _recognition_text(self) -> str:
        """状态面板的「识别」一行：历史导入到底认没认出人、卡在什么地方。

        这是「装上就该认出聊过的人」能不能兑现的可见证据：会话库找不到、
        没有可导入的私聊会话、还能再导几个，都能直接看到，不用再猜。
        """
        if not self.cfg.history_ingest:
            return "识别：历史导入关着（装了也不认旧人，要开 history_ingest）"
        try:
            snap = history_ingest.seed_diag_snapshot(
                self.state, self._data_dir, now=self._time()
            )
        except Exception as e:
            return f"识别：会话库读取失败（{e}）"
        if not snap["db_path"]:
            return f"识别：{snap['reason']}"
        parts = ["会话库 OK"]
        parts.append(f"私聊会话 {snap['private_conversations']} 个")
        note = self._last_import_note
        parts.append(f"可再导 {snap['importable']} 人" if snap["importable"] else "没有可再导入的")
        if note:
            parts.append(note)
        return "识别：" + "，".join(parts)

    def _continue_status_text(self) -> str:
        """面板【触发与节奏】里的「接话」一行。

        单独一个方法而不是塞进 `status_text` 的长表达式：那段已经是一串 `+` 拼出来的
        条件表达式，再塞一行进去就没人看得懂哪一行对应哪个开关了（同 `_send_status_text`
        等几个既有小方法的分工）。
        """
        if not bool(getattr(self.cfg, "continue_enabled", False)):
            return "- 接话：关（她回完、对方消失也不接，只在话说到一半时追问）"
        after = int(getattr(self.cfg, "continue_after_minutes", 0) or 0)
        window = int(getattr(self.cfg, "continue_window_hours", 0) or 0)
        return (
            f"- 接话：开（她回完、对方 {after} 分钟~{window} 小时没声，"
            "接一句或问一句人去哪了；一段沉默只接一次）"
        )

    def _avoidance_status_text(self) -> str:
        """面板【触发与节奏】里的「回避」一行。

        0 = 关闭；>0 时把天数念出来——主人看到「她好几天没动静」时，这一行是唯一
        能直接对上「因为对方一直没开口」的地方。
        """
        days = int(getattr(self.cfg, "silent_giveup_days", 0) or 0)
        if days <= 0:
            return "- 沉默降频：关（对方多久没开口都照常主动）"
        return (
            f"- 沉默降频：开（对方连续 {days} 天没开口后，最小间隔放慢到 "
            f"{SILENT_PRESSURE_FACTOR:g} 倍；不会停发）"
        )

    async def status_text(self, *, bid: str = "", uid: str = "") -> str:
        """获取插件状态文本。

        `bid`/`uid` 是**发起本次查看的会话**（main.py 只在私聊里传）。有它们时
        【亲密】段会给「与这个对话者」的状态；没有就只给能力/配置——绝不拿
        别人的数字来冒充。两个参数都带默认值：任何老的 `status_text()` 调用
        行为不变。
        """
        # 面板是排障第一入口：一个 null/非 dict 的 bot 条目不该让它整体报错。
        # 原来只在下面对 users 求和时做了 isinstance 兜底，紧跟着的
        # `for bot_data in bots.values(): bot_data.get("users")` 仍然裸调，
        # 于是同一条 null 还是把整块面板打成「获取状态失败」。这里一次滤干净。
        raw_bots = self.state.data.get("bots")
        bots = {
            key: val
            for key, val in (raw_bots or {}).items()
            if isinstance(val, dict)
        } if isinstance(raw_bots, dict) else {}
        total_sent = 0
        total_replied = 0
        # v3.0.0：候选人数与发送量都从「账号 + 实例 + 人格」的权威视图取，
        # 不能只数旧版扁平表——那会在升级后显示 0。
        _rows = self._user_rows()
        users = len(_rows)
        for _rb, _rp, _ru, u in _rows:
            total_sent += int(_num(u.get("proactive_sent", 0)))
            total_replied += int(_num(u.get("proactive_replied", 0)))
        reply_rate = f"{total_replied}/{total_sent}" if total_sent > 0 else "—"

        ref_bid = next(iter(bots), "")
        self._refresh_clocks()
        dt = self._moment_of(ref_bid, self._time())
        slot = time_slot(dt.hour)
        slot_names = {
            "early_morning": "清晨", "morning": "上午", "lunch": "午休",
            "afternoon": "下午", "evening": "傍晚", "late_night": "深夜",
            "deep_night": "凌晨",
        }

        bot_keys = list(bots.keys())
        if len(bot_keys) > 3:
            bot_list = "、".join(bot_keys[:3]) + "..."
        else:
            bot_list = "、".join(bot_keys) if bot_keys else "无"

        persona_text = await self._persona_by_role_text()

        # 分段拼排：每段一个主题，行首统一符号，行内用全角空格断句。
        # 此前是一把 30+ 行的流水，排查时要逐行读；重排后按「你想知道什么」找段就行。
        sections: List[str] = []
        boot_line = self._boot_text()
        sections.append(
            f"自主拟人社交 v{__version__}\n"
            f"- 状态：{'🟢 启用' if self.cfg.enabled else '⏸ 停用'}"
            f"　模式：{self.cfg.mode}"
            f"　活跃度：{self.cfg.activity_level}（×{self.cfg.mood_scale:.2f}）\n"
            f"- 当前时段：{slot_names.get(slot, '未知')} {dt.strftime('%H:%M')}"
            f"{'（安静时段，念头长得极慢）' if SocialEngine._quiet_at(self, ref_bid, self._time()) else ''}"
            f"　{'按她所在城市' if self._city_offset.get(ref_bid) is not None else '按本机时钟'}"
            f"　安静时段按"
            f"{'她所在城市' if normalize_quiet_clock(getattr(self.cfg, 'quiet_clock', 'local')) == 'core' else '本机时钟'}"
            f"算"
            + (f"\n- 本次运行：{boot_line}" if boot_line else "")
            + (f"\n- ⚠️ 时区：{self._tz_mismatch_note()}" if self._tz_mismatch_note() else "")
        )
        sections.append(
            "【人格】按会话解析，各角色互不影响\n" + persona_text
        )
        sections.append(
            "【联动】\n"
            f"- Core：{self._core_status_text()}\n"
            f"- {self._facade_status_text()}\n"
            f"- 写回：{self._signals_status_text()}\n"
            f"- {self._memory_status_text()}\n"
            f"- {self._llm_status_text()}\n"
            f"- {self._provider_status_text()}\n"
            f"- 发送：{self._send_status_text()}"
        )
        # v3.0.8：有具体对话者时，把「这次主动联系走的是哪条链路」单列一段。
        # 只读；没有对话者就整段不出，面板与旧版逐字一致。
        if bid and uid:
            _now_chain = self._time()
            try:
                _chain_why = self._why_not_sending(bid, uid, _now_chain)
            except Exception as exc:
                _chain_why = f"（读不出来：{type(exc).__name__}）"
            sections.append(
                SocialEngine._outreach_chain_text(self, bid, uid, _now_chain, _chain_why)
            )

        # 【亲密】只在 Humanoid Core 真的给了 ccb 数据时出现；没装 / 老版本 /
        # ccb 关闭时整段不进 sections，面板与以前逐字等价。
        _intimacy = self._intimacy_text(bid=bid, uid=uid)
        if _intimacy:
            sections.append(_intimacy)
        sections.append("【运行指标】\n" + self._metrics_text())
        # 闸门原因码单独一段：_metrics_text 在没有心跳记录时会提前返回，塞进去就看不到了。
        _gate = self._gate_text()
        if _gate:
            sections.append("【闸门原因码】\n" + _gate)
        sections.append(
            "【触发与节奏】\n"
            f"- 心跳：每 {self.cfg.heartbeat_min_minutes}~{self.cfg.heartbeat_max_minutes} 分钟一次"
            f"（分钟级配置的实际精度就是它）\n"
            f"- 节奏：念头驱动（refill={self.cfg.urge_refill_hours}，越小攒得越快；"
            f"刚聊完 {self.cfg.recent_talk_minutes} 分钟内不另起）\n"
            f"- 把关：{'模型判断该不该说' if self.cfg.llm_gate else '仅规则闸门'}"
            f"　时机：{'按对方作息挑点' if self.cfg.respect_user_rhythm else '不看作息'}"
            f"、{'记得对方说的约定' if self.cfg.cue_followup else '不跟由头'}\n"
            f"- 护栏：同一人 {self.cfg.user_cooldown_minutes} 分钟 / "
            f"每轮每角色最多 {self.cfg.max_sends_per_round} 条（不同人互不排队）\n"
            f"- 未完话题："
            + (
                f"开（对方答得敷衍 {self.cfg.probe_after_minutes} 分钟就追问那件事；"
                f"聊到一半断了 {self.cfg.followup_after_minutes} 分钟问一句；一段沉默只接一次）"
                if self.cfg.followup_enabled
                else "关"
            )
            + "\n"
            + (
                f"- 回访挂事：开（提过没说结果的事，隔 {self.cfg.loop_min_hours:g}~"
                f"{self.cfg.loop_max_hours:g} 小时问后来）"
                if self.cfg.loop_enabled
                else "- 回访挂事：关"
            )
            + "\n"
            + (
                f"- 没人回收场：开（她主动发的话 {self.cfg.closer_after_hours} 小时没人回，"
                "自己冒一句揭过去）"
                if self.cfg.closer_enabled
                else "- 没人回收场：关"
            )
            + "\n"
            + (
                "- 看得见她说过的话：开"
                if self.cfg.track_own_replies
                else "- 看得见她说过的话：关（未完话题的判定会明显变弱）"
            )
            + "\n"
            + self._continue_status_text()
            + "\n"
            + self._avoidance_status_text()
            + "\n"
            + (
                f"- 早晚问候：开（早安 {self.cfg.greeting_morning_start}~{self.cfg.greeting_morning_end} 点、"
                f"晚安 {self.cfg.greeting_night_start}~{self.cfg.greeting_night_end % 24} 点，"
                "每人每天每窗口一次）"
                if self.cfg.greeting_enabled
                else "- 早晚问候：关"
            )
        )
        sections.append(
            "【群聊主动】\n"
            + (
                f"- 心流：开（bot 在群里说过话后 {self.cfg.flow_window_minutes} 分钟内无需@接话；"
                f"自己说完静 {self.cfg.flow_hold_seconds} 秒；接话间隔 {self.cfg.flow_min_gap_seconds} 秒；"
                f"同群同小时最多 {self.cfg.flow_hourly_cap} 条）"
                if self.cfg.group_flow_enabled
                else "- 心流：关"
            )
            + f"\n- 破冰：{'开' if self.cfg.group_icebreak_enabled else '关'}"
            + f"　参考库：{'开' if self.cfg.group_ref_lib_enabled else '关'}"
            + f"　在管群 {sum(len(b.get('groups') or {}) for b in bots.values())} 个（详见「群社交状态」）"
        )
        sections.append(
            "【识别与投递】\n"
            f"- {self._recognition_text()}\n"
            f"- 播种：历史导入{'开' if self.cfg.history_ingest else '关'}"
            f"　名单 {len(history_ingest.normalize_seed_entries(self.cfg.seed_users, self.cfg.seed_platform))} 人（没聊过也能找）\n"
            f"- 记录 bot：{len(bots)}（{bot_list}）　候选用户：{users}\n"
            f"- 发送/回复：{reply_rate}（只统计「等回复」的主动消息："
            f"一条都没标记等回复时它永远是 0/0，不代表没发过；"
            f"全部发送量看【运行指标】的「本进程发送」与「历史累计」）"
            f"　回复窗口：{self.cfg.reply_window_hours} 小时\n"
            f"- 连发：{'开' if self.cfg.allow_burst else '关'}（拆法跟 AstrBot 的分段回复设置）"
            f"　括号动作/emoji：看她自己的说话习惯\n"
            f"- 输入状态：{'开' if self.cfg.input_state_enabled else '关'}（仅 NapCat 私聊）"
        )
        sections.append("【各角色】\n" + self._per_bot_status_text())
        sections.append("【念头】\n" + self.urge_panel_text())
        sections.append("【最近联系】\n" + self.last_contact_text())
        return "\n\n".join(s for s in sections if s.strip())


def _silent_too_long(record: Dict[str, Any], now: float, days: float) -> bool:
    """这个人/这个群是不是「很久没说话、她发过去也没人回」。

    只认两种证据，缺一不删：
    * `last_seen` 超过 N 天（对方从没说过话时它可能是 0，靠 `last_said` 兜底）；
    * 这段时间里没有任何回复记录（`replied_at`/`reply_gap_hours` 都指向很久以前）。
    """
    if days <= 0:
        return False
    span = days * 86400.0
    seen = _num(record.get("last_seen", 0) or 0)
    # P2-15：真实字段叫 `last_spoken`（state.py 只写这个），`last_said` 是更早版本
    # 留下的名字。以前这里读 `last_said`，永久清理永远拿不到「她上次开口」的时间，
    # 只剩 last_seen 一条证据——从没说过话的人就永远删不掉。现在先读新字段，
    # 旧字段仅作兼容兜底（老 state.json 里可能还有）。
    said = _num(record.get("last_spoken", 0) or record.get("last_said", 0) or 0)
    anchor = max(seen, said)
    if anchor <= 0 or now - anchor < span:
        return False
    replied = _num(record.get("replied_at", 0) or record.get("last_replied", 0) or 0)
    return replied <= 0 or now - replied >= span
