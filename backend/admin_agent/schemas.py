"""管理助手 Agent 的公共类型 —— 意图、槽位、运行上下文、工具结果。

与用户侧 ``agent.schemas`` 分开：管理端的错误码、权限、目标筛选都是独立域，
不把 ``CAP_EXCEEDED`` 等塞进用户侧 ``ToolErrorCode``，避免影响现有 Agent。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from models.user import User


class AdminIntent(str, Enum):
    SEND_EMAIL = "send_email"
    BAN_USERS = "ban_users"
    UNBAN_USERS = "unban_users"
    QUERY_USERS = "query_users"
    TASK_STATUS = "task_status"
    TASK_CANCEL = "task_cancel"
    TASK_RETRY = "task_retry"
    HELP = "help"
    REFUSE = "refuse"


class AdminToolErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    CONFLICT = "CONFLICT"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    INTERNAL = "INTERNAL"
    INTENT_LOW_CONFIDENCE = "INTENT_LOW_CONFIDENCE"
    SLOT_MISSING = "SLOT_MISSING"
    TARGET_EMPTY = "TARGET_EMPTY"
    TARGET_TOO_MANY = "TARGET_TOO_MANY"
    CAP_EXCEEDED = "CAP_EXCEEDED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    RATE_LIMITED = "RATE_LIMITED"
    TASK_STATE_CONFLICT = "TASK_STATE_CONFLICT"
    CONFIRM_EXPIRED = "CONFIRM_EXPIRED"
    PASSWORD_INVALID = "PASSWORD_INVALID"
    SMTP_NOT_CONFIGURED = "SMTP_NOT_CONFIGURED"
    TEMPLATE_NOT_FOUND = "TEMPLATE_NOT_FOUND"
    TEMPLATE_INVALID_VARIABLE = "TEMPLATE_INVALID_VARIABLE"
    DUPLICATE_EMAIL = "DUPLICATE_EMAIL"
    DAILY_LIMIT_EXCEEDED = "DAILY_LIMIT_EXCEEDED"
    ITEM_RETRY_EXHAUSTED = "ITEM_RETRY_EXHAUSTED"


class AdminToolError(BaseModel):
    code: AdminToolErrorCode
    message: str


class AdminToolResult(BaseModel):
    ok: bool
    data: Any | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    error: AdminToolError | None = None
    meta: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def success(cls, data: Any = None, **meta: Any) -> "AdminToolResult":
        return cls(ok=True, data=data, meta=meta)

    @classmethod
    def failure(
        cls, code: AdminToolErrorCode | str, message: str, **meta: Any
    ) -> "AdminToolResult":
        return cls(
            ok=False,
            error=AdminToolError(code=AdminToolErrorCode(code), message=message),
            meta=meta,
        )


class AdminFilters(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    keyword: str | None = None
    status: int | None = Field(None, ge=0, le=1)
    role: int | None = Field(None, ge=0, le=1)
    has_email: bool | None = Field(None, alias="hasEmail")
    membership_tier: int | None = Field(None, alias="membershipTier", ge=0, le=1)
    membership_expires_after: date | None = Field(None, alias="membershipExpiresAfter")
    membership_expires_before: date | None = Field(None, alias="membershipExpiresBefore")
    registered_from: date | None = Field(None, alias="registeredFrom")
    registered_to: date | None = Field(None, alias="registeredTo")
    last_login_before: date | None = Field(None, alias="lastLoginBefore")
    banned_after: date | None = Field(None, alias="bannedAfter")
    banned_before: date | None = Field(None, alias="bannedBefore")
    ban_reason_keyword: str | None = Field(None, alias="banReasonKeyword", max_length=100)
    ban_expires_before: date | None = Field(None, alias="banExpiresBefore")


class AdminSlots(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    target_mode: Literal["filter", "ids", "upload"] = Field("filter", alias="targetMode")
    filters: AdminFilters = Field(default_factory=AdminFilters)
    user_ids: list[int] = Field(default_factory=list, alias="userIds", max_length=2000)
    template_key: str | None = Field(None, alias="templateKey", max_length=64)
    template_vars: dict[str, str] = Field(default_factory=dict, alias="templateVars")
    ban_reason: str | None = Field(None, alias="banReason", max_length=200)
    duration_days: int | None = Field(None, alias="durationDays", ge=1, le=3650)
    task_id: str | None = Field(None, alias="taskId", max_length=40)

    def filter_dict(self) -> dict[str, Any]:
        return self.filters.model_dump(by_alias=False, exclude_none=True)

    def merged(self, patch: "AdminSlots") -> "AdminSlots":
        """把追问补全的槽位合并到旧槽位；filters 做字段级合并。"""
        base = self.model_dump(by_alias=False)
        new = patch.model_dump(by_alias=False, exclude_defaults=True)
        if "filters" in new:
            merged_filters = {
                **base.get("filters", {}),
                **{k: v for k, v in new["filters"].items() if v is not None},
            }
            new["filters"] = merged_filters
        base.update(new)
        return AdminSlots.model_validate(base)


class AdminIntentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: AdminIntent
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    slots: AdminSlots = Field(default_factory=AdminSlots)


@dataclass
class AdminRunContext:
    db: AsyncSession
    admin: User
    run_id: str
    session_id: str | None
    permissions: set[str]
    idempotency_key: str
    seq: int = 0
    tool_calls: int = 0

    @property
    def admin_id(self) -> int:
        return self.admin.id

    def can_call_tool(self) -> bool:
        from config.settings import AGENT_MAX_TOOL_CALLS

        return self.tool_calls < AGENT_MAX_TOOL_CALLS
