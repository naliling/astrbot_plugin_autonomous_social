"""打分裁决层：在 16 种意图里挑出这一轮真正成立的那一个。

v4.3.3（M1）。它替掉的是 `select_message_type` 那段「加权随机」——那套逻辑的毛病
不在权重，而在**没有任何一条约束是否决式的**：

* 对方十分钟前刚说「要睡了」，`check_in` 照样能中（权重只看好感与身体）；
* 上一条主动消息还悬着没人接，`check_in`/`ask_advice` 照样能中，用户读到的就是
  「问了又问」；
* 凌晨三点，`share_daily` 与 `check_in` 跟下午两点时一样有权重。

这里把两类东西分开：

1. **硬约束**（否决）：只有"此刻这条意图成立不成立"能决定它出不出局，不靠权重大小。
   一共五条，见 `_veto_one`：证据不足、睡意、对方在忙、上一条没人接、连续重复。
2. **打分**（排序）：幸存者按好感/缺席时长/身体状态/反重复乘系数，最后在幸存者里
   按分数加权随机挑一个。

随机不是缺点：同一组条件下她每次挑的可能不一样，这才像人。但没有幸存者时不再
"随便挑一个"——退到 `warm_small`（最小承诺的一句），并把否决理由记下来，
这样"她这一轮为什么只说了这么一句"查得到。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import intents, reasoning


# 深夜里「安静」的定义与引擎的安静时段同源：由引擎传入 hour，这里只判 0-7 点。
DEEP_NIGHT_HOURS = frozenset({0, 1, 2, 3, 4, 5, 6})

# 上一条主动消息发出后多久算「问了没人接」。太短不算（对方可能正在打）、
# 太长也不该算（那是"很久没联系"，走 miss_you / check_in 的正常通道）。
UNANSWERED_MIN_HOURS = 2.0
UNANSWERED_MAX_HOURS = 72.0

# 反重复：最近 3 条里出现过就降权；**上一条就是它**则直接否决。
ANTI_REPEAT_WINDOW = 3
ANTI_REPEAT_DIVISOR = 3.0

# 「有一件刚看到的东西」至少要有个像样的日程/天气条目，几个字符不算。
_MIN_TEXT = 4


@dataclass
class Verdict:
    """这一轮的裁决结果。"""

    key: str
    intent: intents.Intent
    scores: Dict[str, float] = field(default_factory=dict)
    vetoes: List[Tuple[str, str]] = field(default_factory=list)
    fallback: bool = False

    @property
    def fallback_used(self) -> bool:
        return self.fallback

    def veto_codes(self) -> List[str]:
        """只留 key:code，够写进一条记录就行。"""
        return [f"{k}:{c}" for k, c in self.vetoes]

    def as_meta(self) -> Dict[str, Any]:
        """裁决结果 → reason_meta 增量。

        `category` / `msg_type` / `msg_type_desc` / `style_hint` 与老路径同键同义，
        所以下游（闸门、prompt、/asc 为什么）不需要知道换了实现。
        """
        meta = dict(self.intent.as_meta())
        meta["intent_scores"] = {
            k: round(float(v), 2) for k, v in self.scores.items() if v > 0
        }
        if self.vetoes:
            meta["intent_veto"] = self.veto_codes()[:8]
        if self.fallback:
            meta["intent_fallback"] = True
        return meta


def _num(value: Any) -> float:
    return reasoning._optional_number(value)  # 非有限/认不出一律 None


def _text(value: Any) -> str:
    return str(value or "").strip()


# ─── 信号 ────────────────────────────────────────────


def _day_bits(user: Dict[str, Any]) -> Dict[str, List[str]]:
    """从 Core 门面 brief 里取日程三段（正在做/刚做过/接下来）。脏数据返回空。"""
    out: Dict[str, List[str]] = {"doing": [], "done": [], "next": []}
    brief = user.get("_brief")
    if not isinstance(brief, dict):
        return out
    day = brief.get("day")
    if not isinstance(day, dict):
        return out
    for key in ("doing", "done", "next"):
        raw = day.get(key)
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, (list, tuple)):
            continue
        out[key] = [_text(x) for x in list(raw)[:3] if len(_text(x)) >= _MIN_TEXT]
    return out


def _weather_text(user: Dict[str, Any]) -> str:
    brief = user.get("_brief")
    if not isinstance(brief, dict):
        return ""
    raw = brief.get("weather")
    if isinstance(raw, dict):
        return _text(raw.get("env") or raw.get("weather"))
    return _text(raw)


def _conversation_count(user: Dict[str, Any]) -> int:
    """能当"以前的事"用的条目数：对方说过的、有实际内容的那几条。"""
    conv = user.get("conversation")
    if not isinstance(conv, list):
        return 0
    n = 0
    for item in conv:
        if not isinstance(item, dict):
            continue
        if str(item.get("dir") or "") == "out":
            continue
        if len(_text(item.get("text"))) >= _MIN_TEXT:
            n += 1
    return n


def _body_bits(user: Dict[str, Any]) -> Dict[str, Optional[float]]:
    body = user.get("_body")
    if not isinstance(body, dict):
        return {}
    return {
        "energy": _num(body.get("energy")),
        "social_desire": _num(body.get("social_desire")),
        "hunger": _num(body.get("hunger")),
        "discomfort": _num(body.get("discomfort")),
    }


def signals(user: Dict[str, Any], now: float) -> Dict[str, bool]:
    """算出这一轮各条信号成不成立。全部只读、不抛。"""
    sig: Dict[str, bool] = {name: False for name in intents.SIGNAL_NAMES}
    aff = _num(user.get("_affection"))
    seen = _num(user.get("last_seen"))
    age = now - (seen if seen is not None else now)
    if not math.isfinite(age) or age < 0:
        age = 0.0
    body = _body_bits(user)
    day = _day_bits(user)

    try:
        sig["cue"] = bool(reasoning.live_cue(user, now))
    except Exception:
        sig["cue"] = False
    try:
        sig["continuity"] = bool(reasoning._detect_continuity(user, now))
    except Exception:
        sig["continuity"] = False

    sig["absence"] = age >= 86400
    sig["long_absence"] = age > float(reasoning.LONG_ABSENCE_THRESHOLD)

    energy = body.get("energy")
    hunger = body.get("hunger")
    discomfort = body.get("discomfort")
    sig["body"] = bool(
        (energy is not None and energy < 35)
        or (hunger is not None and hunger >= 70)
        or (discomfort is not None and discomfort >= 50)
    )

    sig["schedule"] = bool(day["doing"] or day["next"])
    sig["discovery"] = bool(day["done"] or day["next"] or _weather_text(user))
    sig["history"] = _conversation_count(user) >= 2

    hours = _num(user.get("_proactive_unanswered_hours"))
    sig["unanswered"] = bool(user.get("_proactive_unanswered")) and bool(
        hours is not None and UNANSWERED_MIN_HOURS <= hours <= UNANSWERED_MAX_HOURS
    )
    sig["affinity"] = aff is not None and aff >= intents.MISS_YOU_MIN_AFFECTION
    return sig


# ─── 硬约束 ──────────────────────────────────────────


def _veto_one(
    intent: intents.Intent,
    *,
    sig: Dict[str, bool],
    user: Dict[str, Any],
    now: float,
    hour: Optional[int],
    recent_types: Sequence[str],
) -> Optional[str]:
    """这一条意图此刻成不成立；成立返回 None，不成立返回否决码。

    否决码是给人看的（进 /asc 为什么 与闸门记录），不是给程序分支用的。
    """
    # 1. 证据不足：这一类话要说的事，此刻手里根本没有。
    for need in intent.needs:
        if not sig.get(need):
            return f"need_{need}"

    # 2. 睡意：对方刚说过要睡了，所有"要对方回应"的意图都不成立。
    #    她自己说一句晚安是问候通道的事，跟意图层无关。
    if intent.key in intents.NEEDS_REPLY:
        try:
            if reasoning.sleep_signal(user, now):
                return "asleep"
        except Exception:
            pass

    # 3. 对方在忙：这时候再抛问题就是打扰，分享类不受影响。
    if intent.key in intents.NEEDS_REPLY:
        try:
            if reasoning.busy_signal(user, now):
                return "busy"
        except Exception:
            pass

    # 4. 上一条没人接：刚发过、还悬着，再问一遍就是催。
    #    probe_silence 例外——它本来就是为了处理"悬着"而存在的；它自己也有
    #    时间窗（UNANSWERED_MIN_HOURS ~ UNANSWERED_MAX_HOURS），窗口外它连候选都不是。
    if intent.key in intents.NEEDS_REPLY and intent.key != "probe_silence":
        if sig.get("unanswered"):
            return "unanswered"

    # 5. 连续重复：上一条就是这一类，这一轮不再来一遍。
    #    只在**紧邻**的那条上否决；更早的出现留给打分降权（见 _score）。
    if recent_types and str(recent_types[-1]) == intent.key:
        return "repeated"

    # 6. 深夜：要对方做决定/要对方在场的，安静下来更合适。
    if hour is not None and int(hour) % 24 in DEEP_NIGHT_HOURS:
        if intent.key in intents.DEEP_NIGHT_BANNED:
            return "deep_night"

    # 「关系没到就说想」不需要单独一条：miss_you 的 needs 里就有 affinity，
    # 第 1 道约束会以 need_affinity 把它否决掉。
    return None


# ─── 打分 ────────────────────────────────────────────


def _score(
    intent: intents.Intent,
    *,
    user: Dict[str, Any],
    now: float,
    sig: Dict[str, bool],
    recent_types: Sequence[str],
) -> float:
    """幸存者的分数：底分 × 各系数。系数口径与老路径（select_message_type）对齐，
    这样"换了实现，选出来的分布不至于面目全非"。"""
    score = float(intent.weight)
    aff_raw = _num(user.get("_affection"))
    aff = max(0.0, min(1.0, (aff_raw or 0.0) / 100.0)) if aff_raw is not None else None
    seen = _num(user.get("last_seen"))
    age = now - (seen if seen is not None else now)
    if not math.isfinite(age) or age < 0:
        age = 0.0
    days_absent = age / 86400.0
    body = _body_bits(user)
    msg_count = int(_num(user.get("message_count")) or 0)

    # 关系远近
    if aff is not None:
        if intent.key == "express_feeling":
            score *= 0.7 + 1.5 * aff
        elif intent.key == "complain":
            score *= 0.5 + 1.8 * aff
        elif intent.key == "ask_advice":
            score *= 0.6 + 1.2 * aff
        elif intent.key == "warm_small":
            score *= 1.4 - 0.7 * aff
        elif intent.key == "share_daily":
            score *= 0.9 + 0.3 * aff
        elif intent.key == "miss_you":
            score *= 0.3 + 1.7 * aff

    # 多久没说话：想她的峰值在 1-3 天，之后回落；关心随时间持续上升
    if days_absent > 0.5:
        peak = (
            min(days_absent / 1.5, 1.0)
            if days_absent < 3
            else max(0.3, 1.0 - (days_absent - 3) / 10)
        )
        if intent.key == "miss_you":
            score *= 1.0 + peak * 1.5
        if intent.key == "check_in":
            score *= 1.0 + min(days_absent / 2.0, 1.5)
        if intent.key == "warm_small" and days_absent > 5:
            score *= 1.3

    if age > float(reasoning.LONG_ABSENCE_THRESHOLD):
        if intent.key == "check_in":
            score *= 1.0 + float(reasoning.LONG_ABSENCE_CHECKIN_BOOST)
        if intent.key == "share_thought":
            score *= 1.0 + float(reasoning.LONG_ABSENCE_SHARE_BOOST)

    # 身体状态
    energy = body.get("energy")
    social = body.get("social_desire")
    hunger = body.get("hunger")
    discomfort = body.get("discomfort")
    if energy is not None and energy < 35:
        if intent.key == "complain":
            score *= 1.4
        elif intent.key == "share_thought":
            score *= 0.7
        elif intent.key == "express_feeling":
            score *= 1.2
        elif intent.key == "share_daily":
            score *= 0.8
        elif intent.key == "report_body":
            score *= 1.6
    if discomfort is not None and discomfort >= 50:
        if intent.key == "express_feeling":
            score *= 1.3
        elif intent.key == "complain":
            score *= 1.2
        elif intent.key == "report_body":
            score *= 1.5
    if hunger is not None and hunger >= 70:
        if intent.key == "share_daily":
            score *= 1.2
        elif intent.key == "complain":
            score *= 1.1
        elif intent.key == "report_body":
            score *= 1.3
    if social is not None and social >= 70:
        if intent.key == "warm_small":
            score *= 1.3
        elif intent.key == "express_feeling":
            score *= 1.1
    if social is not None and social < 30:
        if intent.key == "warm_small":
            score *= 0.7
        elif intent.key == "share_daily":
            score *= 1.2

    # 新用户：避免一上来就情绪化/亲密，也别猛推寒暄
    if msg_count < int(reasoning.NEW_USER_THRESHOLD):
        if intent.key == "express_feeling":
            score = min(score, float(reasoning.NEW_USER_EXPRESS_WEIGHT))
        elif intent.key == "check_in":
            score *= float(reasoning.NEW_USER_CHECKIN_SCALE)
        elif intent.key == "warm_small":
            score *= float(reasoning.NEW_USER_HELLO_SCALE)
        elif intent.key == "complain":
            score *= 0.5
        elif intent.key in ("share_daily", "share_thought"):
            score *= float(reasoning.NEW_USER_SHARE_BOOST)

    # 反重复：最近 3 条里出现过就降权（紧邻的已经被否决了，这里管"轮着来"）
    for recent in list(recent_types)[-ANTI_REPEAT_WINDOW:]:
        if str(recent) == intent.key:
            score /= ANTI_REPEAT_DIVISOR
            break

    if not math.isfinite(score) or score < 0:
        return 0.0
    return score


# ─── 裁决 ────────────────────────────────────────────


def arbitrate(
    user: Dict[str, Any],
    now: float,
    hour: Optional[int] = None,
    recent_types: Optional[Sequence[str]] = None,
    rng: Optional[random.Random] = None,
) -> Verdict:
    """在 16 种意图里挑一个。

    流程：算信号 → 逐条过五道硬约束 → 幸存者打分 → 按分数加权随机。
    一个都不剩时退到 `warm_small` 并标 fallback，让调用方知道"这一轮真没什么可说的"。
    """
    recent = [str(x) for x in list(recent_types or []) if str(x)]
    sig = signals(user, now)
    scores: Dict[str, float] = {}
    vetoes: List[Tuple[str, str]] = []

    for key in intents.SELF_INTENTS:
        it = intents.INTENTS[key]
        code = _veto_one(
            it, sig=sig, user=user, now=now, hour=hour, recent_types=recent
        )
        if code:
            vetoes.append((key, code))
            continue
        score = _score(it, user=user, now=now, sig=sig, recent_types=recent)
        if score > 0:
            scores[key] = score
        else:
            vetoes.append((key, "zero"))

    if not scores:
        fb = intents.INTENTS[intents.FALLBACK_INTENT]
        return Verdict(key=fb.key, intent=fb, scores={}, vetoes=vetoes, fallback=True)

    total = sum(scores.values())
    if not math.isfinite(total) or total <= 0:
        fb = intents.INTENTS[intents.FALLBACK_INTENT]
        return Verdict(key=fb.key, intent=fb, scores=scores, vetoes=vetoes, fallback=True)

    picker = rng or random
    point = picker.uniform(0.0, total)
    cumulative = 0.0
    chosen = ""
    for key, score in scores.items():
        cumulative += score
        if point <= cumulative:
            chosen = key
            break
    if not chosen:
        # 浮点尾巴：取分数最高的那条
        chosen = max(scores.items(), key=lambda kv: kv[1])[0]
    return Verdict(
        key=chosen, intent=intents.INTENTS[chosen], scores=scores, vetoes=vetoes
    )
