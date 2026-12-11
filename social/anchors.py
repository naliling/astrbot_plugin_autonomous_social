"""由头（anchor）：每一次主动开口都得有一个具体的事。

为什么要有这个模块
------------------
v1.19 之前，触发一个主动消息的只有两种来源：

* **念头攒满了**（`contenders`）——那是个**计时器**，不是理由。提示词问的是
  「这一刻你到底想不想说点什么」，一个关于*说话*的问题；答案形态必然是
  「想表达此刻的孤独和饥饿感」这种第三人称祈使句，而它又能直接当正文发出去。
* **问候窗口**——有事由，但由头是 `_GREET_REASON_*` 那个**固定句池**，每天
  抽一句，池子不消耗。

真实 197 条发送记录把这两条都验死了：

* 同一个插件、同一个人（记录里的 `naliling`），`why` 是「刚热上饭，顺口问下
  人还在没」「话说到一半断了」的那几条，读起来完全像人；`why` 是「念头攒到
  2.80」的那 82 条，几乎全是「想表达…」「肚子饿…撒娇」。
* 某一个晚上 23 条全是「窝在沙发追剧…困了…晚安」——同一件事连说 23 遍。

所以：**念头不该是触发器，它只是节奏**。有具体的事才发，没有就不发。

## 由头的三个性质
1. **真实**：全部由插件已持有的数据派生（Core 契约、对方说过的话、她自己的承诺），
   不是让模型现编。
2. **一次性**：派生出来的**当场消费**（`used_at` 记下），同一个事由一辈子只出现
   一次。这一条专治「23 条沙发追剧」。
3. **不重复**：用过的进冷却（`ANCHOR_COOLDOWN`），冷却期内既不重发、也不重新派生
   出同一句。
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from .textutil import OUTSIDE_WORDS as _OUTSIDE_WORDS, outside_lead as _outside_lead
from .textutil import balance_brackets, is_quotable
from .conversation_quality import has_recent_weather_mention

# 一个人身上同时挂着几条「还没用过的事」
#
# v1.28.7：5 → `ANCHOR_MAX`（8）。
#
# 为什么必须抬：派生侧的产能早就超过它了。`_derive_from_state` + `derive_extras`
# 现在能产出 **15 类以上**（dreams/recent/wake/doing/done×4/next×2/wants×2/
# ongoing×5/said×2/feelings×2/body×2/节日/天气，v1.28.7 又加了 topics），
# 而 `prepare_round_anchors` 里 `limit = min(limit, ANCHOR_MAX)`、`add_anchor`
# 的池子也只装这么多——于是**第 6 条起当场被挤掉**，用户看到的就是
# 「每次都是同样那几个话题」：不是没素材，是漏斗只容得下 5 条。
#
# 代价：`u["anchors"]` 数组变长（未用的最多 8 条 + 已用的避重记录）。
# 一条记录约 120 字节，8 条 ≈ 1 KB/人；180 人规模下 state.json 多不到 200 KB，
# 而它本来就已经按人存着 conversation/topics 这些重字段。
#
# **这不等于一轮发 8 条**：漏斗放宽只让「手上有什么」更完整，一轮说几件仍由
# `ANCHOR_ROUND_PER_USER`（引擎侧，默认 2）与关系档最小间隔管着。
ANCHOR_MAX = 8
# 一条由头文本最多多长。**拼装与存储必须用同一个上限**：拼装处若把上限卡得比它小，
# 句子末尾的模板（右引号、「后来呢」）会被切掉，产出一个未闭合的「引号
# （`你上次说的「明天面试`）。所以片段各自量好自己的尺寸，模板拼完不再二次截断。
ANCHOR_TEXT_MAX = 40
# 用过之后多久可以再用同一件事（秒）。它同时也是「已用记录」的寿命：冷却期内这条记录
# 既是避重依据、也不再是候选；冷却一过就淘汰，同一件事可以重新派生。
#
# 原来还有一个更长的 ANCHOR_HISTORY(45 天)，但它被有效期(≤24h)封着、从来活不到那天
# ——一个写了却永不生效的窗口比没有更误导人，收掉。
ANCHOR_COOLDOWN = 7 * 86400.0
# 一条由头最多试几次。**发出才算消费**；模型写砸了（被验收层拦下）只记一次失败，
# 下一轮还能再试——一次抽风不该让这个话题冷 7 天。但也不能无限重试。
ANCHOR_MAX_TRIES = 2

# 由头种类，按「有多硬」排
#
# 这里原来还有 KIND_PROMISE / KIND_LOOP / KIND_THREAD 三个，注释写着「她自己答应
# 过的」/「对方提过、还没下文」/「话说到一半断了」——但**全仓库没有任何地方产出
# 它们**。三个 kind 一直占着 TTL 表、优先级表、理由表和 `anchor_meta` 的 mode
# 分支，实际一条都没生成过。245 个真实用户的运行态实测分布是
# {derived: 839, miss: 250, greet: 109, weather: 1}，三者均为 0。
#
# 「承诺」与「话说到一半」这两种语义确实有用，但它们的**生产者不在这个模块**：
# `threads.py` 已经用一条更完整的链路发出 category=promise / presence 的线索
# （认领人、due、live_promises 都在那边）。anchors 这边再留一份同名的空壳，只会
# 让「由头」和「线索」两套机制看起来都管这件事、实际都没管。所以按「删掉永远不
# 为真的分支」处理，而不是在这里补一套重复的抽取逻辑。
#
# 老状态里若存过这三种 kind：`_KIND_TTL` 走 KIND_TTL_FALLBACK、`KIND_RANK` 走
# 默认 9（最低优先级）、`_REASON_BY_KIND` 走 KIND_DERIVED 的措辞，都能安全降级，
# 且它们的 TTL 最长 24h，不会长期滞留。
KIND_CUE = "cue"           # 对方说的时间锚点到期了
KIND_DERIVED = "derived"   # 从她自己的状态派生的一件具体的事
KIND_MISS = "miss"         # Legacy persisted kind; not generated from elapsed silence
KIND_GREET = "greet"       # Legacy persisted kind; no longer generated

_LEGACY_SILENCE_ONLY_ABOUT = frozenset({
    "有点想你了",
    "在干嘛呢",
    "闲着没事，跟你说句话",
    "突然想找你聊两句",
})
KIND_HOLIDAY = "holiday"   # 节日：今天是个节，顺口提一句
KIND_WEATHER = "weather"   # 天气：外头变了样（下雨/降温），一句观察
# v1.28.0：梦。Core 2.28 起契约的 `day.dreams` 才给这个字段；旧版 Core 没有，
# 派生时自然拿不到（不是错误，是「今天没梦可分享」）。用户原话：
# 「白天/凌晨我觉得要加上梦境」——梦是她自己的生活里最像「分享」的一类。
KIND_DREAM = "dream"
# v1.28.5：刚刚发生的事够重。Core 2.29 起契约的 `event` 才给这个字段；旧版 Core 没有，
# 派生时自然拿不到（不是错误，是「这会儿没有这样一件事」）。
# 与梦同级（rank 2）：它和梦一样有时效——Core 那边保鲜期只有 30 分钟，
# 被骂了一句却隔半天再说，那已经不是「刚刚」了。
KIND_RECENT = "recent"
# v1.28.6：她刚醒。Core 2.28 起契约的 `wake` 块给 `asleep/wake_at/inertia_minutes_left/
# last_sleep_hours`。醒来那几分钟是真人最会发一句的时候（「刚醒」「睡到现在」），
# 而原来派生全看「在做什么」，于是她刚睁眼却说「正在厨房煮饭」。
# rank 与梦同级：它和梦一样只在那几分钟里成立。
KIND_WAKE = "wake"
# v1.28.6：体感。Core 契约的 body 轴一直在给 sleep_pressure/hunger/discomfort/
# arousal/last_sleep_hours，而**从来没有一条由头用过它们**。真人主动开口里
# 「困死了」「饿到胃疼」是很常见的一类，只要它是真的（跨过阈值才说）。
KIND_BODY = "body"
# v1.28.6：她正在做的下一件事。`day.next` 原来只取第一条拼「接下来是X」，
# 而 Core 给的是**列表**（最多两条）。真人说「等下要去」比「接下来是要去」自然。
# 单独一类而不是并进 KIND_DERIVED：它有时效（那件事开始之前），且措辞要避开
# 「接下来是」这种报幕腔。
KIND_PLAN = "plan"

# ── 一条用过的由头是**怎么结束的** ──────────────────────────────
#
# 原来「真发出去过」与「试满作废」在记录上完全一样（都只是把 `used_at` 写上），
# 运行指标与事后排障都分不出来：两条只在 `use_count` 上差一点，而跨用户撞车那一路
# 又另写一个 `reason` 字符串——三种去向三种记法。现在统一成一个字段、三选一。
RETIRED_SENT = "sent"          # 真发出去过（consume）
RETIRED_FAILED = "failed"      # 试满 ANCHOR_MAX_TRIES 都没写成（mark_failed）
RETIRED_CROSS = "cross_user"   # 这件事刚发给过别人，主动让位（drop_anchor）

# ── 有效期：按性质分三类 ──────────────────────────────────────────
#
# 真人主动开口的时机几乎都在「状态刚发生变化」的那一刻，不是「每两小时检查一次够
# 多久」。所以由头带的是**有效期**而不是冷却：
#
#   A 她这边刚发生（做完一件事、体感变了、天气变了）——事情做完的那一刻顺嘴说一句，
#     过了两小时再说就奇怪了。
#   B 时段性的（午休、收工、天黑了）——到这个时段结束为止。
#   C 对方那边的（TA 说了新的话、有新的未完事项）——本来就可能隔一天才想起来问。
#
# 过期即作废，**不补发**。这跟以前不同：以前是「错过了就没有」，所以一天只发得出
# 两条；现在 Core 那边一天发生几次变化就有几次机会。
TTL_SELF_EVENT = 2 * 3600.0
TTL_DAY_PART = 3 * 3600.0
TTL_PEER_EVENT = 24 * 3600.0
# 最短的一档：**只在那几分钟里成立**的事（她刚醒）。见 KIND_WAKE。
# 也是表外 kind 的兜底寿命（见 KIND_TTL_FALLBACK）。
TTL_JUST_NOW = 1 * 3600.0

_KIND_TTL = {
    KIND_DERIVED: TTL_SELF_EVENT,
    KIND_MISS: TTL_DAY_PART,
    KIND_GREET: TTL_DAY_PART,
    KIND_CUE: TTL_PEER_EVENT,
    KIND_HOLIDAY: TTL_DAY_PART,
    KIND_WEATHER: TTL_SELF_EVENT,
    KIND_DREAM: TTL_DAY_PART,
    # 刚刚发生的事：比派生类短一档。Core 那边保鲜期只有 30 分钟，
    # 而由头池自己还会再放一会儿（等一个合适的开口时机）——
    # 但不该放到「明天再说」。2 小时和 KIND_DERIVED 同级。
    KIND_RECENT: TTL_SELF_EVENT,
    # 刚醒：只在那几分钟里成立。Core 的睡眠惯性默认几分钟，
    # 给它 1 小时是「睡醒后那一阵子」，再长就是拿陈事当新事说。
    KIND_WAKE: TTL_JUST_NOW,
    # 体感：饿/困是会变的，但跨过阈值之后那几分钟里它是稳定的。
    KIND_BODY: TTL_SELF_EVENT,
    # 「等下要做X」：那件事开始之前有效。时段类同级。
    KIND_PLAN: TTL_DAY_PART,
}

# 表外的 kind 用的兜底寿命。
#
# 这里原来立着一个 `ANCHOR_TTL = 14 天`，看着像「派生由头的总寿命」，实际 9 种已知
# kind 在 `_KIND_TTL` 里全都有各自的值，它一次都不会生效——一个永不生效的数字比没有
# 更误导人（照着它调参、照着它排障，都调不到、也排不出）。
#
# 取**最短**的那一档（她这边刚发生的事，2h；她刚醒更短，1h）：忘了登记的 kind
# 不该悄悄多活 24 小时、白占着 ANCHOR_MAX 个位置。用例
# `test_11_every_known_kind_has_a_ttl` 盯着「有无遗漏」，
# `test_11_fallback_is_the_shortest_bucket` 盯着「兜底不高于任何已知档」，
# 这个兜底只是双保险。
KIND_TTL_FALLBACK = TTL_JUST_NOW

# 「这个布尔字段算真吗」的词表。与 `desire.truthy` / Core 的 `_as_bool` 同一套口径：
# Core 的布尔字段可能是字符串（配置面板、手改 state.json、老版本迁移都能写出来），
# 而 `bool("false")` 是 True。这里不 import desire（那边 import 本模块，会成环），
# 所以留一份**同样的**词表；改词表时两处一起改。
_TRUTHY_WORDS = frozenset({
    "1", "true", "yes", "y", "on", "t", "是", "真", "开", "开着的", "睡", "睡着",
})

# 「刚醒」这条由头认为 `wake_at` 还算新的窗口。Core 的 `wake_at` 是 epoch、
# 跨天不清（回退到 `last_wake_at`，后者可能是很久以前那次醒），所以必须判新鲜度——
# 否则三天前醒的觉也能派生出「刚睡醒」，一句假话。
# 2 小时而不是 1 小时：与 KIND_WAKE 的 TTL 对齐，窗口内她随时可能找到开口的时机。
WAKE_FRESH_SECONDS = 2 * 3600.0
# `wake_at` 比 now 还大多少算「时钟不一致」而不是「还没醒」。两边跑在同一台机器上，
# 但 state.json 可能被手改、也可能 Core 换了时区。容忍 10 分钟，超过就当读不出来。
WAKE_CLOCK_SKEW_SECONDS = 600.0

# Numeric ranks preserve stable ordering for stored anchors. Legacy miss/greet kinds remain
# readable, while silence-only items are filtered before selection.
KIND_RANK = {
    KIND_CUE: 1,
    # 梦排在第二档：刚醒那阵子最想说的就是它，比「今天想去」更具体、更有画面。
    KIND_DREAM: 2,
    # 刚刚发生的事与梦同级：它和梦一样有时效，而且是她心里正过着一件事。
    KIND_RECENT: 2,
    # 刚醒与梦同级：醒来头几分钟最想说话，而且只在那几分钟里成立。
    KIND_WAKE: 2,
    KIND_HOLIDAY: 3,
    KIND_MISS: 4,
    KIND_GREET: 5,
    KIND_DERIVED: 6,
    # 体感排在派生类之后、天气之前：它是真的（跨阈值才说），但
    # 「困死了」比「我刚从健身房回来」更像随口一句，不该抢在那类前面。
    KIND_BODY: 6,
    # 「等下要做X」与派生类同级：都是她自己的生活，只是时间朝向不同。
    KIND_PLAN: 6,
    KIND_WEATHER: 7,
}


def _f(x: Any) -> float:
    """容错取时间戳/计数：读不出来、或非有限值，一律当 0.0（等同字段缺失）。

    nan/inf 放行的后果是静默的，而且每个调用点表现都不同：
      * `live_anchors` 的 `int(_f(a["tries"]))` → ValueError 带走该用户整轮派生
      * `consume` 的 `int(_f(a["use_count"])) + 1`、`mark_failed` 的 `int(_f(a["tries"])) + 1` 同样抛
      * `now - used < ANCHOR_COOLDOWN`（`used_at=nan`）→ 恒 False，冷却形同不存在
      * `due and due > now`（`due=nan`）→ 恒 False，那条由头永远「已经到点」
      * `exp and exp <= now`（`expire_at=nan`）→ 恒 False，永不淘汰，长期占住 ANCHOR_MAX 的槽
    归零以后这些都变成**确定行为**：0 就是「这个字段没写」。用过的由头再被派一次的风险
    由独立台账 `_remembered` 兜（见 `_note_used`），不靠这条记录本身活着。
    """
    try:
        out = float(x or 0)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def _finite(x: Any) -> Optional[float]:
    """读得出且有限就返回，否则 None。

    与 `_f` 的分工：`_f` 给「0 是个合法默认值」的场合（时间戳、计数）；
    `_finite` 给「没有值就该整段略过、不许编一个 0」的场合（渲染给模型看的话）。
    """
    try:
        out = float(x)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _corrupt(data: Dict[str, Any], key: str) -> bool:
    """这个字段「在、但读不出来」吗（坏字符串 / nan / inf）。

    `_f` 把读不出来的值归 0，而 0 在这些时间戳字段上的语义正好是「从没用过 / 没有约束」
    ——于是坏值等于**永久放行**：冷却失效、试次上限失效、那条由头永远「已经到点」。
    `_f` 的归零只在「字段整个缺失」（老数据）时才是对的，所以判断时要区分两者：
    字段缺失 → False（按 0 处理）；字段在但读不出来 → True（调用方跳过这条记录）。
    """
    if key not in data:
        return False
    return _finite(data.get(key)) is None


def _s(x: Any) -> str:
    try:
        return str(x or "").strip()
    except Exception:
        return ""


def _talk_ts(u: Dict[str, Any], last_talk: Optional[float] = None) -> float:
    """「上次跟 TA 说话」的时刻。

    以 Core 的 `last_interaction`（每条消息都记）为准，没有才退回社交层自己的
    `last_seen`——后者只在社交层自己观察到消息时才更新，实测会落后 Core 几小时到
    几天，于是把「TA 刚说过话」误报成「好久没理你了」。
    """
    try:
        ts = float(last_talk)
    except (TypeError, ValueError):
        ts = 0.0
    return ts if ts > 0 else _f(u.get("last_seen"))


# ── 关系热度分档 ──────────────────────────────────────────────────
#
# **为什么不按好感度绝对值分档。**
# 有运营为了让用户更好攻略，会把初始好感度设成 40 之类；聊久了直接飙到 80。
# 只看绝对值的话，这种人和「一直停在 80 但从不回话」的人是同一档——而该被多找的
# 恰恰是前者。Core 存着 `mood.base_affection`（基线）和 user 级 `first_met`（认识多久），
# 所以**涨幅**和**认识时长**是拿得到的，互动量与回复率则一直在插件自己账上。
#
# 三档只决定三件事：最小间隔、由头池多大、能不能主动发。低档另有一条「试两次不成即
# 停发」——真人不会一直追一个不回话的人。

TIER_HIGH = "high"
TIER_MID = "mid"
TIER_LOW = "low"

# 各档的最小间隔（分钟）。高档很近，因为她常聊；低档隔一个半小时，试试就好。
#
# v4.0.0：LOW 由 720 改成 270。表里是**相对**中档 60 的比例，而 min_gap_minutes
# 默认 20，所以实际间隔 = 20 × 档位/60 —— LOW 从 240 分钟（4 小时）降到 90 分钟。
# 原因：新装上的人第一周只排得进「4 小时考虑一次」，再叠上被冷落拉远就是一天一条，
# 「主动」在体感上等于没有（线上 24 小时 62 条投递里新联系人一条都没有）；理由：
# 90 分钟仍是「问问就好」的克制节奏，不是刷屏——每小时上限、待回复门禁、安静
# 时段、念头门槛全部照旧，改的只是「她多快可以再想起这个人」。
TIER_MIN_GAP_MINUTES = {TIER_HIGH: 20, TIER_MID: 60, TIER_LOW: 270}

# 「新联系人」判据（v4.0.0）。旧代码把 first_met 一路传进 relation_tier 却**从来
# 没用过**，于是「刚认识的人」和「聊了半年但好感低的人」被算成同一档，一起按
# 生人档 4 小时一次；而被冷落乘数又把刚认识、还没回过话的人越推越远。
# 现在落成两条：首次见面未满 3 天，或上次开口已超过 7 天（走了再回来，等于重新
# 认识一次，不该继续按「被冷落」往后退）。
NEW_CONTACT_WARMUP_DAYS = 3.0
NEW_CONTACT_COOLDOWN_DAYS = 7.0
# 各档同时挂几件事。**上限不许超过 ANCHOR_MAX**：池子本身只收 ANCHOR_MAX 条未用的
# 由头（见 `add_anchor`），原来写 12/8/4 的时候高档那两档是假的——`live_anchors(limit=12)`
# 永远取不满（池里最多 5 条），分档在这一维上等于没有；更糟的是派生循环会一路
# `picked.append` 到 12，而每加一条都可能把池子里最不急的那条挤掉，于是 `picked`
# 里留下**池子里已经没有的**悬空记录，`consume` / `mark_failed` 全都找不到它。
# 现在三档都在池子容量之内，高的那档就等于满池。
#
# v1.28.7：跟着 ANCHOR_MAX 5→8 一起抬（8/6/4）。**高档拿满**：她常聊的那个人
# 本来就该有最多的事可讲。比例仍是 2:1.5:1，没有变得更陡。
TIER_POOL_MAX = {TIER_HIGH: 8, TIER_MID: 6, TIER_LOW: 4}

# 涨幅：关系从起点长出来多少才算「真的在升温」
# 绝对好感低于这个值，且没涨过 → 封在中档以下
TIER_AFFECTION_FLOOR = 25.0
TIER_WARMTH_HIGH = 25.0
TIER_WARMTH_MID = 8.0
# 互动量：最近这些天对方说了多少句（按消息条数，粗一点够用）
TIER_TALK_HIGH = 20
TIER_TALK_MID = 8
# 回复率：她发出去的话，对方接了多少
TIER_REPLY_HIGH = 0.6
TIER_REPLY_MID = 0.3


def is_new_contact(
    user: Dict[str, Any],
    *,
    first_met: Optional[float] = None,
    now: float = 0.0,
) -> bool:
    """她该不该把这个人当「刚认识 / 刚回来」对待。

    两条判据（v4.0.0）：首次见面未满 NEW_CONTACT_WARMUP_DAYS 天，或上次开口已经
    超过 NEW_CONTACT_COOLDOWN_DAYS 天。first_met 拿不到时退到账本里最早的一条记录
    ——那是「第一次见面」在社交层唯一能自证的东西。

    读不出时间就返回 False：**不知道**不等于**刚认识**。把读不出来的当新人，
    等于让一个老关系每隔几天被重新当第一次对待。
    """
    if not now:
        return False
    stamp = _finite(first_met)
    if stamp is None or stamp <= 0:
        stamp = 0.0
        for item in _conversation(user):
            ts = _f(item.get("ts", 0))
            if ts > 0 and (not stamp or ts < stamp):
                stamp = ts
    if stamp > 0:
        age = now - stamp
        # 未来时间（时钟被回拨/写坏）当「刚见面」之外的情况处理：age 为负说明
        # 这个时间戳不可信，不据此认定新联系人。
        if 0 <= age < NEW_CONTACT_WARMUP_DAYS * 86400.0:
            return True
    last = _finite(user.get("last_seen", 0))
    if last is not None and last > 0 and (now - last) > NEW_CONTACT_COOLDOWN_DAYS * 86400.0:
        return True
    return False


def relation_tier(
    user: Dict[str, Any],
    *,
    affection: Optional[float] = None,
    base_affection: Optional[float] = None,
    first_met: Optional[float] = None,
    now: float = 0.0,
    recent_days: float = 7.0,
) -> str:
    """这个人跟她的关系有多热——三档之一。

    输入里最关键的是**涨幅**（现在的好感 - 基线），它不受「初始值被调高」影响。
    绝对好感只当参考，不单独决定档位。
    """
    # 读不出来 / 非有限一律当 0：未知好感不是「很高」。原来裸 float 放行 nan，
    # 于是 `aff < TIER_AFFECTION_FLOOR` 恒为 False，一个好感度坏掉的用户会被判成
    # 中档、按中档的间隔去主动找人（这与 reasoning.relationship_tier 是同一个坑）。
    aff = _finite(affection)
    if aff is None:
        aff = 0.0
    base = _finite(base_affection)
    warmth = (aff - base) if base is not None else aff * 0.5

    # 最近这段时间对方说了多少句
    cutoff = now - recent_days * 86400.0 if now else 0.0
    talk = 0
    for item in _conversation(user):
        if str(item.get("dir", "")) == "out":
            continue
        ts = _f(item.get("ts", 0))
        if ts >= cutoff or not cutoff:
            talk += 1

    try:
        sent = int(user.get("proactive_sent", 0) or 0)
        replied = int(user.get("proactive_replied", 0) or 0)
    except (TypeError, ValueError):
        sent = replied = 0
    reply_rate = (replied / sent) if sent >= 3 else 0.0

    def _as_newcomer(tier: str) -> str:
        """刚认识 / 刚回来的人按中档起步（v4.0.0）。

        只把**生人档**往上提一档，不动已经很热的档；而且档位只决定「多快可以再
        找一次」，不改变「够不够格开口」——念头门槛、待回复、安静时段、发送路径
        一行不动。旧行为里 first_met 传进来是死参数，新联系人一律按 4 小时一次排，
        于是「主动」在第一天根本看不见。
        """
        if tier == TIER_LOW and is_new_contact(user, first_met=first_met, now=now):
            return TIER_MID
        return tier

    # 分档的主依据是**涨幅**与互动，绝对好感只作参考。但它仍有一条硬约束：
    # 一个人从来没对你有过好脸色（好感低且没涨），即使聊得多，也不能当成「很熟」——
    # 那会让模型拿着错误的关系判断去开口。
    if aff < TIER_AFFECTION_FLOOR:
        return _as_newcomer(TIER_LOW)
    if warmth >= TIER_WARMTH_HIGH or (reply_rate >= TIER_REPLY_HIGH and talk >= TIER_TALK_HIGH):
        return TIER_HIGH
    if warmth >= TIER_WARMTH_MID or (reply_rate >= TIER_REPLY_MID and talk >= TIER_TALK_MID):
        return TIER_MID
    return _as_newcomer(TIER_LOW)


def tier_note(tier: str, affection: Optional[float], warmth: Optional[float]) -> str:
    """把档位写成一句人话给模型看——它要靠这句判断「现在找 TA 合不合适」。"""
    label = {TIER_HIGH: "你们很熟", TIER_MID: "算熟", TIER_LOW: "其实没怎么说过话"}.get(tier, "关系一般")
    bits = [label]
    # 用 _finite 而不是裸 float：nan 能通过 `float()`，于是 `f"{nan:.0f}"` 把字面
    # 「nan」直接写进提示词（实测 `tier_note('mid', nan, nan)` →
    # `'算熟、TA 对你的好感 nan、比刚开始高了 nan'`）。读不出来就整段略过，
    # 不许编一个 0 —— 「好感 0」和「不知道好感」对模型是两句完全不同的话。
    if affection is not None:
        value = _finite(affection)
        if value is not None:
            bits.append(f"TA 对你的好感 {value:.0f}")
    if warmth is not None:
        value = _finite(warmth)
        if value is not None:
            bits.append(f"比刚开始高了 {value:.0f}")
    return "、".join(bits)


# ── 池 ────────────────────────────────────────────────────────

def load_anchors(u: Dict[str, Any]) -> List[Dict[str, Any]]:
    """读出这个人身上挂着的全部由头（未用的 + 冷却中的）。"""
    raw = u.get("anchors")
    out: List[Dict[str, Any]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and _s(item.get("about")):
                out.append(item)
    return out


def prune_anchors(u: Dict[str, Any], now: float) -> None:
    """丢掉彻底过期的：用过的过了冷却，或任何一条过了自己的有效期。

    这里**不再把未用过的当过期**。原来的判据 `used_at + ANCHOR_HISTORY > now`
    对未用过的（`used_at=0`）恒为假，于是每调一次 `prune_anchors` 就把本轮刚派生的
    候选抹掉——而 `prune_anchors` 在 `add_anchor` / `live_anchors` / `prepare_round_anchors`
    里都会被调。后果是：一轮里派生了两条以上时，只有最后一条留在池子里，
    而引擎取的是 `picks[:1]`（第一条）——发出去后 `consume` 找不到它，`used_at` 永远
    写不上，下一轮同一件事又被重新派生；`mark_failed` 也失效，试次上限形同虚设。

    现在：未用的由头**留到自己的 expire_at**（派生类 2h、时段类 3h、对方那边 24h）；
    用过的留到冷却（避重靠它）——`consume` 会把它的 expire_at 推到冷却末，所以它不会
    像以前那样被那条短有效期提前抹掉，7 天冷却才真的成立。
    """
    kept = []
    for a in load_anchors(u):
        # 时间戳读不出来的记录直接扔掉：`_f` 归零后 `exp` 是 0，而 `if exp and exp <= now`
        # 对 0 恒假 —— 一条垃圾记录从此永不淘汰，长期占住 ANCHOR_MAX 的槽，把正常候选
        # 挤出去（实测 `expire_at=nan` 的记录 prune 之后还在）。正常记录都带这两个字段
        # （`add_anchor` 必写），读不出来就是坏的；`used_at` 坏掉时它的「用过了」也没法
        # 抄进台账（`_note_used` 需要那个时间戳），只能丢。
        if any(_corrupt(a, k) for k in ("used_at", "expire_at")):
            continue
        used = _f(a.get("used_at"))
        exp = _f(a.get("expire_at"))
        if used and used + ANCHOR_COOLDOWN <= now:
            continue
        if exp and exp <= now:
            # 用过的记录过期了，但它**还在冷却期内**——先把「这件事用过了」抄进独立
            # 台账（`_note_used`），再扔掉记录。老状态的记录带着当初那条短 TTL
            # （派生类 2h），池子一 prune 避重就跟着没了，同一件事两小时后又能重新
            # 派生、再发给同一个人。
            if used:
                _note_used(u, _s(a.get("about")), used, why=_s(a.get("retired")))
            continue
        kept.append(a)
    if len(kept) != len(load_anchors(u)) or kept != u.get("anchors"):
        u["anchors"] = kept


# 存量清理标记（每个 bot 一条）：开关关掉之后只清一次。
SELF_NARRATION_PURGE_KEY = "self_narration_purged"
# 池子里属于「她今天在干什么」的两种 kind。`KIND_DERIVED` 里还混着 feelings / idle
# 这类正常来源，一起清掉的代价是丢几条「今天挺空的」，下一轮 Core 会重新给；
# 反过来按文本猜模板会漏掉 `done`（它本身没有模板前缀）。
_SELF_NARRATION_KINDS = (KIND_DERIVED, KIND_PLAN)


def purge_self_narration_anchors(bot_state: Dict[str, Any]) -> int:
    """（v4.0.0 起在开关打开时是空操作）清掉池子里已经派生好的自述由头，返回条数。

    为什么要清存量：由头是「先派生进池子、之后才被消费」的（派生类 TTL 2 小时），
    开关关掉只能阻止**新**派生，池子里躺着的旧条目还能被念两小时——用户看到的
    就是「改了怎么还在播报我干了啥」。启动时清一次，开关才真的当场生效。

    幂等：清过就在 bot 状态里打标记，之后不再扫。

    v4.0.0：开关重新打开后这里必须变成空操作。它本来是为「关掉开关」服务的——
    开关一开，清存量就等于把**刚派生出来的正当由头**删掉，而且是启动时静默删除，
    主人只会看到「她怎么又不说话了」。要重新关掉整类自述，改
    SELF_NARRATION_ENABLED 即可；存量由头 TTL 只有 2 小时，自然过期，不需要清。
    """
    if SELF_NARRATION_ENABLED:
        return 0
    if not isinstance(bot_state, dict) or bot_state.get(SELF_NARRATION_PURGE_KEY):
        return 0
    dropped = 0
    for user_state in (bot_state.get("users") or {}).values():
        if not isinstance(user_state, dict):
            continue
        pool = user_state.get("anchors")
        if not isinstance(pool, list):
            continue
        kept = [
            item for item in pool
            if not (isinstance(item, dict) and item.get("kind") in _SELF_NARRATION_KINDS)
        ]
        dropped += len(pool) - len(kept)
        user_state["anchors"] = kept
    bot_state[SELF_NARRATION_PURGE_KEY] = True
    return dropped


# 「最近用过的事」独立记一本账，不挂在由头池上。
#
# 避重（`_remembered`）原来只在 `u["anchors"]` 里找 `used_at` 还在冷却期里的记录，
# 于是避重成不成立，取决于那条记录**有没有在池子里活下来**：池子满了会被挤掉、
# 状态保留会把池子整个清空、老记录还带着当初的短 TTL 被 prune 掉——任何一次池外
# 淘汰都让避重整体失效，同一件事又能被重新派生一遍（「23 条沙发追剧」的成因）。
_ANCHOR_USED_KEY = "anchor_used"
_ANCHOR_USED_KEEP = 64

def _used_log(u: Dict[str, Any]) -> List[Dict[str, Any]]:
    log = u.get(_ANCHOR_USED_KEY)
    return log if isinstance(log, list) else []


def _note_used(u: Dict[str, Any], about: str, now: float, why: str = "") -> None:
    """把「这件事用过了」记进独立的那本账——池子怎么清都不影响避重。

    `why` 是结束方式（RETIRED_*），排障时不用再去池子里交叉比对（池子可能已经空了）。
    """
    text = _s(about)
    if not text:
        return
    log = [
        r for r in _used_log(u)
        if isinstance(r, dict)
        and _s(r.get("about")) != text
        and now - _f(r.get("at")) < ANCHOR_COOLDOWN
    ]
    log.append({"about": text, "at": now, "why": _s(why)})
    u[_ANCHOR_USED_KEY] = log[-_ANCHOR_USED_KEEP:]


def _remembered(u: Dict[str, Any], now: float) -> set:
    """最近已经用过的由头文本——派生时拿它避重。

    池内记录与独立台账两处都看：前者是既有状态（老数据里只有它），后者是
    「记录已经不在池子里了，但这件事还在冷却里」的那部分。
    """
    out = set()
    for a in load_anchors(u):
        used = _f(a.get("used_at"))
        if used and now - used < ANCHOR_COOLDOWN:
            out.add(_s(a.get("about")))
    for r in _used_log(u):
        if not isinstance(r, dict):
            continue
        at = _f(r.get("at"))
        if at and now - at < ANCHOR_COOLDOWN:
            text = _s(r.get("about"))
            if text:
                out.add(text)
    return out


def add_anchor(
    u: Dict[str, Any],
    kind: str,
    about: str,
    *,
    due: float = 0.0,
    now: float = 0.0,
    ttl: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """挂一条由头。同一件事不重复挂。返回挂上去的那条（重复时返回 None）。

    有效期默认按种类走（见 _KIND_TTL），也可以显式给。
    """
    if ttl is None:
        ttl = _KIND_TTL.get(str(kind or KIND_DERIVED), KIND_TTL_FALLBACK)
    # 截到 ANCHOR_TEXT_MAX，与 `offer` 用的是**同一个**上限：两边不一致的话，返回给
    # 调用方的文本和存进池子的文本会不一样，`consume` / `mark_failed` 按文本查找就
    # 找不到对象了。
    text = _s(about)[:ANCHOR_TEXT_MAX]
    if not text:
        return None
    prune_anchors(u, now)
    for a in load_anchors(u):
        if _s(a.get("about")) == text:
            return None
    # v2.2.7 / issue #14：池外那本「用过什么」的账也要查。
    #
    # 上面那个循环只看**池子里还在**的记录；池子满了会挤掉、状态保留会清空、老记录
    # 到 TTL 会被 prune 掉——任何一次池外淘汰，同一件事就能被重新挂上、重新派一遍。
    # `_remembered` 本来就是为「池子清空后仍然记得」写的（派生路径在用），
    # 这里漏了它，于是「窝在沙发追剧」这类由头在池外淘汰后照样复活。
    if now and text in _remembered(u, now):
        return None
    item = {
        "kind": str(kind or KIND_DERIVED),
        "about": text,
        "due": _f(due) or (now if now else 0.0),
        "used_at": 0.0,
        "use_count": 0,
        "expire_at": (now if now else 0.0) + ttl,
    }
    # ⚠️ 必须**同时保留已用过的那些**。它们是「已消费记录」：派生时靠它避重，
    # 冷却期也靠它算。只留未用的会把消费记录抹掉，于是同一句由头每轮被重新派生
    # 出来一次——表现是消息一条发不出去、模型却一直白转（实测 5 天 135 次调用 0 条送达）。
    all_items = load_anchors(u)
    used_items = [a for a in all_items if _f(a.get("used_at"))]
    free_items = [a for a in all_items if not _f(a.get("used_at"))]
    free_items.append(item)
    # 未用的最多 ANCHOR_MAX 条，满了挤掉最老的（已用的不参与这个上限）。
    # 注意这是**存储**上限，而实际每轮能派生的条数更少——未用的会被 prune 当过期丢掉
    # （见 prune_anchors 的说明），所以真正起作用的是「一条用完就让位」。
    #
    # 淘汰必须从**最不急的那条**开始（`due` 最大的先走）。原来按 `due` 升序 `pop(0)`
    # 挤掉的是 `due` 最近、最该先发的那条：刚派生的新由头 `due=now` 会被自己立即挤出
    # 池子，而这里仍把它返回给调用方 → 悬空记录（`consume` / `mark_failed` 都找不到它），
    # 同一句话每轮重新派生、白烧 LLM。池里若已有 5 条带未来 `due` 的由头
    # （如 cue 由头），这个人此后任何新由头都发不出去。
    while len(free_items) > ANCHOR_MAX:
        victim = max(
            (a for a in free_items if a is not item),
            key=lambda a: _f(a.get("due")) or now,
            default=None,
        )
        if victim is None:
            break          # 池里只剩刚加入的这条，不能再淘汰
        free_items.remove(victim)
    u["anchors"] = used_items + free_items
    return item


def live_anchors(
    u: Dict[str, Any],
    now: float,
    limit: int = ANCHOR_MAX,
    kinds: Optional[Tuple[str, ...]] = None,
) -> List[Dict[str, Any]]:
    """现在能用（已到点、没在冷却、没过期）的由头，按「有多硬」再按到期排。

    `kinds` 限定只取某几类。念想通道必须这么限：它只说「关于 TA 的话」，
    而主路径的存量由头是「她今天在干什么」——两类混在一起时，念想通道会拿到一条
    自述由头，然后因为「正文里没有你」被自己的验收拦下，表现为「念想一条都发不出去」。
    """
    prune_anchors(u, now)
    out: List[Dict[str, Any]] = []
    for a in load_anchors(u):
        if kinds is not None and _s(a.get("kind")) not in kinds:
            continue
        # 状态坏掉的记录一律跳过，不拿它去开口。四个字段都用 `_corrupt` 判，而不是靠
        # `_f` 归零：归零在 `used_at` 上等于「从没用过」（冷却失效）、在 `due` 上等于
        # 「已经到点」（永远到点）、在 `expire_at` 上等于「永不过期」。字段整个缺失的
        # 老数据不算坏（`tries` 平时就不存在）。它自己的 `expire_at` 到点会由
        # `prune_anchors` 收走，所以跳过不会把它永久留在池子里。
        if any(_corrupt(a, k) for k in ("used_at", "tries", "due", "expire_at")):
            continue
        used = _f(a.get("used_at"))
        if used:
            if now - used < ANCHOR_COOLDOWN:
                continue                      # 冷却中
        if int(_f(a.get("tries"))) >= ANCHOR_MAX_TRIES:
            continue                          # 试过了，写不出来
        due = _f(a.get("due"))
        if due and due > now:
            continue                          # 还没到点
        exp = _f(a.get("expire_at"))
        if exp and now > exp:
            continue
        out.append(a)
    out.sort(key=lambda a: (KIND_RANK.get(_s(a.get("kind")), 9), _f(a.get("due")) or now))
    return out[: max(1, int(limit))]


def consume(u: Dict[str, Any], about: str, now: float) -> None:
    """标记某条由头已用过：**真发出去了**。

    同时把它的 expire_at 推到冷却末：这条记录从此是「避重依据」而不再是候选，寿命该跟着
    冷却走，而不是被当初那条短有效期（派生类 2h）提前抹掉——不然 7 天冷却形同虚设。

    记账分两处写：池内记录（`retired=sent`，看得见来源）+ 独立台账（池子被清也还在）。
    池内那条找不到也照样记台账——消息确实发出去了，这件事就该被避开。
    """
    _note_used(u, about, now, why=RETIRED_SENT)
    for a in load_anchors(u):
        if _s(a.get("about")) == _s(about):
            a["used_at"] = now
            a["tries"] = 0
            a["use_count"] = int(_f(a.get("use_count"))) + 1
            a["expire_at"] = now + ANCHOR_COOLDOWN
            a["retired"] = RETIRED_SENT


# ── 派生 ──────────────────────────────────────────────────────

def _short(text: Any, n: int = ANCHOR_TEXT_MAX) -> str:
    s = _s(text)
    return s[:n] if s else ""


def _clause(text: Any, n: int) -> str:
    """按停顿截到 n 字以内，别在句子中间硬切；截完再删掉单边的括号/引号。

    给**整句原文**用（Core 的天气 `env`、对方说过的原话片段）：那种句子没有模板
    兜着，硬切出来的「外面下着大雨，风也很」就是一句断话，而「你上次说今天加班到
    十一点整个人，后来好点没」也一样。模板拼接的片段各自量好了尺寸，不需要它。

    截断本身会把成对括号切成单边——线上真实由头
    「你上次说那不奇怪了……(温柔地揉，后来好点没」里的 `(` 就是这么来的。
    这里返回的片段会被拼进**给模型看的**模板（`你上次说{clause}，后来好点没`、
    天气由头），所以清洗必须在截断之后做，见 `textutil.balance_brackets`。
    """
    s = _s(text)
    if not s or len(s) <= n:
        return balance_brackets(s)
    head = re.split(r"[，。！？；、,.!?;]", s, maxsplit=1)[0]
    return balance_brackets(head if 0 < len(head) <= n else s[:n])


# ── 「她今天在干什么」这一类由头（v2.2.48 关掉 → v4.0.0 重新打开 + 门槛）──
#
# 用户反馈（原话）：「发言很严重 这是谁造成的？要么删掉要么成背景别影响到所有
# 角色」「发言看起来很傻！」。日志里她的主动开口是
# 「刚费力把碗洗好」「整理着衣柜」「折腾这厚被套比去外面走一圈都累」——
# 全是把自己日程里的琐事当成搭话的理由。
#
# 这不是模型编的，是这里喂的：`_derive_from_state` 把 `day.doing` / `day.done` /
# `day.next` / `day.wants` / `ongoing` 派生成「由头」，模型照着念。
# 线上 245 个用户的由头分布是 `{derived: 839, miss: 250, greet: 109, weather: 1}`
# —— 839 条全是这一路，于是「主动开口」实际变成了「隔一阵子汇报我在干什么」。
#
# v2.2.48 的做法是整类关掉，于是她只在**真有话说**的时候开口：梦、刚发生的事
# （被夸/被骂/被敷衍）、刚睡醒、饿/困/乏、对方说过的话、沉默太久、节日、天气变了。
# 没有这些就沉默
# ——`engine._anchored_picks` 拿不到由头会直接 `return []`，那个人不进队
# （`engine.py:8212`「没有由头的人不进队——没什么可说的就别说话」）。
#
# **只影响「派生」**：存量池里已经挂着的这类由头不再新派，但池子不清——派生类
# TTL 只有 2 小时，老记录两小时内自然过期，不需要迁移状态。
#
# 旧行为是关掉它（v2.2.48～v3.1.x 默认 False）。v4.0.0 改为 True 并加了证据门槛
# （见下面的 _self_narration_ok）；要彻底关掉：改回 `False` 即可，其余代码不用动。
#
# 为什么整类关掉不是答案：关掉之后她的主动开口里**再也没有自己的事**，剩下的全是
# 梦/天气/节日/追问——读起来像一个只会关心你的客服，而不是一个在过日子的人。
# 用户这次的要求正是「她有自己的生活」，所以问题不在「说不说自己的事」，而在
# 「说的是不是一件事」：839 条傻由头的共同点是**短的、纯家务的流水**。
SELF_NARRATION_ENABLED = True

# 自述由头的证据门槛（见 _self_narration_ok）。数字与时间词、地点物件、引语都算
# 「具体」；_CONCRETE_RE 故意宽一点——宁可放过一句具体的话，也别把「下午在门诊
# 接待」这种真内容挡在外面。
#
# 为什么不再一刀关掉：关掉之后她**再也不会自己说在干什么**，用户反馈就变成了
# 另一个方向——「她怎么从来不主动说自己的事」「像个客服」。所以这次不是原样
# 打开，而是只放行有证据的那一类：
#   * 太短的空话（「正在忙」）不要，拼进模板等于没说；
#   * 必须带具体细节，否则就是「在忙自己的事」；
#   * 纯家务流水（洗碗/收拾/扫地/叠被套…）除非同时带结果或体感（累/终于/结果/
#     差点/没想到/开心/烦…）——「终于把衣柜收拾完了，累死」是人话，「整理着衣柜」不是。
# 关系还在「其实没怎么说过话」那一档时不产出自述：陌生人不需要知道你刚洗完碗。
_SELF_NARRATION_MIN_LEN = 5
# 纯家务流水：这类「我在干什么」说出来最像汇报，除非带结果/体感。
_CHORE_WORDS = (
    "洗碗", "洗好", "洗衣服", "收拾", "整理", "扫地", "拖地", "擦", "叠",
    "晾", "倒垃圾", "刷", "打扫", "做饭", "买菜", "淘米", "换床单", "套被套",
)
# 结果/体感：有这些就不是「流水」，是「过完了一件事」。
_OUTCOME_WORDS = (
    "累", "饿", "困", "乏", "酸", "疼", "终于", "总算", "结果", "差点", "没想到",
    "开心", "烦", "气", "满足", "松了口气", "冷", "热", "才",
)
# 时间词与虚词：算「信息量」时先摘掉。它们让句子变长，却不带来任何内容——
# 「刚把碗洗好了」和「洗碗」说的是同一件事。
_CHORE_FILLERS = (
    "正在", "还在", "刚刚", "刚才", "刚", "一下", "一遍", "一次", "把", "被",
    "了", "完", "过", "的", "地", "得", "今天", "上午", "中午", "下午", "晚上",
    "早上", "起来", "开始", "继续", "在",
)
# 摘掉这些之后还剩多少字才算「有内容」（≥3）：「在厨房煮饭」剩「厨房」够格，
# 「整理着衣柜」剩「衣柜」不够，「正在洗碗」剩 0 更不够。
_SELF_NARRATION_CHORE_MIN_CONTENT = 3


# 生人档还允许说多少百分比自己的事（v4.1.0）。原来是 0（硬门）。
# 按文本哈希取模，不用 random：同一个由头每次判断结果一致，测试可复现。
LOW_TIER_SHARE_PERCENT = 35


def _low_tier_share(text: str) -> bool:
    """生人档这一条由头能不能说自己的事。确定性（同文本同结果）。"""
    raw = str(text or "")
    if not raw:
        return False
    bucket = sum((i + 1) * ord(ch) for i, ch in enumerate(raw)) % 100
    return bucket < LOW_TIER_SHARE_PERCENT


def _self_narration_ok(text: str, *, chore_sensitive: bool = True) -> bool:
    """这条「她在干什么」够不够格当由头（v4.0.0）。

    只做减法，不改写：够格就原样用，不够格就当没有——不编一句更像样的话，
    因为「没什么可说的」本来就是正确答案。

    判定刻意做成两条短规则，而不是「必须含数字/时间词」那种硬指标：Core 给的
    任务名本来就很具体（「写完那封信」「练一首新曲子」），一条硬指标会把它们
    全挡在外面，只剩带数字的那几条——那不是「有证据」，那是「只留好看的」。
    真正该拦的是**短的、纯家务的流水**：它们是当初 839 条傻由头的全部来源。

    家务那一条用「摘掉家务词与时间词之后还剩几个字」判，而不是「整句多长」：
    旧写法（整句 < 14 算流水）把「正在整理个案笔记」也当成了流水，可它剩下来
    的「个案笔记」明明是一件事。剩下的字太少（< 3）才是流水。
    """
    s = _s(text).strip()
    if len(s) < _SELF_NARRATION_MIN_LEN:
        return False
    if not chore_sensitive:
        return True
    if any(w in s for w in _OUTCOME_WORDS):
        return True
    if not any(w in s for w in _CHORE_WORDS):
        return True
    rest = s
    for w in sorted(_CHORE_FILLERS, key=len, reverse=True):
        rest = rest.replace(w, "")
    for w in _CHORE_WORDS:
        rest = rest.replace(w, "")
    rest = rest.strip("，,。.！!～~、 ")
    return len(rest) >= _SELF_NARRATION_CHORE_MIN_CONTENT


def _derive_from_state(
    body: Dict[str, Any], u: Dict[str, Any], now: float, taken: set,
    *, last_talk: Optional[float] = None,
    kinds: Optional[Dict[str, str]] = None,
    tier: str = "",
) -> List[str]:
    """从她自己的真实状态里，派生出「一件具体的事」。

    只认插件**确实知道**的事实：Core 契约里的日程（刚做完/正在做/接下来/想做的/
    梦到的）、没做完的事、体感、她与对方的沉默时长。天气不在这里——它归
    `derive_extras`（KIND_WEATHER，变了 + 6 小时闸），见下面那段说明。
    没有新的事实就返回空列表——那正是「没什么可说的」的正确表达。

    `kinds` 是给调用方的可选回填表：返回值是**文本**（派生本身不关心 kind），
    但 `prepare_round_anchors` 挂池子时要知道「这条是梦」——梦有自己的档位和理由句
    （`KIND_DREAM`），不能一律记成 `KIND_DERIVED`。不传就保持旧行为。
    """
    out: List[str] = []
    body = body if isinstance(body, dict) else {}
    activity = body.get("activity") if isinstance(body.get("activity"), dict) else {}
    day = body.get("day") if isinstance(body.get("day"), dict) else {}

    def offer(text: str, kind: str = KIND_DERIVED) -> None:
        # 上限与 `add_anchor` 的存储上限是同一个数：碎片各自量好尺寸再拼，模板
        # （引号、「后来呢」）永远不会被这一层切掉。原来这里统一 `_short(text, 14)`，
        # 于是**每一条**派生由头都被从尾巴上剁掉一截——不是零星几条，是所有。
        text = _short(text, ANCHOR_TEXT_MAX)
        if not text or text in taken:
            return
        taken.add(text)
        out.append(text)
        if kinds is not None:
            kinds[text] = kind

    def offer_self(
        text: str, kind: str = KIND_DERIVED, *, chore_sensitive: bool = True,
    ) -> None:
        """「她今天在干什么」这一类由头（v4.0.0：重新打开 + 证据门槛）。

        见 `SELF_NARRATION_ENABLED` 上面那段：doing / done / next / wants /
        ongoing 五处都走这里。**别的来源不走**——梦、刚发生的事、刚醒、体感、
        对方说过的话、沉默时长仍然是「她真有话说」的凭据。

        两道门：关系档（LOW 不说自己的琐事）+ 证据门槛（`_self_narration_ok`）。
        tier 取不到（空串）时按 MID 放行——宁可多说一句，也别因为状态里没这个
        字段就把整类由头静默掉。
        """
        if not SELF_NARRATION_ENABLED:
            return
        if not _self_narration_ok(text, chore_sensitive=chore_sensitive):
            return
        # 关系档（v4.1.0 起从硬门改成概率）：生人档不再「一句自己的事都不许说」。
        # 硬门的实际后果是——刚认识的人永远只收到问句和天气，读起来像客服。
        # 现在只留下 LOW_TIER_SHARE_PERCENT 百分比，并且记 low_tier，让裁决记录
        # 能看出「这条是越了半档发出去的」。
        if tier == TIER_LOW:
            if not _low_tier_share(text):
                return
            kind = kind or KIND_DERIVED
        offer(text, kind)

    # ①-dream 她刚醒时还记得的梦（v1.28.0，Core 2.28 起 `day.dreams`）。
    #
    # 用户原话：「白天/凌晨我觉得要加上梦境」。梦是她自己的生活里最像「分享」的
    # 一类：具体、有画面、不需要对方接。只取 1 条（多条的梦读起来像在报梦单）；
    # 同一段梦文本的重复由由头冷却与「已用过」挡掉。旧版 Core 没有这个字段，
    # `day.get("dreams")` 不是列表就什么都不做——不编。
    #
    # **为什么排在最前面派生**：梦的档位（`KIND_DREAM`，rank 2）比所有派生类都高，
    # 而且它有时效——只有刚醒那阵子说才自然。而 `prepare_round_anchors` 的候选顺序
    # 就是这里的产出顺序，池子满 3 条时排在后面的候选根本进不去（引擎取的是
    # `picks[:1]`）。放在末尾等于永远轮不到它。
    dreams = day.get("dreams")
    if isinstance(dreams, list):
        for item in dreams[:1]:
            if item is None or isinstance(item, (dict, list, tuple, set)):
                continue                      # 脏数据（契约是外部输入）
            text = _s(item).strip()
            if not text:
                continue
            offer(f"梦到{_short(text, 16)}", KIND_DREAM)
            break

    # ①-recent 刚刚发生的事够重（v1.28.5，Core 2.29 起契约的 `event`）。
    #
    # 她被夸了/被骂了/被敷衍了——这是唯一一种「她自己心里正过着一件事」的由头。
    # 原来的派生全看她**在做什么**（梦、doing、done、next、wants、ongoing），
    # 于是她被骂了一句之后主动找你，说的还是天气和节日。
    #
    # 排在梦之后、doing 之前：它和梦一样有时效（Core 那边保鲜期 30 分钟），
    # 池子满 3 条时排在后面的候选根本进不去。
    #
    # **不当成「她做了什么」说**：由头是给模型的开场素材，这里只递那句话本身，
    # 要不要提、怎么提由它定。旧版 Core 没有这个字段 → 空 dict，什么都不做。
    event = body.get("event")
    if isinstance(event, dict):
        phrase = _short(event.get("phrase"), ANCHOR_TEXT_MAX)
        if phrase:
            offer(phrase, KIND_RECENT)

    # ①-recent-wake 她刚醒（v1.28.6，Core 2.28 起契约的 `wake` 块）。
    #
    # 原来派生只看「在做什么」，于是她刚睁眼说的还是「正在厨房煮饭」——日程
    # 还没翻到那一段。醒来头几分钟是真人最会发一句的时候，而 `wake` 块
    # 从 2.28 起就在契约里，从没人读过。
    # 排在 recent 之后、doing 之前：它和梦一样只在那几分钟里成立。
    _wake = _wake_cue(body, now)
    if _wake:
        offer(_wake, KIND_WAKE)

    # `day.doing` 与 `activity.schedule_event` 都是外部契约字段：`3`、`True` 这类
    # 脏数据会被 `_s` 翻成 "3" / "True"，拼出「正在3」这种不是人话的由头
    # （审核 P3-16）。相邻的 `day.done` 早就只认 str（见下面那圈循环），
    # 这里补齐同一道门：非字符串就退回 `activity.schedule_event`，两边都不是
    # 字符串就当没有。
    doing = ""
    for _candidate in (day.get("doing"), activity.get("schedule_event")):
        if isinstance(_candidate, str) and _candidate.strip():
            doing = _short(_candidate, 12)
            break
    # 「忙手里的活」「忙自己的事」这种 doing 是空话：拼成「正在忙手里的活」等于没说，
    # 而模型拿到这种由头只会顺着编一句更空的。真实记录里这类由头出现过 11 次
    # （「刚忙完忙自己的事」×5、「刚忙完醒神」×6）。
    #
    # v1.28.0：`day.doing` 是**此刻正在做**，不是「刚做完」——原来拼「刚忙完{doing}」
    # 会产出「刚忙完在厨房煮饭」这种自相矛盾的话（用户反馈的语义错误）。改成「正在」。
    # doing 有时本身就以「在」开头（Core 的 event 名常写成「在厨房煮饭」），
    # 再补一个「正在」会得到「正在在厨房煮饭」，与 Core `_with_at` 的叠字判据一致处理。
    if doing and not is_vague_doing(doing):
        offer_self(f"正在{doing}" if not doing.startswith("在") else doing)

    # 「刚做完」：`day.done` 本身已经带「下午/傍晚」这类时间词，直接说就是一件具体
    # 的事，不用再套模板（套了反而会得到「刚忙完下午在门诊接待」）。
    #
    # v1.28.7：2 → `DONE_MAX`（4）条。Core 的 `day_phrases(past_limit=3)` 给的是
    # **最近 210 分钟内**刚做完的三件，我们原来只取前两条——第三件白丢。
    # 取 4 是为了给旧状态/别的写方留一条余量（它们可能给得更多），
    # 真正起作用的仍是 Core 那三件。这不是放宽口径，是把已经拿到的事实用上。
    # 「才醒」是说状态不是做事，和 vague doing 一样滤掉。
    done = day.get("done")
    if isinstance(done, list):
        for item in done[:DONE_MAX]:
            # **只认字符串**。契约是外部输入：`3`、`True`、`3.5` 这些非字符串
            # 会被 `_s` 翻成 "3" / "True" / "3.5"，变成一条由头——
            # 而「她刚做完 3」不是人话。None / dict / list 由下面那道 isinstance 挡，
            # 数字与布尔走这里。
            if not isinstance(item, str):
                continue                      # 脏数据（契约是外部输入）
            text = item.strip()
            if not text or "才醒" in text or is_vague_doing(text):
                continue
            offer_self(text)

    # 「接下来」：`day.next` 是**列表**（Core 给最多两条），原来只用第一条，
    # 白丢了一条。v1.28.6 起两条都给，各自一条由头（KIND_PLAN）。
    for item in _plan_cues(body):
        # 计划类不设家务门槛：「接下来是回家做饭」是日程，不是流水（流水是
        # 已经做完的家务细节）。而且日程往往就这么短，设门槛等于把计划全拒掉。
        offer_self(f"接下来是{item}", KIND_PLAN, chore_sensitive=False)

    # 天气**不在这里**（v1.28.0）。
    #
    # v1.27.41 在这里加了「变了 + 6 小时」的闸，但 `derive_extras` 同时还在用
    # `_notable_weather` 直接往池子里塞一条天气——同一场雨会挂出两条由头
    # （一条「中雨…」、一条「外头中雨…」），而且后一条绕过了闸。现在天气只剩
    # `derive_extras` 一个入口、一套闸（也是 `KIND_WEATHER` 该在的地方），
    # 生活类由头因此天然排在它前面（prepare_round_anchors 先派生生活、再补 extras）。

    # 沉默时长是一句真实的话，但**不能按天数逐天变**。写成 f"快{N}天没说话了" 的话，
    # 每天都是一句新的话：既不会被「已用过」挡掉（于是每天都能重新派生），
    # 又和上一句说的是同一件事——这正是真实记录里「某一晚 23 条沙发追剧」的成因。
    # 所以只用**几个固定的档位**，每档一辈子只出现一次，用完就没有了。
    # ⓪ 她今天**自己想做**的事。
    #
    # 这是最好的一类：她真想去某地、真想去看什么，说出来有内容、有画面，
    # 而且是她自己挑的——比天气有意思，也不像工作。
    wants = day.get("wants")
    if isinstance(wants, list):
        for item in wants[:2]:
            text = _s(item).strip()
            if not text:
                continue
            body_txt = _short(text, 12)
            # 别拼成「想去拐去那家书店」——模型给的 event 本身常带「去/想」。
            # 想做的事（wants）同计划：是她自己的意愿，不是家务流水。
            if body_txt.startswith(("去", "来", "拐去", "拐到", "过去")):
                offer_self(f"她今天{body_txt}", chore_sensitive=False)
            elif body_txt.startswith("想"):
                offer_self(f"她今天{body_txt}", chore_sensitive=False)
            else:
                offer_self(f"她今天想去{body_txt}", chore_sensitive=False)

    # ① 她手上还没做完的那件事（Core 那边跨天跟着的 `ongoing`）。
    #
    # 这是**最好**的一类：她今天确实在干这件事，说出来有内容、有上下文，
    # 而且明天还能接着说——不像天气（说完就没了）也不像沉默时长（说一次就过期）。
    for task in _ongoing_tasks(body):
        offer_self(f"还在{_short(task, 14)}")

    # ①-bis 她最近**做过**的事：**已删除**（v1.27.39）。
    #
    # 原来这里调 `_life_log_done(body, now)`，读 `body["life_log"]` 里 `kind=="did"`
    # 的条目。但它永远不可能命中，两处断在同一个地方：
    #   1. `core_bridge` 从不映射 `life_log` 这个键（Core 侧存在 `self.life_log`，
    #      契约里没有它）→ 拿到的永远是 None；
    #   2. 就算映射了，Core 的经历账本条目是 `{text, uid, at, until, src}`，**没有
    #      `kind` 字段**，而 Core 也没有任何一处写「did」条目。
    # 与其留一条永远不产出、却让读代码的人以为「刚做完X」在工作的死路，不如删掉。
    # 要恢复它，先让 Core 在账本里写 `kind`，再在 `core_bridge` 里映射——两步都得做。

    # ② 她突然想起 TA 说过的一件事。
    #
    # 真人主动开口很少是「我这边发生了什么」，更多是「诶你上次说的那个」。
    # 账本里的 `said` 就是这个用途，之前只在 prompt 里当背景给模型看，
    # 没有人拿它当由头——于是这类最自然的开口方式从来没被用过。
    for item in _said_recent(u, now):
        # 片段自己量好尺寸（模板「想起你之前说的」7 字 + 24 = 31 ≤ ANCHOR_TEXT_MAX）。
        # 原来这里一个字的余量都没留，全靠 offer 的 14 字硬切——切出来的正是句子中间。
        offer(f"想起你之前说的{_short(item, 24)}")

    # ③ 今天特别闲。
    #
    # 有了它，「没什么事」也能成为开口的理由——真人闲下来确实会冒一句。
    # 不用它的话，一到没事做的时段她就只能彻底安静，而那正是「想找人说说话」
    # 真实发生的时候。
    #
    # 注意 `feelings` 在契约里是**列表**（`[{text, weight}]`），不是字典。
    # 之前按字典取，这一行一执行就抛 AttributeError，而调用方的 except 把它吞成
    # 空列表 —— 整条由头派生路径静默死掉（实测 222 次调用 0 产出）。
    if _is_idle(body):
        offer("今天挺空的")

    # ④ 此刻的体感（v1.28.6）：饿 / 困 / 不舒服 / 欠觉。
    #
    # Core 契约的 body 轴从 v1 起就在给 sleep_pressure / hunger / discomfort /
    # sleep_debt，而**从来没有一条由头用过它们**。真人主动开口里「困死了」
    # 「饿到胃疼」是很常见的一类，只要它是真的。
    # 阈值见 `_body_cue`：低于阈值不提，否则就是拿读数当台词。
    for text in _body_cue(body):
        offer(text, KIND_BODY)

    # ⑤ 她此刻正想着的那件事（Core 的 feelings 里已经排过显著度）。
    #
    # 契约的 `feelings` 是 `[str]`（`link.build_contract` 按显著度取前三条），
    # 正是「她这会儿心里最响的三句话」。原来只有 `_is_idle` 读它、而且只为了
    # 判「今天挺空的」——其余两句（「今天到这会」「手上正在做」这类）被丢掉。
    # 这里把**不是**活动描述、也不空话的那几条当由头：它们比天气具体，
    # 且是 Core 自己挑出来的，不是我们编的。
    for text in _feeling_cues(body):
        offer(text, KIND_DERIVED)

    # ⑥ 她自己的生活线（v4.3.6）。
    #
    # 排在这里而不是最前：Core 给了 activity/day/event 时，那些是**真的**，
    # 这一层只是 Core 没数据时的兜底；排在这里也让它天然落后于梦、刚发生的事这类
    # 有时效的由头（池子满了它们先占位）。
    #
    # 为什么必须有这一层：线上 state.json 里每个用户只剩「很久没见了」一条，
    # 说明前面六类在真机上全空——没有这一层，她就只能靠沉默时长开口。
    if not out:
        try:
            from .life import life_cues
            for text in life_cues(u, now):
                offer(text)
        except Exception:
            # 生活线是锦上添花，坏掉不能连累整条派生链（派生链一断就是彻底哑掉）
            pass

    # ⑦ 关系档案（v4.3.9）：认识多久、最早聊过什么、她自己记下的那几件事。
    #
    # 为什么放在生活线之后、沉默时长之前：它不依赖别人此刻在不在，只要有档案就能开口，
    # 且比「很久没见了」具体——真机上每个人只剩那一句的空洞，根源就是没有任何专属于
    # 这个人的素材。档案为空（老记录、store_text 关过）时这一层自然不出东西。
    if not out:
        try:
            from . import profile as _relprofile
            cue = _relprofile.gist_line(u)
            if cue:
                offer(cue, KIND_DERIVED)
        except Exception:
            pass

    seen = _talk_ts(u, last_talk)
    if seen and now > seen:
        hours = (now - seen) / 3600.0
        if hours >= 24 * 7:
            offer("很久没见了")
        elif hours >= 24 * 3:
            offer("好几天没联系了")
        elif hours >= 20:
            offer("昨天之后就没顾上了")
    return out


# 原句自己已经交代了方位时，不要再补一层前缀。Core 的 `weather.env` 给的就是
# 「外面在下雨」这种**整句**，硬加「外头」得到的是「外头外面在下雨」。
# 判据与词表搬到了 `social/textutil.py`：`groupflow.icebreak_topics` 原来各写了一份
# `f"外头{text}"`，同一个毛病在破冰链路上又犯一次。这里保留私有别名，
# 名字不变、行为不变（`_OUTSIDE_WORDS` / `_outside_lead` 见上面的 import）。


def _notable_weather(body: Dict[str, Any]) -> str:
    """外头「变了样」才值得专门说一句：下雨下雪、大热大冷。

    多云、晴、气温 20℃ 这种太平常，拿它当由头等于没话找话。
    """
    weather = (body or {}).get("weather")
    if isinstance(weather, dict):
        weather = weather.get("env") or weather.get("weather")
    text = _s(weather)
    if not text:
        return ""
    if any(w in text for w in ("雨", "雪", "雷", "雹", "雾", "霾")):
        return _clause(_outside_lead(text), 16)
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*[℃°]", text)
    if m:
        try:
            temp = float(m.group(1))
        except ValueError:
            temp = None
        if temp is not None and (temp <= 5.0 or temp >= 33.0):
            return _clause(_outside_lead(text), 16)
    return ""


def derive_extras(
    u: Dict[str, Any], body: Dict[str, Any], now: float, taken: set
) -> List[Tuple[str, str]]:
    """A1/L2：再补两类由头——节日 与 天气。返回 [(kind, text)]。

    节日来自 Core 契约（可预测的客观事实，不让模型现编）；天气只在「变了样」时才有
    意义（见 `_notable_weather`）。
    """
    out: List[Tuple[str, str]] = []

    def offer(kind: str, text: str) -> None:
        # 同 `_derive_from_state.offer`：模板自己量好，这一层只兜底、不二次截断。
        text = _short(text, ANCHOR_TEXT_MAX)
        if not text or text in taken:
            return
        taken.add(text)
        out.append((kind, text))

    body = body if isinstance(body, dict) else {}
    holiday = _short(body.get("holiday"), 12)
    if holiday:
        offer(KIND_HOLIDAY, f"今天是{holiday}")
    # v1.28.0：天气必须与 `_derive_from_state` 走**同一道闸**（变了 + 6 小时未说过，
    # 进池后调用 `mark_weather_told`），不能再用 `_notable_weather` 直接进池子——
    # 那一路绕过了闸，于是「节日/天气 extras」成了天气的侧门，天气又变成默认台词
    # （用户原话：主动消息「只有天气，不会真的找话题」）。`_notable_weather` 只留作
    # 「这场天气值不值得当话头」的第一道筛选（多云/20℃ 不算），不是闸的替代品。
    if _notable_weather(body):
        earned = weather_worth_telling(u, body, now)
        if earned:
            before = len(out)
            offer(KIND_WEATHER, earned)
            if len(out) > before:  # 真进了池子才算「说过」
                mark_weather_told(u, body, now)
    return out


# 「忙手里的活」「忙自己的事」这种 doing 是空话：拼成「刚忙完忙手里的活」等于没说，
# 模型拿到这种由头只会顺着编一句更空的。线上真实记录里这类由头出现过 11 次
# （「刚忙完忙自己的事」×5、「刚忙完醒神」×6），消息读起来就是「刚忙完事」。
_VAGUE_DOING = (
    "忙手里的活", "忙自己的事", "忙点事", "忙事情", "处理事情", "手头的事",
    "手边的事", "自己的事", "发呆", "休息", "闲着", "在家", "没什么", "没事",
)


def is_vague_doing(text: str) -> bool:
    """这句「在做什么」是不是等于什么都没说。

    只按**词表**判，不按长度：「追剧」「加班」「通勤」都是两个字，但它们是具体的事。
    """
    t = _s(text).strip()
    # 一个字不构成「在做什么」（「嗯」「忙」）；两个字可能是具体的（「追剧」「加班」）。
    if len(t) <= 1:
        return True
    return any(word in t for word in _VAGUE_DOING)


# ── 天气：只在**变了**的时候才值得说 ────────────────────────────
#
# 天气是唯一「永远有、永远具体」的素材：别的由头（手上在做的事、没做完的事、想做的事）
# 都可能空，天气不会空。于是它变成了默认台词——线上真实记录就是「不是天气就是天气」：
# 「天亮了」「今早阴冷」「天还阴着」「你那边也冻透了罢」连着几条。
#
# 加两道闸：① 和上次说过的**一字不差**就不说；② 距上次说天气不足 6 小时也不说
# （天气偶尔一小时里变一次，不该因此又开一次口）。
WEATHER_SEEN_KEY = "weather_seen"
WEATHER_SEEN_AT_KEY = "weather_seen_at"
WEATHER_REPEAT_MIN_SECONDS = 6 * 3600.0


def _weather_text(body: Any) -> str:
    """从契约的 weather 里取一句人话。取不到返回空串（不编）。"""
    weather = (body or {}).get("weather") if isinstance(body, dict) else None
    if isinstance(weather, dict):
        weather = weather.get("env") or weather.get("weather")
    return _s(weather).strip()


def weather_worth_telling(u: Dict[str, Any], body: Any, now: float) -> str:
    """这次值得说的天气；不值得返回空串。"""
    text = _weather_text(body)
    if not text:
        return ""
    last = _s((u or {}).get(WEATHER_SEEN_KEY))
    if last == text:
        return ""
    try:
        at = float((u or {}).get(WEATHER_SEEN_AT_KEY) or 0.0)
    except (TypeError, ValueError):
        at = 0.0
    if at > 0 and now - at < WEATHER_REPEAT_MIN_SECONDS:
        return ""
    return _short(text, 16)


def mark_weather_told(u: Dict[str, Any], body: Any, now: float) -> None:
    """记下「这次说过天气了」。

    记在**派生**的时候而不是发送成功之后：这一层的目的是别让天气变成默认台词，
    宁可偶尔少说一次，也不要因为「没发出去」而下一轮再说一遍同样的天气。
    """
    text = _weather_text(body)
    if not text or not isinstance(u, dict):
        return
    u[WEATHER_SEEN_KEY] = text
    try:
        u[WEATHER_SEEN_AT_KEY] = float(now or 0.0)
    except (TypeError, ValueError):
        u[WEATHER_SEEN_AT_KEY] = 0.0


def _is_idle(body: Dict[str, Any]) -> bool:
    """她此刻闲不闲。

    `feelings` 有三种形状，都得认：

    * `list[str]`——**契约实际给的就是这个**（`link.build_contract` 的 `feelings`
      是 `[str]`，按显著度取前几条）。以前这里只认 `list[dict]`，于是字符串元素全被
      `isinstance(item, dict)` 跳过，「今天挺空的」这条由头**一次都没产出过**；
    * `list[dict]`——旧版/别的写方给 `[{"text":…, "weight":…}]`；
    * `dict`——`{"spare": 0.8}` 这种老形状。
    """
    feelings = (body or {}).get("feelings")
    if isinstance(feelings, dict):
        try:
            return float(feelings.get("spare", 0.0) or 0.0) >= 0.72
        except (TypeError, ValueError):
            return False
    if isinstance(feelings, list):
        for item in feelings:
            if isinstance(item, dict):
                text = str(item.get("text", "") or "")
            elif isinstance(item, str):
                text = item
            else:
                continue
            if "很闲" in text or "挺闲" in text or "不忙" in text:
                return True
    return False


def _ongoing_tasks(body: Dict[str, Any]) -> List[str]:
    """Core 契约里「她还没做完的事」。

    接不到就返回空——那是没装 Core 或者她今天确实没有跨天的事，
    两种都不该编一个出来。

    v1.28.7：3 → `ONGOING_MAX`（5）条。Core 契约的 `ongoing` 是自己截到 3 的
    （`link.build_contract` 里 `[:3]`），所以这里多取两条在**当前** Core 下是
    空转；但它是**写方可能给更多**的那类字段（`ongoing_tasks` 是另一个键名，
    形状也不同），上限放宽不改变当前行为，只为对面的升级留出空间。
    """
    out: List[str] = []
    for holder in (body or {}).get("ongoing"), (body or {}).get("ongoing_tasks"):
        if isinstance(holder, list):
            for item in holder:
                text = _s(item if isinstance(item, str) else
                          (item or {}).get("what", "") if isinstance(item, dict) else "").strip()
                if text:
                    out.append(text)
    return out[:ONGOING_MAX]


# v1.28.7：两条来源的取用上限。**都不是放宽口径**，是把已经拿到的事实用上：
# * `DONE_MAX`：Core 的 `day_phrases(past_limit=3)` 本来就按「最近 210 分钟内」
#   给三件，我们原来只取前两条；取 4 是给别的写方留一条余量。
# * `ONGOING_MAX`：Core 契约自己截到 3（`link.build_contract` 的 `[:3]`），
#   这里放宽在当前 Core 下是空转，只为对面升级留空间。
DONE_MAX = 4
ONGOING_MAX = 5


# ── 刚醒 / 体感 / 待办（v1.28.6）────────────────────────────────
#
# 三类新的由头来源，全部读 Core 契约里**早就给了**、却从来没人当由头用的字段：
#
# * `wake`（2.28 起）：醒来状态。原来派生只看「在做什么」，于是她刚睁眼
#   说的还是「正在厨房煮饭」——日程还没翻页。
# * `body` 轴（sleep_pressure / hunger / discomfort / arousal / last_sleep_hours，
#   v1 契约起就有）：真人主动开口里「困死了」「饿到胃疼」是很常见的一类。
# * `day.next`（v1 契约起就是列表）：原来只取第一条，白丢了一条。
#
# **每一条都必须跨阈值**才说，否则就是拿读数当台词——那是「状态播报」，
# 不是「想说什么」。阈值写在各自的注释里。


def _wake_block_of(body: Dict[str, Any]) -> Dict[str, Any]:
    """从身体视图里取 `wake` 块。

    `core_bridge._build_self_view` 把它放在 `day.wake`（与 dreams/event 同级的
    「今天」块），而契约原文里它在**顶层**（与 ongoing/wants 同级）。两处都认：
    上层调用点传过来的可能是桥接后的视图、也可能是契约原文。
    """
    body = body if isinstance(body, dict) else {}
    top = body.get("wake")
    if isinstance(top, dict):
        return top
    day = body.get("day")
    if isinstance(day, dict):
        inner = day.get("wake")
        if isinstance(inner, dict):
            return inner
    return {}


def _wake_cue(body: Dict[str, Any], now: Optional[float] = None) -> str:
    """她刚醒：一句关于「睡醒」的由头。没醒/不新鲜就空串。

    只认 Core 2.28 起的 `wake` 块（`asleep` 为假且 `wake_at` 有值）。
    拿不到（旧 Core）返回空——不编。

    **`wake_at` 必须够新**：它是 epoch，Core 那边跨天不清（`wake_at` 回退到
    `last_wake_at`，而后者可以是很久以前那次醒）。不看新鲜度的话，她三天前醒的
    觉也能派生出「刚睡醒」——一句假话。窗口取 `WAKE_FRESH_SECONDS`。

    `asleep` 用**解析**而不是真值判断：Core 的布尔字段可能是字符串
    （配置面板/手改 state.json），而 `bool("false")` 是 True——那会把她
    正在睡当成醒着，反过来多出一条由头。词表与 `desire.truthy` 同一套
    （这里不 import desire：那边会 import 本模块，成环）。
    """
    wake = _wake_block_of(body)
    if not wake:
        return ""
    if _s(wake.get("asleep")).strip().lower() in _TRUTHY_WORDS:
        return ""
    wake_at = _finite(wake.get("wake_at"))
    if wake_at is None or wake_at <= 0:
        return ""
    if now is not None:
        # 拿不到 now 时不判新鲜度（调用方明确说「只问形状」），由 KIND_WAKE 的
        # 1 小时 TTL 兜着。
        age = float(now) - wake_at
        if age < -WAKE_CLOCK_SKEW_SECONDS or age > WAKE_FRESH_SECONDS:
            return ""
    hours = _finite(wake.get("last_sleep_hours"))
    # 睡够了才值得说「睡到自然醒」；没睡够那句是抱怨，归体感那条。
    if hours is not None and hours >= 7.0:
        return "刚睡醒，睡了挺久"
    # v2.2.7（issue #6）：旧写法 `int(hours)` 会把 0.1~0.9 小时截成 0，直接说出
    # 「刚醒，才睡0小时」——一个不存在的事实。改成按四舍五入取整后分档说话：
    # 不足半小时/一小时各自有说法，2 小时以上才报具体数字。
    if hours is not None and hours > 0:
        if hours < 0.5:
            return "刚醒，好像没睡多久"
        if hours < 1.5:
            return "刚醒，才睡了一个多小时"
        if hours < 2.0:
            return "刚醒，才睡了不到2小时"
        return f"刚醒，才睡{int(round(hours))}小时"
    return "刚醒"


def _body_cue(body: Dict[str, Any]) -> List[str]:
    """此刻的体感：饿 / 困 / 不舒服。跨阈值才给，最多两条。

    阈值取 Core 自己的量纲（0~100）：
    * hunger ≥ 70   —— Core 的 soma 里 70 以上才会驱动「去找吃的」；
    * sleep_pressure ≥ 75 —— 与 `CHANGE_TRIGGER_SLEEP_PRESSURE` 同档；
    * discomfort ≥ 60 —— 明显不适（Core 的不适项也在 60 以上才显著）。
    低于阈值的一律不提：拿「有点饿」当主动消息的开场，读起来像状态播报。
    """
    out: List[str] = []

    def offer(text: str) -> None:
        if text and text not in out:
            out.append(text)

    def val(key: str) -> Optional[float]:
        return _finite((body or {}).get(key))

    hunger = val("hunger")
    if hunger is not None and hunger >= 70.0:
        # v2.1.8（issue #4）：这批由头是「身体状态」的客观描述，但旧措辞把它写成了
        # 抱怨——「饿得有点受不了」「困得睁不开眼」「欠了一屁股觉」。这类句子会被
        # 原样带进提示词，再原样发出去，用户读到的是「她在跟我诉苦」，而这件事本来
        # 只是一句可以顺口带过的近况。改成语速平缓的说法，事实不变、情绪降下来。
        offer("有点饿了")
    pressure = val("sleep_pressure")
    if pressure is not None and pressure >= 75.0:
        offer("困意有些上来了")
    discomfort = val("discomfort")
    if discomfort is not None and discomfort >= 60.0:
        offer("身上有些乏")
    # 睡得太少也是一个具体的事实（Core 一直在算 sleep_debt / last_sleep_hours）
    debt = val("sleep_debt")
    if debt is not None and debt >= 6.0:
        offer("有点缺觉")
    return out[:2]


def _plan_cues(body: Dict[str, Any]) -> List[str]:
    """接下来要做的事：`day.next` 是列表（Core 给最多两条），原来只用第一条。

    **扫过的窗口比取回的多一倍**（`[:4]` 里挑 `[:2]`）：Core 的 `day_phrases`
    未来向只给 2 条，但它写进来的可能是「才醒」这类状态词、或「忙自己的事」
    这种空话——前两条全是废话时，不该就此没有待办可说。
    """
    day = (body or {}).get("day") if isinstance((body or {}).get("day"), dict) else {}
    nxt = day.get("next")
    if not isinstance(nxt, list):
        return []
    out: List[str] = []
    for item in nxt[:4]:
        text = _s(item).strip()
        if not text or "才醒" in text or is_vague_doing(text):
            continue
        out.append(_short(text, 12))
        if len(out) >= 2:
            break
    return out


# feelings 里**不能**当由头的那类：它们跟「正在做什么」说的是同一件事，
# 再由一次就是「正在在厨房煮饭」这种重复；以及 Core 的措辞里那些
# 不带信息的语气（「还行」「就那样」）。
_FEELING_SKIP = ("手上正在做", "今天到这会", "等下", "接下来", "待会")


def _feeling_cues(body: Dict[str, Any]) -> List[str]:
    """Core 自己挑出来的「她这会儿心里最响的几句话」里，能当由头的那几句。

    契约的 `feelings` 是 `[str]`（`link.build_contract` 按显著度排序取前三条）。
    形状有三种（见 `_is_idle` 的说明），这里都认。

    **只取与 doing/done/next 不重复的**：那三处已经各有一条由头了，
    再从 feelings 拿一句「手上正在做X」是同一件事说两遍。
    """
    feelings = (body or {}).get("feelings")
    raw: List[str] = []
    if isinstance(feelings, list):
        for item in feelings:
            if isinstance(item, str):
                raw.append(item)
            elif isinstance(item, dict):
                raw.append(str(item.get("text", "") or ""))
    out: List[str] = []
    for text in raw:
        t = _s(text).strip()
        if not t or len(t) > 16:
            continue
        if any(s in t for s in _FEELING_SKIP):
            continue
        # feelings 是**体感/念头**，不是要做的事：「想去书店」那类归 wants，
        # 别在这儿再说一遍。
        if t.startswith(("想去", "要去", "打算去")):
            continue
        out.append(t)
        if len(out) >= 2:
            break
    return out


# 「她做过的事」当由头的那条派生**已删除**（v1.27.39）：Core 的账本没有 `kind`
# 字段、`core_bridge` 也不映射 `life_log`，那条路永远不产出。原因写在 `_derive_from_state`
# 的 ①-bis 注释里。恢复它需要先让 Core 写 `kind`，再在 bridge 里映射。


def _said_recent(u: Dict[str, Any], now: float) -> List[str]:
    """TA 说过、而且还没有下文的那些话（够新，说出来才像刚想起）。"""
    window = 14 * 86400.0
    out: List[str] = []
    for item in u.get("said") or []:
        if not isinstance(item, dict):
            continue
        text = _s(item.get("said", "")).strip()
        if not text or len(text) > 24:
            continue
        seen = _f(item.get("ts", 0.0))
        if seen and (now - seen) <= window:
            out.append(text)
    return out[:2]


def prepare_round_anchors(
    u: Dict[str, Any],
    body: Dict[str, Any],
    now: float,
    *,
    limit: int = 3,
    affection: Optional[float] = None,
    relational: bool = False,
    tier: str = "",
    warmth: Optional[float] = None,
    last_talk: Optional[float] = None,
    missing_floor: float = 60.0,
) -> List[Dict[str, Any]]:
    """Return live anchors and facts derived from recent, concrete context.

    `relational=True` limits new candidates to peer-context facts. Elapsed silence and
    affection never create a candidate; the legacy arguments remain for call compatibility.
    """
    prune_anchors(u, now)
    if tier:
        try:
            limit = max(1, int(TIER_POOL_MAX.get(tier, ANCHOR_MAX)))
        except (TypeError, ValueError):
            pass
    # `limit` 是「要几条」的愿望，池子只装得下 ANCHOR_MAX 条——再往上要就只能靠
    # 把池子里已有的挤出去来凑数，于是 (a) 返回的 `picked` 里混进**池子里已经
    # 没有的**悬空记录（`consume` / `mark_failed` 按文本找不到它），(b) 分档在上限
    # 这一维上纯属摆设。这里把上限收到池容量，三档才真的有区别：
    #   high 5 / mid 4 / low 3（变更前 12 / 8 / 4，而实际永远 ≤ 5）。
    limit = min(int(limit), ANCHOR_MAX)
    RELATIONAL_KINDS = (KIND_CUE,)
    available = live_anchors(
        u, now, limit=ANCHOR_MAX,
        kinds=RELATIONAL_KINDS if relational else None,
    )
    picked: List[Dict[str, Any]] = [
        item for item in available
        if _s(item.get("kind")) not in (KIND_GREET, KIND_MISS)
    ][:limit]

    used = _remembered(u, now)
    for a in picked:
        used.add(_s(a.get("about")))

    # `kinds` 回填：梦这条要挂成 `KIND_DREAM`（它有自己的档位与理由句），其余派生
    # 仍记 `KIND_DERIVED`。派生函数只返回文本，kind 由这一层决定。
    candidate_kinds: Dict[str, str] = {}
    if relational:
        candidates = derive_relations(
            u, affection, now, used, last_talk=last_talk, missing_floor=missing_floor
        )
        kind = KIND_CUE
        # Add a concrete remembered topic only when it came from the peer context.
        #
        # A concrete remembered topic has its own quota; keep it after recent peer-context cues.
        # Fill only while the pool has room, and never synthesize a topic from elapsed silence.
        if len(candidates) < limit:
            for line in derive_topic_relations(
                u, now, used, limit=TOPIC_QUOTA, last_talk=last_talk
            ):
                if len(candidates) >= limit:
                    break
                candidates.append(line)
    else:
        candidates = _derive_from_state(
            body, u, now, used, last_talk=last_talk, kinds=candidate_kinds,
            tier=tier,
        )
        kind = KIND_DERIVED

    for text in candidates:
        text_kind = kind if relational else candidate_kinds.get(text, kind)
        item = add_anchor(u, text_kind, text, now=now)
        if item is not None:
            # ⚠️ 这里**不**立刻标 used_at。真正消费发生在消息发出去的那一刻
            # （engine._speak 调 anchors.consume）。一上来就消费的话，模型这次写砸了
            # （被验收层拦下）这个话题就白派生一次、再等 7 天——一次抽风毁掉一个由头。
            item.setdefault("tries", 0)
            picked.append(item)
        if len(picked) >= limit:
            break
    # A1/L2：再补节日/天气两类由头。只在正常主动那条路给——「念想」通道说的必须是
    # 关于 TA 的，插一句「今天是中秋」就跑题了。
    if not relational:
        # Weather is eligible only when recent inbound text opened the topic; then keep it last.
        has_weather_context = has_recent_weather_mention(
            u.get("conversation") or [], now
        )
        if not has_weather_context:
            picked = [a for a in picked if _s(a.get("kind")) != KIND_WEATHER]
        extras = list(derive_extras(u, body, now, used))
        weather_extras = [
            e for e in extras
            if e[0] == KIND_WEATHER and has_weather_context
        ]
        other_extras = [e for e in extras if e[0] != KIND_WEATHER]
        has_concrete = any(
            _s(a.get("kind")) not in (KIND_WEATHER, KIND_HOLIDAY) for a in picked
        )
        for extra_kind, text in other_extras + (weather_extras if not has_concrete else []):
            if len(picked) >= limit:
                # 到量就停：再 `add_anchor` 会把池子里最不急的一条挤出去，
                # 而那条可能正好在 `picked` 里——留下一条池中已无的悬空记录。
                break
            item = add_anchor(u, extra_kind, text, now=now)
            if item is not None:
                item.setdefault("tries", 0)
                picked.append(item)
        # 有具体由头时，具备近期对方天气语境的天气素材只排在最后。
        if has_concrete:
            for extra_kind, text in weather_extras:
                # 已有具体由头时，天气只在不突破池上限时才追加到末尾；
                # 名额已被具体由头占满（如 high 档 8 条）就不再加。
                if len(picked) >= limit:
                    break
                item = add_anchor(u, extra_kind, text, now=now)
                if item is not None:
                    item.setdefault("tries", 0)
                    picked.append(item)
    return picked


def mark_failed(u: Dict[str, Any], about: str, now: float) -> None:
    """这条由头这轮没写成。记一次失败；到上限就作废，别让它一直占着候选。"""
    for a in load_anchors(u):
        if _s(a.get("about")) != _s(about):
            continue
        tries = int(_f(a.get("tries"))) + 1
        a["tries"] = tries
        if tries >= ANCHOR_MAX_TRIES:
            a["used_at"] = now
            # 与 `consume` 同一口径：一旦作废，这条记录只剩「避重依据」这一个身份，
            # 寿命就该跟着 7 天冷却走。只写 `used_at` 的话，它会被当初那条短 TTL
            # （派生类 2h / 时段类 3h / 对方类 24h）删掉——7 天冷却与 `_remembered`
            # 避重同时失效，同一句话两小时后就能重新派生、再发给同一个人。
            a["expire_at"] = now + ANCHOR_COOLDOWN
            # 「试满作废」与「真发出去了」必须分得开：排障时要能一眼看出这条是
            # 模型三次都没写成、而不是发出去过了。
            a["retired"] = RETIRED_FAILED
            _note_used(u, about, now, why=RETIRED_FAILED)
        return


def drop_anchor(u: Dict[str, Any], about: str, now: float) -> None:
    """把这条由头立刻作废，让开位置。

    给「同一件事刚发给过别人」用：那种情况不是「这次没写成」，是**这件事本身**
    该换一件，所以不等 `ANCHOR_MAX_TRIES` 试满，当场让位。
    """
    kept = []
    for a in load_anchors(u):
        if _s(a.get("about")) == _s(about) and not _f(a.get("used_at")):
            a["used_at"] = now
            a["reason"] = "跨用户撞车，换一件事"
            a["retired"] = RETIRED_CROSS
            # 同上：作废记录活到冷却末，而不是被自己的短有效期提前抹掉。
            a["expire_at"] = now + ANCHOR_COOLDOWN
            _note_used(u, about, now, why=RETIRED_CROSS)
        kept.append(a)
    u["anchors"] = kept


# ── 关系向的由头 ────────────────────────────────────────────────
#
# 真实 197 条记录里最扎手的一条：**没有一条是关于「你」或「你们」的**。
# 全是「我今天饿了」「我刚忙完方案」「我困了」——她自己的日记。
# 而一个人主动找另一个人聊，动因绝大多数是**对方的**，不是自己的：
# 想你、惦记你说过的那件事、想接着聊。
#
# 三种关系向由头，全部有据可依，不让模型现编：
#   想念  —— 好感够 + 想了一阵子（这是真实的心理状态，不需要外部证据）
#   牵挂  —— 对方最近说过自己累/忙/难受（从账本里找）
#   续聊  —— 对方说过的具体事还没结果（cue/loop 已经覆盖一部分，这里补"上次那个"）

# 对方说过自己状态不好的词。用来派「牵挂」，不是用来评判对方。
_CARE_WORDS = (
    "累", "好累", "疲惫", "困", "睡不着", "失眠", "加班", "通宵", "熬夜",
    "忙", "好忙", "赶", "deadline", "压力", "烦", "难受", "不开心",
    "emo", "崩溃", "撑不住", "头疼", "生病", "感冒", "发烧", "胃疼",
    "焦虑", "紧张", "难过", "委屈", "孤独", "一个人",
)

# 单字状态词的「假朋友」：它们跟别的字组成完全无关的常用词，子串匹配会把
# 「帮忙 / 积累 / 困难 / 赶紧 / 麻烦」通通读成「对方状态不好」，于是派出一句
# 「你上次说忙，后来好点没」——而对方从没说过自己忙。双字以上（好累、加班、
# 撑不住…）没有这个问题，照旧子串匹配。
_CARE_FALSE_FRIENDS = (
    "帮忙", "急忙", "连忙", "赶忙",
    "积累", "累计",
    "困难", "困住", "围困",
    "赶紧", "赶路", "追赶", "赶车", "赶集",
    "麻烦", "烦琐", "繁琐",
)


def _care_hit(text: str) -> str:
    """在 text 里找第一个「对方说自己状态不好」的词；找不到返回空串。

    单字词命中后要再看一眼上下文：只要它和相邻那个字凑成 `_CARE_FALSE_FRIENDS`
    里的词，就跳过这一处、接着往后找（同一句里可能还有真的）。
    """
    for w in _CARE_WORDS:
        if len(w) > 1:
            if w in text:
                return w
            continue
        for m in re.finditer(re.escape(w), text):
            i = m.start()
            if text[i:i + 2] in _CARE_FALSE_FRIENDS:
                continue
            if text[max(0, i - 1):i + 1] in _CARE_FALSE_FRIENDS:
                continue
            return w
    return ""


def _conversation(u: Dict[str, Any]) -> List[Dict[str, Any]]:
    conv = u.get("conversation")
    out: List[Dict[str, Any]] = []
    if isinstance(conv, list):
        for item in conv:
            if isinstance(item, dict) and str(item.get("text", "") or "").strip():
                out.append(item)
    return out


def _quotable(seg: str) -> bool:
    """这个片段能不能被当成「TA 上次说的那件事」引回去。

    判据在 `textutil.is_quotable`：占位符 / 纯应答词 / 汉字不足两个都不行。
    线上真实产出是「yep」「怎么」「不是」「打你」「[图片][Image」——见那里的注释。
    """
    return is_quotable(seg)


# 话题由头（v1.28.7）：TA 聊过的、还值得回头问一句的具体事。
#
# ## 为什么是 `u["topics"]` 而不是接着挖 `conversation`
#
# `derive_relations` 的「续聊」只扫 `conversation[-8:]`——最近八条。八条以前聊过的
# 事（养了三个月的花、在追的那部剧、报了名的考试）就再也够不着了。而 `topics`
# 是**每条消息都在攒**的关键词表（每人 8 个，见 `state._extract_topics`），
# 且它**每人一套**——Core 的日程是角色级的，同一句「刚忙完个案笔记」发给 12 个人
# 要靠跨用户护栏去拦；「你上次说的那个塞尔达」对每个人都是独一份，天然不撞车。
#
# 这是由头里唯一一个「加法」来源：别的都在做减法（太像就不发），它在做加法。
#
# ## 三道闸，缺一不可
#
# 1. **`is_quotable`**：`topics` 里混过「好的」「哈哈」和框架注入块
#    （`〔她的身体与生活 v10〕`，见 `state._sanitize_once`）。捧一句
#    「你上次说的「好的」后来呢」回去，是整条消息里最假的地方。
# 2. **够新**：`topics` 本身不带时间戳（它是关键词表，不是事件流），所以拿
#    **这条话题最后一次出现的时间**当新旧的代理——由 `_TOPIC_FRESH_SECONDS`
#    （21 天）卡。**没有时间戳的旧状态一律当过期**：升级后头几天话题由头会少
#    一些，下一条消息带过时间戳就有了。宁可少几天，不要把陈年话题当新事问。
# 3. **不与已问过的重复**：`used`（`_remembered` + 本轮 picked）已经挡掉大多数，
#    这里再按「最后一次出现」排一次序，让最新的先说。
_TOPIC_FRESH_SECONDS = 21 * 86400.0
# Limit concrete topic anchors so they cannot crowd out recent care cues.
TOPIC_QUOTA = 2


def _topic_candidates(u: Dict[str, Any], now: float) -> List[str]:
    """TA 聊过的具体话题，按「最后一次出现」从新到旧。

    **超过 `_TOPIC_FRESH_SECONDS` 没再提起的话题直接丢掉**：那是旧账，
    拿它问「后来呢」像在翻三个月的聊天记录。没有时间戳的（旧状态）当 0，
    于是也被这道闸挡掉——宁可少一条，不要把陈年话题当新事问。
    """
    topics = u.get("topics") if isinstance(u, dict) else None
    if not isinstance(topics, list):
        return []
    seen = u.get("topic_seen_at") if isinstance(u.get("topic_seen_at"), dict) else {}
    out: List[Tuple[float, str]] = []
    for raw in topics:
        text = _s(raw).strip()
        if not text or not is_quotable(text):
            continue
        try:
            at = _finite(seen.get(text)) or 0.0
        except (TypeError, ValueError, AttributeError):
            at = 0.0
        if at <= 0 or now - at > _TOPIC_FRESH_SECONDS:
            continue
        out.append((at, text))
    out.sort(key=lambda item: -item[0])
    return [text for _at, text in out]


def derive_topic_relations(
    u: Dict[str, Any],
    now: float,
    taken: set,
    *,
    limit: int = 2,
    last_talk: Optional[float] = None,
) -> List[str]:
    """派「TA 上次说的那个X」——素材是 `u["topics"]`（v1.28.7）。"""
    out: List[str] = []
    seen = _talk_ts(u, last_talk)
    # **没有来往记录就不派**：`_talk_ts` 读不到时返回 0，而 `now - 0` 是个巨大的
    # 正数——看着像「好久没理你了」，其实是「这个人压根没聊过」。拿它当由头
    # 等于对一个从没说过话的人翻旧账。播种名单上那些人正是这个形状。
    if seen <= 0:
        return []
    since = now - seen
    # 刚聊过不提：上一句还在说这件事，立刻回头问「后来呢」是打断不是惦记。
    if since < 2 * 3600.0:
        return []
    # `limit <= 0` 表示调用方这次一条都不要（例如关系向已经占满整个池子）。
    # 这里必须先判再取：原来写在 append 之后的 break 会先塞一条再停，
    # 于是 limit=0 也返回一条。
    want = int(limit)
    if want <= 0:
        return []
    for text in _topic_candidates(u, now)[:4]:
        # 片段先截断、再把单边括号删掉——截断本身就会把一个成对括号切成一半
        # （线上 `你上次说的「(慢慢躺在你的身边抱着你」后来呢` 就是这么来的：
        # 原文 `(慢慢躺在你的身边抱着你)` 被切到 12 字，右半边没了）。
        frag = balance_brackets(_short(text, 12))
        if not frag:
            continue
        line = f"你上次说的「{frag}」后来呢"
        if line in taken:
            continue
        taken.add(line)
        out.append(line)
        if len(out) >= want:
            break
    return out


def derive_relations(
    u: Dict[str, Any],
    affection: Optional[float],
    now: float,
    taken: set,
    *,
    care_hours: float = 24.0,
    last_talk: Optional[float] = None,
    missing_floor: float = 60.0,
) -> List[str]:
    """派生出「关于 TA / 关于你们」的由头。"""
    out: List[str] = []
    turn_texts = [
        (str(m.get("text", "") or ""), str(m.get("dir", "") or "")) for m in _conversation(u)
    ]
    theirs = [t for t, d in turn_texts if d != "out"]

    def offer(text: str) -> None:
        # 与 `_derive_from_state.offer` 同理：模板先按 ANCHOR_TEXT_MAX 兜底，
        # 片段的尺寸由各自的构造点负责（见下面「你上次说的…」那句）。
        text = _short(text, ANCHOR_TEXT_MAX)
        if not text or text in taken:
            return
        taken.add(text)
        out.append(text)

    # 牵挂：对方最近说过自己不好
    try:
        since = now - _talk_ts(u, last_talk)
    except (TypeError, ValueError):
        since = 0.0
    if theirs and 0 < since <= care_hours * 3600.0:
        # 带**对方原句片段**，不是光一个状态词：原来输出的是裸词「你上次说忙，后来
        # 好点没」——对方到底说了什么，读这句话的模型根本不知道，只能顺着那个字编。
        # 从最近一条往上找第一条真的说了状态不好的消息。
        for text in reversed(theirs[-6:]):
            if not _care_hit(text):
                continue
            clause = _clause(text, 12)
            if clause:
                offer(f"你上次说{clause}，后来好点没")
            break

    # 续聊：对方说过的、还没结果的具体事（排除已经问过的那件）
    for text in reversed(theirs[-8:]):
        for seg in re.split(r"[，。！？；、,.!?;\s]+", text):
            seg = seg.strip()
            if not seg or len(seg) < 2:
                continue
            # 先量好再拼：模板「你上次说的「…」后来呢」一共 6+len(seg)+4 个字，
            # seg 截到 12 之后整句最长 22 字，ANCHOR_TEXT_MAX=40 装得下。
            # 原来这里 seg 放到 14、拼接完再统一 `_short(text, 14)`：整句被从
            # 第 14 个字剁掉，右引号和「后来呢」全没了，产出的是「你上次说的「明天面试」
            # 这种**未闭合的引号**——不是在说事，是在掉字。截断必须发生在片段上，
            # 不能发生在模板上（#4 与 #5 是同一个根因）。
            seg = _short(seg, 12)
            # 同上：截断之后必须再配一次对。成对的语C 动作（`(揉眼)`）原样保留，
            # 只删被截断切出来的单边——目标句里那个「」由模板自己成对。
            seg = balance_brackets(seg)
            if len(seg) < 2 or seg in taken:
                continue
            # 「后来呢」引的必须是一件真的事：`yep`/`怎么`/`[图片][Image`/`打你`
            # 这类碎片被捧回去，是整条消息里最假的地方（逐条见 `_quotable` 上面）。
            if not _quotable(seg):
                continue
            offer(f"你上次说的「{seg}」后来呢")
            break
        if out and out[-1].startswith("你上次说的"):
            break

    return out





def derive_nag(u: Dict[str, Any], now: float, taken: set, *, tier: str = "",
               last_talk: Optional[float] = None) -> List[str]:
    """Compatibility stub; elapsed silence alone does not create an anchor."""
    return []


# ── 转成给模型看的一句「为什么现在说这个」 ───────────────────────

_REASON_BY_KIND = {
    KIND_CUE: "TA近期对话中的线索",
    KIND_MISS: "已记录上下文中的线索",
    KIND_GREET: "已记录的背景线索",
    KIND_DERIVED: "你自己这边刚发生的事",
    KIND_DREAM: "她昨晚做了个梦",
    KIND_HOLIDAY: "今天是个节日",
    KIND_WEATHER: "外头的天气变了样",
    KIND_RECENT: "你刚刚经历了这件事",
    KIND_WAKE: "你刚醒过来",
    KIND_BODY: "你此刻的身体感觉",
    KIND_PLAN: "你接下来要做的事",
}

# 「这条由头是怎么结束的」给人看的话。原来是三种去向三种记法（`used_at`、
# `tries`、`reason` 各写各的），运行指标与面板都分不出「真发出去过」与
# 「试满作废」；现在一律看 `retired` 这一个字段。
_RETIRED_NOTE = {
    RETIRED_SENT: "已发出",
    RETIRED_FAILED: "试满作废",
    RETIRED_CROSS: "跨用户撞车，换一件事",
}


# `about` 是对方原话，而 `anchor_sentence` 把它拼进「开口原因：{lead}\n{material}」——
# 一句给定事实。单个换行就够让后半句从第 0 列开始，和插件自己写的指令行长得
# 一模一样，模型分不出哪句该照做（审核 P1-06 ③）。提示词侧 `_quote_text` 还有
# 一道兜底，但源头就不该把换行递过去：面板、日志、别的调用方同样读 `about`。
# 这里只压平不截断——长度归提示词侧的上限管，在这儿截会把「要说哪件事」吃掉。
_SENTENCE_BREAK = re.compile(r"[\r\n\u2028\u2029\u202a-\u202e\u200b-\u200f\ufeff]+")
_FLAT_SPACES = re.compile(r"[ \t\u3000]{2,}")


def _flat(text: Any) -> str:
    """把一段外部文本压成单行（只压平空白与行分隔符，不截断）。"""
    return _FLAT_SPACES.sub(" ", _SENTENCE_BREAK.sub(" ", _s(text))).strip()


def anchor_sentence(a: Dict[str, Any]) -> str:
    """Render a flattened anchor for legacy callers; prompt callers may omit it.

    Peer-provided wording remains factual context, not an inferred feeling or a required topic.
    """
    about = _flat(a.get("about")) or "一件事"
    kind = _s(a.get("kind")) or KIND_DERIVED
    lead = _REASON_BY_KIND.get(kind, _REASON_BY_KIND[KIND_DERIVED])
    if kind == KIND_CUE:
        material = f"TA之前的原话（保留TA的说话人视角）：{about}"
    else:
        material = (
            "由头素材（按你对TA说话的口吻记述，其中“我”指你自己、“你”指TA；"
            "转述TA原话的部分仍按TA视角理解，生成时转换人称，不要照抄）：\n"
            f"{about}"
        )
    return f"开口原因：{lead}\n{material}"


def anchor_meta(a: Dict[str, Any]) -> Dict[str, Any]:
    """Build prompt metadata without turning an anchor into a required topic."""
    about = _flat(a.get("about")) or "这件事"
    kind = _s(a.get("kind")) or KIND_DERIVED
    retired = _s(a.get("retired"))
    mode = {
        KIND_CUE: "loop",

        KIND_HOLIDAY: "holiday",
    }.get(kind, "share")
    reason_code = {
        KIND_CUE: "peer_context",
        KIND_MISS: "legacy_miss",
        KIND_GREET: "legacy_greet",
        KIND_HOLIDAY: "calendar_context",
    }.get(kind, "personal_context")
    fact_source = "TA近期对话中的线索" if kind == KIND_CUE else "已记录上下文"
    return {
        "category": "anchor",
        "intent": "anchor",
        "mode": mode,
        "kind": kind,
        "reason_code": reason_code,
        "msg_type": "share_thought",
        "msg_type_desc": "一条自然的主动消息",
        "style_hint": "这条事实是可选背景；只在自然相关时参考，也可以不提。",
        "about": about,
        "anchor": dict(a),
        # Preserve these fields for existing UI and retirement consumers.
        "retired": retired,
        "retired_note": _RETIRED_NOTE.get(retired, ""),
        "reason": _s(a.get("reason")) or _RETIRED_NOTE.get(retired, ""),
        "anchor_fact": (
            f"来源：{fact_source}；按你对TA说话的口吻记述，其中“我”指你自己、“你”指TA；"
            f"转述TA原话的部分仍按TA视角理解，生成时转换人称，不要照抄：\n{about}"
        ),
    }
