"""Core 只读角色路由：门面和 JSON 共用，不从会话/历史键推测人格。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Collection, Optional


_PERSONA_PREFIX = "persona-id:"


def is_persona_role(role_id: object) -> bool:
    return isinstance(role_id, str) and role_id.startswith(_PERSONA_PREFIX)


@dataclass(frozen=True)
class RoleRoute:
    """本轮可询问的角色键、诊断，以及能否跨到 JSON 旧 BOT 桶。"""

    role_id: Optional[str]
    reason: str
    allow_legacy_bid: bool


def resolve_role(
    role_ids: Collection[str],
    bid: str,
    *,
    persona_id: str = "",
    allow_legacy_bid: bool,
    try_unlisted_persona: bool = False,
    try_unlisted_legacy_bid: bool = False,
) -> RoleRoute:
    """只选显式 canonical 键，或有旧接口依据的精确 BOT 键。

    `try_unlisted_*` 仅用于门面没有可用角色枚举时的只读查询；JSON 必须实际有键。
    枚举里只要有 canonical 键，剩下的旧 BOT 键也不能当成当前角色。
    """
    explicit = persona_id.strip() if isinstance(persona_id, str) else ""
    canonical = ""
    if explicit:
        canonical = explicit if is_persona_role(explicit) else _PERSONA_PREFIX + explicit
        if not canonical[len(_PERSONA_PREFIX):].strip():
            return RoleRoute(None, "Core 人格 ID 为空，未进行角色查询", False)

    allow_legacy = allow_legacy_bid and not any(is_persona_role(key) for key in role_ids)
    if canonical and canonical in role_ids:
        return RoleRoute(canonical, "按显式人格读取 Core 角色", False)
    if canonical and not role_ids and try_unlisted_persona:
        return RoleRoute(canonical, "Core 角色列表为空或不可用，仅直试显式人格键", False)

    # bid 必须由调用者提供真正的 BOT ID；不拆平台、UMO、群键，也不靠唯一角色猜。
    legacy_bid = str(bid) if isinstance(bid, str) or type(bid) is int else ""
    if allow_legacy and legacy_bid.strip() and not is_persona_role(legacy_bid):
        if legacy_bid in role_ids:
            return RoleRoute(legacy_bid, "旧 Core：按精确 BOT ID 读取角色", True)
        if not role_ids and try_unlisted_legacy_bid:
            return RoleRoute(legacy_bid, "旧 Core 无可用角色列表，仅直试精确 BOT ID", True)

    if canonical:
        return RoleRoute(None, "Core 没有显式人格对应的角色，未改用其他角色", allow_legacy)
    if not allow_legacy:
        return RoleRoute(None, "未解析显式人格，不能用 BOT 别名或历史桶代替 Core 角色", False)
    return RoleRoute(None, "旧 Core 未找到精确 BOT 角色", True)
