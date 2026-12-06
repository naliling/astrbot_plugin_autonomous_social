"""意图层：她此刻想说的话，拆成 16 种具体意图。

v4.3.3（M1）：在这之前，「主动消息说什么类型」只有 9 个 `MESSAGE_TYPES`（见
`social/reasoning.py` 的 `select_message_type`），而且那 9 个类型是**按权重随机抽**出来
的：权重只受好感、身体、多久没聊影响，抽到什么算什么。于是线上出现三类明明互相矛盾
却同时存在的话：

* 对方刚说过「要睡了」，这一轮还能抽到 `check_in` 去关心；
* 手里没有任何可核实的来话，也能抽到 `continue_topic` 去"接着刚才的话题"；
* 凌晨三点抽到 `share_daily`，像有人半夜突然给你直播日常。

根因不是权重调得不好，而是**"想说什么"这件事从来没有被显式表达过**：9 个类型里既有
"由头到了去问一句"（有客观触发条件）、又有"随口想到一件事"（没有任何条件），它们
被塞进同一个加权轮盘，条件类被条件不成立的候选稀释，没条件的类型反而在什么都缺的
时候照样能中。

这一层把意图显式列出来：每一种都写清「需要什么信号才成立」（`needs`）、「属于哪一类
由头」（`category`，沿用引擎既有词汇，闸门照着它判）、以及「这条该怎么写」
（`style_hint`，只约束分寸，**不含任何例句**——例句会被模型直接复用，最后每轮都在
那几十句里轮着挑，看着像人，其实在背稿子）。

字段 `channel` 非空的意图不参与"另起话题"通道的打分：那种事有专门通道负责触发
（问候有时间窗、报备看日程切换、回访看到期时间），在"另起话题"里再提一遍就会一天
发两条同样的东西。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# 信号名与「谁能提供它」的对应关系（`needs` 用的就是这些键）：
#
#   cue          有已经到点、没过期、没用过的由头（reasoning.live_cue）
#   continuity   有一段还热着的对话可以往下接（reasoning._detect_continuity）
#   absence      距上次说话超过一天（reasoning.LONG_ABSENCE_THRESHOLD 以下的那档）
#   long_absence 距上次说话超过两天
#   schedule     Core 的日程里有「正在做 / 刚做过 / 接下来要做」的事
#   body         Core 的身体状态里有可说的感觉（累、饿、不舒服）
#   unanswered   上一条主动消息对方没接，且已经过了回复窗口
#   history      会话历史里翻得出以前的具体事
#   discovery    手里有一件刚看到/刚听到的外部素材（Core 的日程事件或节日天气）
#   affinity     关系够近（好感 ≥ MISS_YOU_MIN_AFFECTION）
SIGNAL_NAMES: Tuple[str, ...] = (
    "cue",
    "continuity",
    "absence",
    "long_absence",
    "schedule",
    "body",
    "unanswered",
    "history",
    "discovery",
    "affinity",
)


@dataclass(frozen=True)
class Intent:
    """一种「她想说什么」。

    `weight` 是这一类的底分，裁决层再按好感/缺席时长/身体状态乘系数；它表达的是
    「同一时刻几种意图都成立时，她更可能挑哪一种」，不是出现频率。
    """

    key: str
    label: str
    weight: float
    category: str
    desc: str
    style_hint: str
    needs: Tuple[str, ...] = ()
    # 非空表示这件事由专门通道触发（问候/报备/回访/兑现/收场/想要了），
    # "另起话题"通道不再参与打分，避免同一天说两遍。
    channel: str = ""

    def as_meta(self) -> Dict[str, object]:
        """转成引擎既有的 reason_meta 形状。

        键名必须与老路径（`select_message_type` 产出的 meta）一致：
        `category` 给闸门判（THREADS / THIN_EXEMPT / 否决覆写），`msg_type` 与
        `style_hint` 进 prompt。多出来的 `intent` 只用于记录与 /asc 为什么。
        """
        return {
            "category": self.category,
            "msg_type": self.key,
            "msg_type_desc": self.desc,
            "style_hint": self.style_hint,
            "intent": self.key,
        }


# ─── 16 种意图 ──────────────────────────────────────
#
# 写法要求的共同口径（每一条都不重复写）：
# * 不铺垫、不解释自己为什么想说；
# * 不编一件"刚发生的事"当由头——没有由头就说没有由头的话；
# * 不追问、不要问号连击、不把一句分享写成一段汇报。

INTENTS: Dict[str, Intent] = {
    "cue_followup": Intent(
        key="cue_followup",
        label="由头跟进",
        weight=26,
        category="cue",
        desc="想起对方提过的一件具体的事，到点了，去问一句",
        style_hint=(
            "就那件事本身问一句，别先复述对方当初怎么说的；"
            "别把它说成「我突然想起」，也别顺带追问别的事"
        ),
        needs=("cue",),
    ),
    "continue_topic": Intent(
        key="continue_topic",
        label="接着刚才的话说",
        weight=16,
        category="continuity",
        desc="接着刚才聊到的事往下说",
        style_hint=(
            "直接接上那件事，不要重新起个头；别先复述一遍之前说了什么，"
            "也别把话头交回去让对方回答"
        ),
        needs=("continuity",),
    ),
    "share_thought": Intent(
        key="share_thought",
        label="随口想到一件事",
        weight=22,
        category="time",
        desc="说一件脑子里刚冒出来的事",
        style_hint=(
            "像随手想到什么就说一句；别把它讲成一件大事，"
            "也别用「我突然想起」这种开场，一句就够"
        ),
    ),
    "express_feeling": Intent(
        key="express_feeling",
        label="说此刻的感受",
        weight=16,
        category="time",
        desc="自然地表达一点情绪或感受",
        style_hint=(
            "直接说感受本身，不铺垫，也不解释自己为什么会这样；"
            "别把感受说成结论（「今天挺好的」这种不算说了什么）"
        ),
    ),
    "share_daily": Intent(
        key="share_daily",
        label="分享一件日常",
        weight=15,
        category="time",
        desc="分享一件自己身边的小事",
        style_hint="像顺手拍给对方看一眼，有画面就行，不用交代来龙去脉",
    ),
    "complain": Intent(
        key="complain",
        label="吐槽一件小事",
        weight=8,
        category="time",
        desc="嘟囔一件让自己不太舒服的小事",
        style_hint="只说那一件具体的小事，别讲大道理、别抱怨人生、别上升到关系",
    ),
    "check_in": Intent(
        key="check_in",
        label="关心对方",
        weight=6,
        category="time",
        desc="顺口关心对方一句",
        style_hint=(
            "关心要落在具体的事上（对方最近提过的、正在做的），"
            "别只是「你还好吗」这种空的问候，也别连着问第二个问题"
        ),
    ),
    "ask_advice": Intent(
        key="ask_advice",
        label="问一个小意见",
        weight=4,
        category="time",
        desc="拿一件小事问问对方的看法",
        style_hint="像是真想听听 ta 的想法，问完别自己接着答，也别一次问两件事",
    ),
    "react_time": Intent(
        key="react_time",
        label="对时间的一句反应",
        weight=3,
        category="time",
        desc="对此刻的时间或天气的一句反应",
        style_hint="就这一下，别顺势展开成聊天，也别评价对方这个点还没睡",
    ),
    "miss_you": Intent(
        key="miss_you",
        label="说想她了",
        weight=7,
        category="absence",
        desc="隔了一阵没说话，说一句想对方了",
        style_hint=(
            "照实说想，一句就够；别追问、别撒娇要回应、"
            "也别解释自己为什么这时候才说"
        ),
        needs=("affinity",),
    ),
    "share_plan": Intent(
        key="share_plan",
        label="说自己接下来要做什么",
        weight=9,
        category="time",
        desc="说一句自己手上正在做或接下来要做的事",
        style_hint=(
            "说清是什么事、大概占多久；不用道歉，"
            "也别顺口问对方在干嘛"
        ),
        needs=("schedule",),
    ),
    "report_body": Intent(
        key="report_body",
        label="说自己身体的感觉",
        weight=6,
        category="time",
        desc="说一句自己身上此刻的感觉（累、饿、不舒服）",
        style_hint=(
            "只说自己的身体：哪里、什么感觉；"
            "不要写动作、不要写对方在做什么、不要问要不要"
        ),
        needs=("body",),
    ),
    "probe_silence": Intent(
        key="probe_silence",
        label="试探那句没回的话",
        weight=4,
        category="absence",
        desc="上一条过去很久没被接住，轻轻试探一下对方还在不在",
        style_hint=(
            "只说一句轻轻的、不要求回答的话；"
            "绝对不要提「你怎么不回我」，也别把上一条重新问一遍"
        ),
        needs=("unanswered",),
    ),
    "share_memory": Intent(
        key="share_memory",
        label="翻出以前的一件小事",
        weight=5,
        category="time",
        desc="想起以前和对方聊过或一起经历过的一件具体的事",
        style_hint=(
            "把当时那件具体的事说出来，别用「还记得吗」当开场；"
            "别把它说成纪念日或总结"
        ),
        needs=("history",),
    ),
    "share_discovery": Intent(
        key="share_discovery",
        label="分享刚看到的东西",
        weight=8,
        category="time",
        desc="说一件自己刚看到、刚听到的外部见闻",
        style_hint=(
            "就说看到的那件事，一句话；别加上评论和结论，"
            "也别借它转到对方身上"
        ),
        needs=("discovery",),
    ),
    "warm_small": Intent(
        key="warm_small",
        label="没事找话说一句",
        weight=5,
        category="time",
        desc="没什么事，就是随口说一句",
        style_hint=(
            "既然真的没什么事，就别硬编一件事出来；"
            "一句就够，不要发问号，也不要「在吗」"
        ),
    ),
}


# ─── 由专门通道负责的意图（不进"另起话题"打分）───────────
#
# 这些是**已知会被别的通道触发**的事，登记在这里是为了让"她今天说过什么"这件事有
# 一个完整的词表（/asc 为什么、闸门记录、后续统计都按同一套 key 认），而不是让它们
# 在意图层里再被选一次。
CHANNEL_INTENTS: Dict[str, str] = {
    "greet": "问候（早/午/晚，有时间窗，错过就没了）",
    "report": "日程报备（她刚要换到下一件事）",
    "loop": "回访（挂着的事到期了）",
    "promise": "兑现承诺（她自己答应过的事）",
    "closer": "收场（那句话一直悬着没人接）",
    "intimacy": "想要了（只对真的做过的人）",
}


# ─── 供打分用的元信息 ────────────────────────────────

# 这些意图是"要对方回应"的：对方要睡了、正在忙、或者上一条根本没人接的时候，
# 再抛这种话就是在催人。裁决层用这个集合实现「睡意 / 忙 / 未回」三条硬约束。
NEEDS_REPLY = frozenset({
    "check_in", "ask_advice", "probe_silence", "continue_topic", "miss_you",
})

# 深夜（安静时段）不该出现的意图：问候性的关心、要对方做决定的、需要对方在场的。
DEEP_NIGHT_BANNED = frozenset({"ask_advice", "check_in", "share_plan", "probe_silence"})

# 说想对方的最低好感：关系没到这一步就说想，听起来像催。
MISS_YOU_MIN_AFFECTION = 55.0

FALLBACK_INTENT = "warm_small"

# "另起话题"通道能选的意图（channel 为空的那些），顺序固定，便于测试与复现。
SELF_INTENTS: Tuple[str, ...] = tuple(
    key for key, it in INTENTS.items() if not it.channel
)


def get(key: str) -> Optional[Intent]:
    """按 key 取意图定义；认不出返回 None（脏数据不该让整条链路炸）。"""
    return INTENTS.get(str(key or ""))


def label_of(key: str) -> str:
    it = get(key)
    return it.label if it else str(key or "")


def needs_of(key: str) -> Tuple[str, ...]:
    it = get(key)
    return it.needs if it else ()


def all_keys() -> Tuple[str, ...]:
    return tuple(INTENTS.keys())


def describe(key: str) -> str:
    """一行中文说明，给记录和 /asc 为什么 用。"""
    it = get(key)
    if not it:
        return str(key or "")
    return f"{it.label}：{it.desc}"
