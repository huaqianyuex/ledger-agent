"""管理助手 Pydantic 模型 — 请求/响应统一 camelCase 别名。

与现有管理端口径一致：Python snake_case，对外 camelCase；*Out 继承 OrmBase。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AdminAssistantRunIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session_id: str | None = Field(None, alias="sessionId")
    message: str = Field(..., min_length=1, max_length=4000)
    client_msg_id: str | None = Field(None, alias="clientMsgId", max_length=64)
    upload_token: str | None = Field(None, alias="uploadToken", max_length=40)


class AdminConfirmIn(BaseModel):
    token: str = Field(..., min_length=8, max_length=128)
    password: str | None = Field(None, min_length=1, max_length=128)


class TaskItemOut(BaseModel):
    id: int
    user_id: int = Field(..., alias="userId")
    username: str | None = Field(None, alias="username")
    recipient_masked: str | None = Field(None, alias="recipientMasked")
    status: str
    attempts: int
    error_code: str | None = Field(None, alias="errorCode")
    error_message: str | None = Field(None, alias="errorMessage")
    result: dict[str, Any] | None = Field(None, alias="result")
    updated_at: datetime | None = Field(None, alias="updatedAt")


class TaskOut(BaseModel):
    task_id: str = Field(..., alias="taskId")
    admin_id: int = Field(..., alias="adminId")
    admin_username: str = Field(..., alias="adminUsername")
    action: str
    status: str
    risk_level: str = Field(..., alias="riskLevel")
    target_count: int = Field(..., alias="targetCount")
    success_count: int = Field(..., alias="successCount")
    failed_count: int = Field(..., alias="failedCount")
    skipped_count: int = Field(..., alias="skippedCount")
    cancelled_count: int = Field(..., alias="cancelledCount")
    preview: dict[str, Any] | None = None
    params: dict[str, Any] | None = None
    error_code: str | None = Field(None, alias="errorCode")
    error_message: str | None = Field(None, alias="errorMessage")
    retry_of_task_id: str | None = Field(None, alias="retryOfTaskId")
    created_at: datetime | None = Field(None, alias="createdAt")
    confirmed_at: datetime | None = Field(None, alias="confirmedAt")
    started_at: datetime | None = Field(None, alias="startedAt")
    finished_at: datetime | None = Field(None, alias="finishedAt")


class TaskListOut(BaseModel):
    items: list[TaskOut]
    total: int


class TaskItemListOut(BaseModel):
    items: list[TaskItemOut]
    total: int


class TemplateIn(BaseModel):
    template_key: str | None = Field(None, alias="templateKey", max_length=64)
    name: str | None = Field(None, max_length=100)
    subject: str | None = Field(None, max_length=200)
    body: str | None = Field(None, max_length=5000)
    variables: list[str] | None = None
    status: int | None = Field(None, ge=0, le=1)

    @field_validator("subject", "body", "name", "template_key")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("不能为空白")
        return v


class TemplateOut(BaseModel):
    id: int
    template_key: str = Field(..., alias="templateKey")
    name: str
    subject: str
    body: str
    variables: list[str] = Field(default_factory=list)
    is_system: bool = Field(..., alias="isSystem")
    status: int
    version: int
    updated_at: datetime | None = Field(None, alias="updatedAt")


class TemplatePreviewIn(BaseModel):
    user_id: int | None = Field(None, alias="userId", ge=1)
    variables: dict[str, str] = Field(default_factory=dict)


class TemplatePreviewOut(BaseModel):
    subject: str
    body: str
    missing_variables: list[str] = Field(default_factory=list, alias="missingVariables")


class PermissionUpdateIn(BaseModel):
    permissions: list[str] = Field(..., max_length=32)


class AdminPermissionOut(BaseModel):
    admin_id: int = Field(..., alias="adminId")
    username: str
    permissions: list[str]
    configured: bool


class PermissionMeOut(BaseModel):
    permissions: list[str]


class TargetParseOut(BaseModel):
    upload_token: str = Field(..., alias="uploadToken")
    user_ids: list[int] = Field(default_factory=list, alias="userIds")
    valid_count: int = Field(..., alias="validCount")
    invalid_count: int = Field(..., alias="invalidCount")
    duplicate_count: int = Field(..., alias="duplicateCount")
    invalid_samples: list[str] = Field(default_factory=list, alias="invalidSamples")


class AuditOut(BaseModel):
    id: int
    task_id: str | None = Field(None, alias="taskId")
    admin_id: int | None = Field(None, alias="adminId")
    admin_username: str | None = Field(None, alias="adminUsername")
    action: str
    phase: str
    target_count: int = Field(0, alias="targetCount")
    success_count: int = Field(0, alias="successCount")
    failed_count: int = Field(0, alias="failedCount")
    skipped_count: int = Field(0, alias="skippedCount")
    detail: dict[str, Any] | None = Field(None, alias="detail")
    ip: str | None = None
    created_at: datetime | None = Field(None, alias="createdAt")


class AuditListOut(BaseModel):
    items: list[AuditOut]
    total: int


TaskStatus = Literal[
    "draft",
    "awaiting_confirm",
    "queued",
    "running",
    "cancel_requested",
    "cancelled",
    "succeeded",
    "partial",
    "failed",
    "expired",
]
