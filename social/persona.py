"""读取 AstrBot 内置人格设定（人设 / Persona）。

主动消息应该由 bot 在该会话里真正在用的那个人格来说。多角色场景下不能在插件里
配一个全局人格：AstrBot 的 unified_msg_origin 格式是
``platform_id:message_type:session_id``（message_session.py），第一段就是平台适
配器实例，而配置画像（含 persona_id）按 ``platform_id::`` 路由到具体角色
（umop_config_router.py）。所以按目标会话的 umo 解析，天然就是按角色隔离的，
一个机器人接多个人设、多个角色各用人设都自动正确。

解析链（与 AstrBot 正常聊天完全一致，对照 persona_mgr.resolve_selected_persona）：
会话级强制指定 → 对话上设定的人格 → 该会话配置画像的默认人格 → 全局默认人格

只使用 Context 上公开的 persona_manager / conversation_manager 属性。
"""

from __future__ import annotations

import inspect
from typing import Any, Optional, Tuple

from astrbot.api import logger

# 人设原文注入上限：人设可能写得很长，主动消息只需要它的语气与身份，
# 全文塞进去会淹没「发一句很短的话」这个任务本身。
PERSONA_PROMPT_MAX = 800

# AstrBot 里表示「这个会话显式不使用任何人格」的哨兵值
NO_PERSONA_MARKER = "[%None]"


def _truncate(prompt: str) -> str:
    """按行边界截断人设，避免把一句话切成半截。"""
    if len(prompt) <= PERSONA_PROMPT_MAX:
        return prompt
    cut = prompt[:PERSONA_PROMPT_MAX]
    idx = cut.rfind("\n")
    if idx >= PERSONA_PROMPT_MAX // 2:
        cut = cut[:idx]
    return cut.rstrip() + "\n（以上是完整人设的开头部分，按这个感觉说话就行。）"


async def _conversation_persona_id(context: Any, umo: str) -> Optional[str]:
    """取该会话当前对话上设定的人格 id；取不到返回 None。"""
    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is None or not umo:
        return None
    try:
        cid = await conv_mgr.get_curr_conversation_id(umo)
        if not cid:
            return None
        conv = await conv_mgr.get_conversation(umo, cid)
        return getattr(conv, "persona_id", None) if conv else None
    except Exception as exc:
        logger.debug(f"[autonomous_social] 读取会话人格失败，改用默认人格: {exc}")
        return None


async def _call_persona_resolver(
    resolver: Any,
    *,
    umo: str,
    conversation_persona_id: Optional[str],
    platform_name: str,
    provider_settings: Any,
) -> Any:
    """按 AstrBot 实际版本的签名调用 resolve_selected_persona。

    AstrBot 4.30 起该方法收成 keyword-only 的 (umo, platform_name)：会话人格改由
    它自己从 conversation_manager 里读；4.30 之前则是 (umo, conversation_persona_id,
    platform_name, provider_settings) 四件套。老代码把四个 kwarg 全传过去，4.30 上
    会抛 TypeError 被外层 except 吞掉，于是会话级人格静默退回全局默认。这里按签名
    过滤参数，两代 AstrBot 走同一条调用点。
    """
    try:
        params = inspect.signature(resolver).parameters
    except (TypeError, ValueError):
        # 内建对象或装饰过的可调用对象拿不到签名：退回老的四参数形态。
        params = {}
    accepts_var_kw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    candidates = {
        "umo": umo,
        "conversation_persona_id": conversation_persona_id,
        "platform_name": platform_name,
        "provider_settings": provider_settings,
    }
    if accepts_var_kw or not params:
        kwargs = dict(candidates)
    else:
        kwargs = {k: v for k, v in candidates.items() if k in params}
    return await resolver(**kwargs)


async def _resolve_effective(persona_mgr: Any, context: Any, umo: str) -> Any:
    """解析该会话最终生效的人格对象。"""
    conv_persona_id = await _conversation_persona_id(context, umo)

    resolver = getattr(persona_mgr, "resolve_selected_persona", None)
    if resolver is not None:
        try:
            resolved = await _call_persona_resolver(
                resolver,
                umo=umo,
                conversation_persona_id=conv_persona_id,
                platform_name="",
                provider_settings=None,
            )
            # 旧版返回 (persona_id, persona, force_applied_id, use_webchat_default)；
            # 4.30 起是 (persona_id, persona, use_webchat_special_default) 三元组。
            # 两种形状都只用第 1、2 位，下面的判断对两者都成立。
            if isinstance(resolved, tuple) and len(resolved) >= 2:
                if resolved[0] == NO_PERSONA_MARKER:
                    return None
                if resolved[1]:
                    return resolved[1]
        except Exception as exc:
            logger.debug(f"[autonomous_social] 生效人格解析失败，改用默认人格: {exc}")

    default_getter = getattr(persona_mgr, "get_default_persona_v3", None)
    if default_getter is not None:
        try:
            return await default_getter(umo)
        except Exception as exc:
            logger.debug(f"[autonomous_social] 默认人格读取失败: {exc}")

    return getattr(persona_mgr, "selected_default_persona_v3", None)


def _persona_name(persona: Any) -> str:
    try:
        if isinstance(persona, dict):
            return str(persona.get("name") or "").strip()
        return str(getattr(persona, "name", "") or "").strip()
    except Exception:
        return ""


def _persona_prompt(persona: Any) -> str:
    try:
        prompt = persona.get("prompt") if isinstance(persona, dict) else getattr(persona, "prompt", "")
    except Exception:
        return ""
    return _truncate(str(prompt or "").strip())


async def resolve_persona(context: Any, umo: str, cfg: Any = None) -> Tuple[str, str]:
    """返回该会话当前生效人格的 (名字, 设定原文)；拿不到时为 ("", "")。

    名字只用于状态展示与日志，原文用于拼进 prompt。
    `cfg` 可选：只有 `persona_platform_fallback` 打开时才按平台名顶替人格。
    """
    persona_mgr = getattr(context, "persona_manager", None)
    if persona_mgr is None:
        # 这个 AstrBot 版本没有 persona_manager：主动消息会退回插件默认口吻，可能破坏角色风格。
        # 记一条方便真机定位“没读到人设”到底是哪一步断的。
        logger.info("[autonomous_social] context 上没有 persona_manager，主动消息取不到人设，退回默认口吻")
        return "", ""

    try:
        persona = await _resolve_effective(persona_mgr, context, umo)
    except Exception as exc:
        logger.warning(f"[autonomous_social] 读取 AstrBot 人格设定失败: {exc}")
        return "", ""

    if not persona:
        # 解析链走完什么都没拿到（会话未绑人格且无全局默认，或显式标了不用人格）：
        # 同样记一条，否则主人只看到“没取到人设”却不知道是没绑还是没配。
        logger.info(f"[autonomous_social] 会话 {umo} 没解析到生效人格（未绑人格/无默认/显式不用），主动消息退回默认口吻")
        return "", ""

    # 平台名兜底（v2.2.49 起默认关）：umo 前缀就是平台名（`露娜:GroupMessage:…`），
    # 而人格表里常常正好有同名人格。线上三个 bot 的会话人格**全都没绑**，于是全都
    # 回落到全局默认（娜莉灵）——阿莉娜和露娜的主动消息都在用娜莉灵的口吻，用户一眼就看出串台。
    #
    # 只在「解析出来的是全局默认、且前缀有同名人格」时替换：手工绑过的会话不受影响。
    # 但多个 bot 共用同一平台前缀时会把 A 的人格套到 B 身上，所以做成开关，默认不顶替。
    if bool(getattr(cfg, "persona_platform_fallback", False)):
        persona = await _prefer_platform_persona(persona_mgr, umo, persona)
    # 人设存在但没名字时给中性占位；NO_PERSONA_MARKER 的含义是「不用人格」，不能拿来当名字显示
    return _persona_name(persona) or "（未命名人设）", _persona_prompt(persona)

async def resolve_persona_id(context: Any, umo: str, cfg: Any = None) -> str:
    """Return the explicitly selected state-sharing identity, not a default voice.

    AstrBot reports a forced persona in slot 3 and an explicit conversation
    persona in the conversation itself. A valid default can generate the voice
    without making unrelated accounts share state. Keep cfg in the signature
    for existing callers; platform voice fallback is not an identity binding.
    """
    conversation_id = str(await _conversation_persona_id(context, umo) or "").strip()
    persona_mgr = getattr(context, "persona_manager", None)
    resolver = getattr(persona_mgr, "resolve_selected_persona", None)
    if resolver is not None:
        try:
            resolved = await _call_persona_resolver(
                resolver,
                umo=umo, conversation_persona_id=conversation_id or None,
                platform_name="", provider_settings=None,
            )
            if isinstance(resolved, (tuple, list)) and len(resolved) >= 2:
                selected = str(resolved[0] or "").strip()
                raw_forced = resolved[2] if len(resolved) > 2 else None
                # 旧版第 3 位是「强制指定的人格 id」；4.30 起这一位改成了
                # use_webchat_special_default(bool)，再当 id 用就会让
                # selected == forced 永不成立，把绑定的身份判成「未绑定」。
                forced = raw_forced.strip() if isinstance(raw_forced, str) else ""
                if selected == NO_PERSONA_MARKER or forced == NO_PERSONA_MARKER:
                    return ""
                if selected and resolved[1] and selected == (forced or conversation_id):
                    return selected
                return ""
        except Exception as exc:
            logger.debug(f"[autonomous_social] persona ID 解析失败: {exc}")
    # Older APIs may not provide the resolver, but an explicit conversation ID
    # still supplies positive evidence. Never substitute a display/default ID.
    return "" if conversation_id == NO_PERSONA_MARKER else conversation_id


async def _prefer_platform_persona(persona_mgr: Any, umo: str, persona: Any) -> Any:
    """会话人格没绑时，用 umo 前缀（平台名）的同名人格。

    线上三个 bot（露娜/阿莉娜/娜莉灵）的会话人格全为空，AstrBot 于是全部回落到
    全局默认「娜莉灵」——另外两个 bot 的主动消息都在用娜莉灵的口吻，用户一眼看出
    串台。人格表里正好有同名人格，所以按前缀取一次就对了。

    只在「解析结果与平台名不一致」时替换；拿不到同名人格就原样返回，绝不抛。
    """
    try:
        platform_name = str(umo or "").split(":")[0].strip()
        if not platform_name:
            return persona
        if _persona_name(persona) == platform_name:
            return persona
        cand = persona_mgr.get_persona(platform_name)
        if inspect.isawaitable(cand):
            cand = await cand
        if not cand:
            return persona
        if not _persona_prompt(cand):
            return persona
        logger.info(f"[autonomous_social] 会话 {umo} 未绑人格，按平台名取用「{platform_name}」")
        return cand
    except Exception:
        return persona