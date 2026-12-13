"""分类相关 Pydantic 模型"""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from schemas.base import OrmBase


def _strip_required(v: str) -> str:
    """必填文本：``min_length=1`` 挡不住 ``"   "``（整改 D7）"""
    v = v.strip()
    if not v:
        raise ValueError("不能为空或纯空白")
    return v


def _strip_optional(v: Optional[str]) -> Optional[str]:
    """可选文本：None 直通，给了就 strip 且不得为空白"""
    if v is None:
        return v
    v = v.strip()
    if not v:
        raise ValueError("不能为空白")
    return v


class CategoryCreate(BaseModel):
    """创建分类请求"""
    name: str = Field(..., min_length=1, max_length=50, description="分类名称")
    type: int = Field(...,ge=0,le=1, description="类型：0支出 1收入")
    icon: Optional[str] = Field(None, max_length=50, description="图标")
    sort_order: int = Field(0, alias="sortOrder", description="排序")
    ledger_id: Optional[int] = Field(None, alias="ledgerId", ge=0, description="家庭账本 ID；缺省/0=个人账本")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        """此前空名/空白名可直写 crud 入库"""
        return _strip_required(v)


class CategoryUpdate(BaseModel):
    """更新分类请求"""
    name: Optional[str] = Field(None, min_length=1, max_length=50, description="分类名称")
    type: Optional[int] = Field(None, ge=0, le=1, description="类型：0支出 1收入")
    icon: Optional[str] = Field(None, max_length=50, description="图标")
    sort_order: Optional[int] = Field(None, alias="sortOrder", description="排序")

    model_config = ConfigDict(populate_by_name=True)

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: Optional[str]) -> Optional[str]:
        return _strip_optional(v)


class CategoryOut(OrmBase):
    """分类输出（对齐 10-实现骨架.md §2.1 响应契约）"""
    id: int
    user_id: Optional[int] = Field(None, alias="userId", description="归属用户；ledgerId 为 null 时 null=系统预设")
    ledger_id: Optional[int] = Field(None, alias="ledgerId", description="家庭账本 ID；null=系统预设或个人分类")
    creator_name_snapshot: Optional[str] = Field(None, alias="creatorNameSnapshot")
    name: str
    type: int = Field(..., description="0=支出，1=收入")
    icon: Optional[str] = None
    sort_order: int = Field(0, alias="sortOrder")
    created_at: Optional[datetime] = Field(None, alias="createTime")
    updated_at: Optional[datetime] = Field(None, alias="updateTime")
