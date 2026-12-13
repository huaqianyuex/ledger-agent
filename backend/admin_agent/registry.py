"""管理助手工具注册表 —— 独立于用户侧 Agent 的白名单。

用户侧 Agent 只认识 ``agent.registry.TOOLS``；管理端工具放在本模块，
即使提示词注入也不可能让用户侧编排器调用 ``admin.*``。
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from pydantic import BaseModel

from agent.registry import ToolSpec

_IDENTITY_FIELDS = frozenset({"user_id", "ledger_id", "userId", "ledgerId"})

TOOLS: dict[str, ToolSpec] = {}


def admin_tool(
    name: str,
    input_model: type[BaseModel],
    *,
    permission: str = "assistant.use",
    write: bool = False,
    timeout_ms: int = 5000,
):
    def decorator(func: Callable[..., Awaitable[Any]]):
        if name in TOOLS:
            raise ValueError(f"duplicate admin tool: {name}")
        leaked = set(input_model.model_fields) & _IDENTITY_FIELDS
        if leaked:
            raise ValueError(f"admin tool {name} exposes identity fields: {sorted(leaked)}")
        TOOLS[name] = ToolSpec(
            name=name,
            func=func,
            input_model=input_model,
            write=write,
            timeout_ms=timeout_ms,
            permission=permission,
        )
        return func

    return decorator


def get_tool(name: str) -> ToolSpec:
    spec = TOOLS.get(name)
    if spec is None:
        raise KeyError(f"unknown admin tool: {name}")
    return spec


def tool_names() -> list[str]:
    return sorted(TOOLS)
