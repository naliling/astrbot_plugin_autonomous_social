# -*- coding: utf-8 -*-
"""素材生产者：把「她真的知道的事」变成带 id 与 ref 的 Evidence。

三条来源，按可信度排序：
1. promise —— TA 说过、还没下文的话（来自 conversation 里 dir=in 的消息）
2. msg     —— 最近的对话窗口（同上，作为补充素材）
3. life    —— 她自己生活里的一件小事（旧 life.py 的池子搬过来，按时段采样）

旧的 anchors 派生链依赖 Core 喂数据，线上 Core 一空就只剩「很久没见了」。
这里**不依赖 Core**：只要有 conversation 就能产出素材，Core 有数据时再叠上去。

纯函数：不读时钟（now 由调用方给）、不读磁盘、不调 LLM。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .models import Evidence

# 每条素材的保鲜期
TTL_MSG = 3 * 86400.0       # 对话素材 3 天
TTL_PROMISE = 14 * 86400.0  # 没下文的话挂两周
TTL_LIFE = 12 * 3600.0      # 她自己的生活小事只活半天

# 她自己的小事：按时段分开。周二到周日共用，周末换一套。
LIFE_WEEKDAY = {
    "morning": [
        "早上出门早了十分钟，在楼下站了一会儿才走",
        "早饭随便对付了两口，现在有点饿了",
        "路上车比平时多，堵了快二十分钟",
    ],
    "noon": [
        "中午本来想随便吃点，结果又点了那家老店的",
        "下午的会议提前开始了，午饭没吃完",
        "晒了一中午太阳，整个人有点发懒",
    ],
    "evening": [
        "下班那会儿路口特别挤，绕了一条远路",
        "刚到家，鞋都不想脱",
        "今天手上的事没做完，明天还得接着弄",
    ],
}

LIFE_WEEKEND = {
    "morning": [
        "睡到自然醒，起来已经快中午了",
        "刚把衣服晾上，阳台风有点大",
        "早上起来发现冰箱里没剩什么了",
    ],
    "noon": [
        "出门转了一圈，随便吃了点东西",
        "下午窝着看剧，看困了",
        "本来想收拾屋子，坐下去就没起来",
    ],
    "evening": [
        "晚饭做多了，一个人吃不完",
        "刚洗完澡，头发还湿着",
        "明天又要上班了，心里有点发沉",
    ],
}

# 不值得当素材的空话
_VAGUE = re.compile(r"^(在吗|在干嘛|最近怎么样|忙吗|睡了吗|干啥|干嘛呢?)$")
# 承诺/未下文的信号词（TA 说过之后没有下文）
_PROMISE_CUES = ("明天", "后天", "下周", "回头", "等一下", "晚点", "待会", "回来",
                 "给你", "发你", "告诉你", "帮我看", "帮我", "答应")


def _hid(*parts: Any) -> str:
    raw = "\x1f".join(str(p) for p in parts).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]


def _slot(now: float) -> str:
    import time
    h = time.localtime(now).tm_hour
    if 5 <= h < 11:
        return "morning"
    if 11 <= h < 17:
        return "noon"
    return "evening"


def _is_weekend(now: float) -> bool:
    import time
    return time.localtime(now).tm_wday >= 5


def from_conversation(umo: str, conversation: Sequence[Dict[str, Any]],
                      now: float, *, limit: int = 3) -> List[Evidence]:
    """对话窗口 → 素材。只取 dir=in 的**对方**说的话：她的生活不该由自己复述。"""
    out: List[Evidence] = []
    msgs = [m for m in (conversation or []) if isinstance(m, dict)
            and m.get("dir") == "in" and str(m.get("text") or "").strip()]
    msgs.sort(key=lambda m: float(m.get("ts") or 0.0), reverse=True)
    for m in msgs[:limit]:
        text = str(m.get("text")).strip()
        if _VAGUE.match(text) or len(text) < 4:
            continue
        ts = float(m.get("ts") or 0.0)
        kind = "promise" if any(c in text for c in _PROMISE_CUES) else "msg"
        ttl = TTL_PROMISE if kind == "promise" else TTL_MSG
        if now - ts > ttl:
            continue
        text = text[:40]
        out.append(Evidence(id="ev-" + _hid(umo, ts, text), umo=umo, kind=kind,
                            text=text, ref=f"conv:{ts:.0f}", created_at=ts,
                            ttl=ttl, weight=2.0 if kind == "promise" else 1.2))
    return out


def from_life(umo: str, now: float, *, used: Optional[Iterable[str]] = None) -> Optional[Evidence]:
    """她自己的生活小事。按时段 + 工作日/周末采样，同一句 7 天内不复用。"""
    used_set = set(used or ())
    pool = LIFE_WEEKEND if _is_weekend(now) else LIFE_WEEKDAY
    cands = [t for t in pool[_slot(now)] if t not in used_set]
    if not cands:
        return None
    text = cands[int(now // 3600) % len(cands)]
    return Evidence(id="ev-" + _hid(umo, text), umo=umo, kind="life", text=text[:40],
                    ref=f"life:{_slot(now)}", created_at=now, ttl=TTL_LIFE, weight=1.0)


def from_core(umo: str, body: Dict[str, Any], now: float) -> List[Evidence]:
    """Core 有数据时补上「她此刻在做什么」。没有就返回空——不编。"""
    out: List[Evidence] = []
    if not isinstance(body, dict):
        return out
    day = body.get("day") if isinstance(body.get("day"), dict) else {}
    doing = day.get("doing")
    if isinstance(doing, str) and doing.strip():
        text = f"正在{doing.strip()[:20]}"
        out.append(Evidence(id="ev-" + _hid(umo, "doing", text), umo=umo, kind="life",
                            text=text, ref="core:day.doing", created_at=now,
                            ttl=TTL_LIFE, weight=1.5))
    done = day.get("done")
    if isinstance(done, list):
        for item in done[:2]:
            if isinstance(item, str) and item.strip():
                text = item.strip()[:40]
                out.append(Evidence(id="ev-" + _hid(umo, "done", text), umo=umo, kind="life",
                                    text=text, ref="core:day.done", created_at=now,
                                    ttl=TTL_LIFE, weight=1.3))
    return out


def build(umo: str, conversation: Sequence[Dict[str, Any]], now: float,
          *, core_body: Optional[Dict[str, Any]] = None,
          life_used: Optional[Iterable[str]] = None,
          allow_life: bool = True) -> List[Evidence]:
    """一次产出该会话的全部候选素材，按 weight 降序。"""
    out: List[Evidence] = []
    out.extend(from_conversation(umo, conversation, now))
    out.extend(from_core(umo, core_body or {}, now))
    if allow_life:
        life = from_life(umo, now, used=life_used)
        if life is not None:
            out.append(life)
    for ev in out:
        if not ev.is_fresh(now):
            continue
    return sorted([e for e in out if e.is_fresh(now)],
                  key=lambda e: (-e.weight, -e.created_at))
