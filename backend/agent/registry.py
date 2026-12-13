"""工具注册表 —— @tool 装饰器、入参模型登记、身份字段守卫。

一切工具都必须在这里登记，编排器只按名字调用登记过的工具；这既是白名单，
也是「LLM 不能凭空发明工具」的实现层保证。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from pydantic import BaseModel

# 这些字段只能由 RunContext 注入，绝不允许出现在工具的 JSON Schema 里
_IDENTITY_FIELDS = frozenset({"user_id", "ledger_id", "userId", "ledgerId"})


@dataclass(frozen=True)
class ToolSpec:
    name: str
    func: Callable[..., Awaitable[Any]]
    input_model: type[BaseModel]
    write: bool
    timeout_ms: int
    permission: str | None = None


TOOLS: dict[str, ToolSpec] = {}


def tool(
    name: str,
    input_model: type[BaseModel],
    *,
    write: bool = False,
    timeout_ms: int = 3000,
    permission: str | None = None,
):
    """登记一个工具。重名或 Schema 暴露身份字段时在导入期直接失败。"""

    def decorator(func: Callable[..., Awaitable[Any]]):
        if name in TOOLS:
            raise ValueError(f"duplicate tool name: {name}")
        leaked = set(input_model.model_fields) & _IDENTITY_FIELDS
        if leaked:
            raise ValueError(f"tool {name} exposes identity fields: {sorted(leaked)}")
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
        raise KeyError(f"unknown tool: {name}")
    return spec


def tool_names() -> list[str]:
    return sorted(TOOLS)