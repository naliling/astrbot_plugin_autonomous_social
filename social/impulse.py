"""内部冲动层：没有新鲜事，也可以因为「想」而开口。

为什么需要它（根因）：
    本插件的由头全部由**外部事实**供养——Core 的日程与身体、对方说过的事、天气节日、
    记忆里的旧事。这个设计本身没错（它保证说出来的话有依据），但它有一个直接后果：
    **只要今天没有新鲜事，她就一句话都不会说**。用户在上百条真实记录里看到的就是
    「她只在有事汇报时出现」，而不是一个会想人的角色。

    真正的差别不在措辞，在动机：人会在没有任何事情发生的时候，忽然想找某个人说句话。
    这类开口没有「事」，只有「想」。把它硬塞进由头池会污染「由头必须有依据」这条
    底线，所以单独一层，并且**限量**——每天 1~2 次（配置项 impulse_daily_max）。

边界（这几条是硬约束，改之前先想清楚）：
1. 只产「由头一句话」，不产成品文案。真正的句子仍由模型按人格与关系写，
   这里给的是「她为什么忽然想说话」。
2. 与 `anchors._LEGACY_SILENCE_ONLY_ABOUT` 里那四句刻意错开措辞：
   「有点想你了 / 在干嘛呢 / 闲着没事，跟你说句话 / 突然想找你聊两句」是 v2.2.x
   被用户点名「很傻」的原文，冲动层不能把它们请回来。
3. 配额按**角色**算、跨天归零、冷却按分钟算。v4.3.0 之前挂在 `u` 上，一个角色
   N 个对象就是 N×2 次——日志里写「她今天」、实际是「每个 TA 各一次」，两套口径。
   现在配额与冷却挂在 bot 级 `impulse`（`state.bot(bid)["impulse"]`），多个对象共享；
   两次之间至少 `impulse_cooldown_minutes`（默认 180）分钟，这条按她算，不按人。
   失败不退还配额：一天 2 次是上限，不是「必须用掉 2 次」——用不掉才是常态。
4. 不读 Core、不读记忆、不写状态文件以外的任何东西。日界用**她的**时区算
   （调用方传 `tz_offset_minutes`；不传才退回宿主本地时间）。
"""

from __future__ import annotations

import random
import time
from typing import Any, Dict, List, Optional

KIND_SUDDEN = "sudden_share"
KIND_MISS = "miss_you"
KIND_BORED = "boredom"
KIND_ATTENTION = "want_attention"
# 她自己的身体感受。名字带 share 是为了和 anchors.KIND_BODY（「你此刻的身体感觉」
# 那条由头）分开：那条是日程/身体状态派生出来的外部事实，这条是她在余韵里
# 或欲望涨上来时，自己想说的身体。
KIND_BODY_SHARE = "body_share"

KIND_LABELS = {
    KIND_SUDDEN: "忽然想说",
    KIND_MISS: "有点想 TA",
    KIND_BORED: "闲着闷",
    KIND_ATTENTION: "想被注意到",
    KIND_BODY_SHARE: "身体想说",
}

# 每类冲动的由头候选。写的是「她心里的那句话」，不是要发出去的成品。
# 措辞刻意保留口语，但都带一点具体性（时间、动作、体感），避免变成空泛的撒娇。
_TEXTS = {
    KIND_SUDDEN: (
        "刚想到一件小事，忽然很想说给你听",
        "手上这件事刚告一段落，第一个想到的是你",
        "刚看到一样东西，觉得你会喜欢，先记着",
    ),
    KIND_MISS: (
        "有阵子没好好说话了，忽然有点想你",
        "今天安静下来的时候，想起你上次说的那句话",
        "翻到之前聊过的内容，有点想接着往下说",
    ),
    KIND_BORED: (
        "这会儿手上空下来了，有点闷，想找人说两句",
        "等一件事的空档，忽然觉得屋里太安静",
        "今天节奏慢下来，反而有点不知道该干什么",
    ),
    KIND_ATTENTION: (
        "想让你注意到我一下，哪怕就一句",
        "你最近好像很忙，我有点想问又怕打扰",
        "有点想被你惦记一下",
    ),
}

# 「身体想说」的由头。硬边界：只写**她自己的部位与感觉**，不写动作、
# 不写对方在做什么、不写「要不要」、不解释为什么。真正的句子仍由模型写，
# 这里只给一个身体事实，避免被写成情节指令或动作安慰。
_BODY_TEXTS = {
    KIND_BODY_SHARE: (
        "下面有点湿，坐着都不太自在",
        "小腹一阵阵发热，说不上来为什么",
        "穴口发紧，动一下就能感觉到",
        "肉穴里有点胀，想并着腿待一会儿",
        "小穴一阵阵发酸，静不下来",
        "外阴还发着热，走路都有一点感觉",
        "下面湿得厉害，内裤贴得难受",
        "刚缓过来一点，穴口还肿着",
    ),
}

# 与 anchors 里禁用的四句做交叉检查：万一以后有人改了文案，这里直接拦掉。
_FORBIDDEN = {"有点想你了", "在干嘛呢", "闲着没事，跟你说句话", "突然想找你聊两句"}

# 欲望要比她自己的基线高多少，才把「身体想说」放进候选。Core 的亲近欲一天
# 最多涨 6 点，2 点是「确实比平时想」而不是随机抖动；余韵窗口不受这个限制。
BODY_DESIRE_RISE = 2.0


def _day_key(now: float, tz_offset_minutes: Optional[float] = None) -> str:
    """她那里的日期（`tz_offset_minutes` 缺省时退回宿主本地日期）。

    v4.3.0：原来只认 `time.localtime`，而候选里的 `hour` 用的是角色时区（见
    `engine._impulse_pick` 传 `_moment_of`）。同一份 `now` 两个日界：角色在
    UTC+8、宿主在 UTC-5 时，她这边的「今天」比宿主早一天开始，跨零点那几小时
    配额会在宿主日界上重置。日界与小时必须是同一个时区。
    """
    try:
        t = float(now)
        if tz_offset_minutes is None:
            return time.strftime("%Y-%m-%d", time.localtime(t))
        return time.strftime(
            "%Y-%m-%d", time.gmtime(t + float(tz_offset_minutes) * 60.0)
        )
    except (OSError, ValueError, TypeError):
        return ""


def _num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _cfg_num(cfg: Any, name: str, default: float) -> float:
    try:
        return _num(getattr(cfg, name, default), default)
    except Exception:
        return default


def quota_used(
    quota: Dict[str, Any], now: float, tz_offset_minutes: Optional[float] = None
) -> int:
    """她今天已经用掉几次冲动配额。跨天自动归零（只读，不写）。"""
    if not isinstance(quota, dict):
        return 0
    if str(quota.get("impulse_day") or "") != _day_key(now, tz_offset_minutes):
        return 0
    try:
        return max(0, int(quota.get("impulse_used", 0) or 0))
    except (TypeError, ValueError):
        return 0


def quota_left(
    cfg: Any,
    quota: Dict[str, Any],
    now: float,
    tz_offset_minutes: Optional[float] = None,
) -> int:
    """她今天还剩几次（多个对象共享）。配置为 0 或关掉时返回 0。"""
    if not bool(getattr(cfg, "impulse_enabled", True)):
        return 0
    try:
        cap = int(_cfg_num(cfg, "impulse_daily_max", 2))
    except (TypeError, ValueError):
        cap = 2
    if cap <= 0:
        return 0
    return max(0, cap - quota_used(quota, now, tz_offset_minutes))


def cooldown_left(cfg: Any, quota: Dict[str, Any], now: float) -> float:
    """距下次可用还要多少秒（0 = 现在就能用）。这条按她算，不按人。"""
    if not isinstance(quota, dict):
        return 0.0
    minutes = _cfg_num(cfg, "impulse_cooldown_minutes", 180)
    if minutes <= 0:
        return 0.0
    last = _num(quota.get("impulse_last_at", 0) or 0)
    if last <= 0:
        return 0.0
    return max(0.0, last + minutes * 60.0 - float(now))


def candidates(
    u: Dict[str, Any],
    now: float,
    *,
    tier: str = "",
    affection: float = 0.0,
    hour: Optional[int] = None,
    aftercare_until: float = 0.0,
    libido: float = 0.0,
    base_libido: float = 0.0,
) -> List[str]:
    """这一刻哪些冲动成立。顺序**不是**优先级：`pick` 在成立的类别里平权随机。

    顺序只是「判据由严到宽」的书写次序。早先这里写的是「前面的更像人、更该先
    出现」，但 `pick` 从来没有按顺序加权（见那里的说明）；注释与行为相反会让
    后来的人以为这是一条排序规则，改掉注释、不改随机。
    

    判据尽量少而硬：
    - 想被注意到：只有「确实被冷落过」（no_reply_streak ≥ 2）才成立，
      而且陌生人档不给——对没怎么说过话的人说「想被你惦记」是骚扰。
    - 有点想 TA：关系至少中等，且确实隔了 6 小时以上。
    - 闲着闷：白天到傍晚（10~21 点），不做夜间打扰。
    - 忽然想说：永远成立的兜底，一次心跳里它是最后的选择。
    """
    if not isinstance(u, dict):
        return []
    try:
        h = int(hour if hour is not None else time.localtime(float(now)).tm_hour)
    except (TypeError, ValueError, OSError):
        h = 12
    out: List[str] = []
    low = str(tier or "").lower() == "low"
    try:
        streak = int(u.get("no_reply_streak", 0) or 0)
    except (TypeError, ValueError):
        streak = 0
    last_seen = _num(u.get("last_seen", 0) or 0)
    silent_hours = (float(now) - last_seen) / 3600.0 if last_seen > 0 else 0.0
    # 身体想说：余韵里（刚收场，身体还没退下去）优先；或者亲近欲确实比
    # 她自己的基线高。只对非生人档成立——把身体细节说给一个刚认识的人，
    # 不是「表达自己」，是越界。
    _after = _num(aftercare_until, 0.0)
    _lib = _num(libido, 0.0)
    _base = _num(base_libido, 0.0)
    if not low and (
        _after > float(now)
        or (_lib > 0.0 and _base > 0.0 and _lib - _base >= BODY_DESIRE_RISE)
    ):
        out.append(KIND_BODY_SHARE)
    if streak >= 2 and not low:
        out.append(KIND_ATTENTION)
    if not low and _num(affection, 0.0) >= 30.0 and silent_hours >= 6.0:
        out.append(KIND_MISS)
    if 10 <= h <= 21:
        out.append(KIND_BORED)
    out.append(KIND_SUDDEN)
    return out


def pick(
    cfg: Any,
    quota: Dict[str, Any],
    u: Dict[str, Any],
    now: float,
    *,
    tier: str = "",
    affection: float = 0.0,
    hour: Optional[int] = None,
    aftercare_until: float = 0.0,
    libido: float = 0.0,
    base_libido: float = 0.0,
    tz_offset_minutes: Optional[float] = None,
    rng: Optional[random.Random] = None,
) -> Optional[Dict[str, Any]]:
    """取一条冲动。取不到返回 None（配额用完、冷却中、关掉）。

    `quota` 是 bot 级共享额度（`state.bot(bid)["impulse"]`），`u` 只提供
    「被冷落多久、关系多近」这类按人的判据。

    返回 {"kind", "label", "text"}；text 是要塞进 prompt 的「由头」。
    """
    if quota_left(cfg, quota, now, tz_offset_minutes) <= 0:
        return None
    if cooldown_left(cfg, quota, now) > 0:
        return None
    kinds = candidates(
        u, now, tier=tier, affection=affection, hour=hour,
        aftercare_until=aftercare_until, libido=libido,
        base_libido=base_libido,
    )
    if not kinds:
        return None
    chooser = rng or random
    # 平权随机，不按顺序加权：candidates() 已经把不成立的类别筛掉了，
    # 再人为让「想被注意到」优先，就会变成每次被冷落都先说那一句。
    kind = chooser.choice(kinds)
    texts = (
        _BODY_TEXTS[KIND_BODY_SHARE]
        if kind == KIND_BODY_SHARE
        else (_TEXTS.get(kind) or _TEXTS[KIND_SUDDEN])
    )
    text = chooser.choice(texts)
    if text in _FORBIDDEN:
        text = _TEXTS[KIND_SUDDEN][0]
    return {"kind": kind, "label": KIND_LABELS.get(kind, "忽然想说"), "text": text}


def note_used(
    quota: Dict[str, Any], now: float, tz_offset_minutes: Optional[float] = None
) -> None:
    """用掉一次她今天的额度。调用方在**真的发出**之后才调，失败不记账。

    注：配额与冷却都在这里写，是因为「试过但被闸门拦下」不该消耗她的任性额度——
    她并不会因为消息没发出去就少想一次。
    """
    if not isinstance(quota, dict):
        return
    day = _day_key(now, tz_offset_minutes)
    if str(quota.get("impulse_day") or "") != day:
        quota["impulse_day"] = day
        quota["impulse_used"] = 0
    try:
        quota["impulse_used"] = max(0, int(quota.get("impulse_used", 0) or 0)) + 1
    except (TypeError, ValueError):
        quota["impulse_used"] = 1
    quota["impulse_last_at"] = float(now)
