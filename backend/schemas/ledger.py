"""家庭共享账本 Pydantic 模型。

字段命名沿用项目约定：Python snake_case，对外 camelCase；业务接口统一信封。
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.base import OrmBase


class LedgerCreateIn(BaseModel):
    """创建家庭账本；copy_months 仅复制本人有效账单。"""

    name: str = Field(..., min_length=1, max_length=50, description="家庭账本名称")
    copy_months: list[str] = Field(default_factory=list, max_length=12, alias="copyMonths")
    client_request_id: Optional[str] = Field(None, max_length=64, alias="clientRequestId")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("家庭账本名称不能为空")
        return v

    @field_validator("copy_months")
    @classmethod
    def _months(cls, value: list[str]) -> list[str]:
        import re

        out: list[str] = []
        for item in value:
            item = item.strip()
            if not re.fullmatch(r"(19|20)\d{2}-(0[1-9]|1[0-2])", item):
                raise ValueError("copyMonths 必须为 yyyy-MM 格式")
            if item not in out:
                out.append(item)
        return out


class LedgerUpdateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("家庭账本名称不能为空")
        return v


class LedgerCreateOut(BaseModel):
    id: int
    name: str
    role: int
    copied_record_count: int = Field(alias="copiedRecordCount")
    copied_category_count: int = Field(alias="copiedCategoryCount")


class LedgerOut(OrmBase):
    id: int
    name: str
    owner_id: int = Field(alias="ownerId")
    role: int
    status: int
    member_count: int = Field(0, alias="memberCount")
    created_at: Optional[datetime] = Field(None, alias="createdAt")


class LedgerListOut(BaseModel):
    id: int
    name: str
    type: Literal["personal", "family"]
    role: int
    owner_id: Optional[int] = Field(None, alias="ownerId")
    status: int


class LedgerMemberOut(BaseModel):
    user_id: int = Field(alias="userId")
    username: str
    nickname: Optional[str] = None
    avatar: Optional[str] = None
    role: int
    status: int
    joined_at: Optional[datetime] = Field(None, alias="joinedAt")


class LedgerMemberRoleIn(BaseModel):
    role: int = Field(..., ge=2, le=3, description="2管理员 3成员")


class LedgerTransferIn(BaseModel):
    target_user_id: int = Field(..., alias="targetUserId", ge=1)


class LedgerInviteOut(OrmBase):
    id: int
    ledger_id: int = Field(alias="ledgerId")
    code_prefix: str = Field(alias="codePrefix")
    status: int
    expires_at: datetime = Field(alias="expiresAt")
    created_by: Optional[int] = Field(None, alias="createdBy")
    used_by: Optional[int] = Field(None, alias="usedBy")
    approved_by: Optional[int] = Field(None, alias="approvedBy")
    created_at: Optional[datetime] = Field(None, alias="createdAt")


class LedgerInviteCreateOut(LedgerInviteOut):
    code: str = Field(..., description="完整邀请码，仅创建时返回一次")


class LedgerInviteAcceptIn(BaseModel):
    code: str = Field(..., min_length=4, max_length=32)

    @field_validator("code")
    @classmethod
    def _code(cls, v: str) -> str:
        v = v.strip().upper()
        if not v:
            raise ValueError("邀请码不能为空")
        return v
