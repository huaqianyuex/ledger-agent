"""预算管理相关 Pydantic 模型

字段命名规则（对齐 schemas/record.py §0 注释）：
  Python 字段名用 snake_case，对外 JSON 键用 camelCase（靠 alias）；
  service 层统一 ``model_dump(by_alias=True)``（python 模式，保留 Decimal 给
  jsonable_encoder 转数字，勿用 mode="json" 把金额变字符串）。

进度口径（services/budget.py 计算）：
  - ratio   = spent / limit * 100，保留一位小数（与分类统计 percentage 同精度）；
  - level   0 正常（ratio<80）/ 1 接近超支（80≤ratio<100）/ 2 已超支（ratio≥100）；
  - remaining = limit - spent，可为负（超支时前端展示红色负数）；
  - total_amount=0 的预算「仅分类预算」，总额级 ratio/level 恒 0（不参与预警）。
"""

from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.base import OrmBase

MAX_AMOUNT = Decimal("99999999.99")
MAX_ITEMS = 50


class BudgetItemIn(BaseModel):
    """分类限额条目（创建/更新共用）"""
    category_id: int = Field(..., alias="categoryId", description="支出分类 ID")
    amount: Decimal = Field(..., ge=0, le=MAX_AMOUNT, description="分类限额")

    model_config = ConfigDict(populate_by_name=True)


def _check_budget_consistency(total_amount: Decimal, items: List["BudgetItemIn"]) -> None:
    """总额与分类限额至少设一个；分类去重防呆（POST/PUT 共用）"""
    if total_amount == 0 and not items:
        raise ValueError("总预算与分类限额至少设置一项")
    category_ids = [item.category_id for item in items]
    if len(category_ids) != len(set(category_ids)):
        raise ValueError("分类限额中存在重复分类")


class BudgetUpsertIn(BaseModel):
    """创建月度预算请求（POST 即 UPSERT，每月每用户一份）

    业务规则：
    - items 为空列表表示只设总额预算；总额与分类限额不能同时为 0/空；
    - 同一 category_id 重复出现视为请求错误（400），由模型层统一校验。
    """
    year: int = Field(..., ge=2000, le=2100, description="预算年份")
    month: int = Field(..., ge=1, le=12, description="预算月份 1-12")
    total_amount: Decimal = Field(0, alias="totalAmount", ge=0, le=MAX_AMOUNT,
                                  description="月度总预算；0=仅分类预算")
    note: Optional[str] = Field(None, max_length=200, description="备注")
    ledger_id: Optional[int] = Field(None, alias="ledgerId", ge=0, description="家庭账本 ID；缺省/0=个人账本")
    items: List[BudgetItemIn] = Field(default_factory=list, max_length=MAX_ITEMS,
                                      description="分类限额明细（≤50 条）")

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def _check(self) -> "BudgetUpsertIn":
        _check_budget_consistency(self.total_amount, self.items)
        return self


class BudgetUpdateIn(BaseModel):
    """更新月度预算请求（PUT /{id}）— 年月不可改，改年月请删除后重建"""
    total_amount: Decimal = Field(0, alias="totalAmount", ge=0, le=MAX_AMOUNT,
                                  description="月度总预算；0=仅分类预算")
    note: Optional[str] = Field(None, max_length=200, description="备注")
    items: List[BudgetItemIn] = Field(default_factory=list, max_length=MAX_ITEMS,
                                      description="分类限额明细（≤50 条）")

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def _check(self) -> "BudgetUpdateIn":
        _check_budget_consistency(self.total_amount, self.items)
        return self


class BudgetItemOut(OrmBase):
    """分类预算执行明细项"""
    id: int
    category_id: int = Field(..., alias="categoryId")
    category_name: str = Field(..., alias="categoryName")
    amount: Decimal = Field(..., description="分类限额")
    spent: Decimal = Field(0, description="当月该分类实际支出（status=1 口径）")
    ratio: float = Field(0, description="执行率百分比，一位小数")
    level: int = Field(0, description="0正常 1接近超支 2已超支")
    remaining: Decimal = Field(0, description="剩余限额，可为负")


class BudgetOut(OrmBase):
    """月度预算执行视图（GET ""、GET /current、GET /{id}/progress 共用结构）"""
    id: int
    year: int
    month: int
    total_amount: Decimal = Field(..., alias="totalAmount")
    note: Optional[str] = None
    ledger_id: Optional[int] = Field(None, alias="ledgerId")
    creator_name_snapshot: Optional[str] = Field(None, alias="creatorNameSnapshot")
    items: List[BudgetItemOut] = Field(default_factory=list)
    total_spent: Decimal = Field(0, alias="totalSpent", description="当月实际总支出")
    total_ratio: float = Field(0, alias="totalRatio", description="总额执行率；仅分类预算时恒 0")
    total_level: int = Field(0, alias="totalLevel", description="总额级预警级别；仅分类预算时恒 0")
    total_remaining: Decimal = Field(0, alias="totalRemaining")
    item_total_budget: Decimal = Field(0, alias="itemTotalBudget", description="分类限额合计")


class BudgetAlertOut(OrmBase):
    """预算预警条目（P1 预警中心出参）"""
    id: int
    budget_id: int = Field(..., alias="budgetId")
    item_id: int = Field(..., alias="itemId", description="0=总额级")
    alert_level: int = Field(..., alias="alertLevel", description="1接近超支 2已超支")
    spent_amount: Decimal = Field(..., alias="spentAmount")
    budget_amount: Decimal = Field(..., alias="budgetAmount")
    message: str
    read_status: int = Field(..., alias="readStatus", description="0未读 1已读")
    created_at: Optional[object] = Field(None, alias="createdAt")


class BudgetAdoptItemIn(BaseModel):
    """AI 建议采纳条目 — category 为**分类名称**（LLM 输出是名称不是 ID）"""
    category: str = Field(..., min_length=1, max_length=50, description="分类名称（精确匹配）")
    limit: Decimal = Field(..., ge=0, le=MAX_AMOUNT, description="分类限额")


class BudgetAdoptIn(BaseModel):
    """AI 预算建议一键采纳请求（POST /api/budgets/adopt-ai）

    前端先调 /api/ai/analyze/budget 拿到 BudgetPlan，用户确认后原样提交：
    monthlyBudget → totalAmount；categoryLimits → items（名称映射）。
    """
    year: int = Field(..., ge=2000, le=2100, description="预算年份")
    month: int = Field(..., ge=1, le=12, description="预算月份 1-12")
    monthly_budget: Decimal = Field(0, alias="monthlyBudget", ge=0, le=MAX_AMOUNT,
                                    description="月度总预算；0=仅分类限额")
    items: List[BudgetAdoptItemIn] = Field(default_factory=list, max_length=MAX_ITEMS,
                                           description="分类限额（按名称映射）")
    note: Optional[str] = Field(None, max_length=200, description="备注")
    ledger_id: Optional[int] = Field(None, alias="ledgerId", ge=0, description="家庭账本 ID；缺省/0=个人账本")

    model_config = ConfigDict(populate_by_name=True)

    @model_validator(mode="after")
    def _check(self) -> "BudgetAdoptIn":
        """总额与分类限额至少设一项；按**分类名称**去重（LLM 可能输出同名条目）"""
        if self.monthly_budget == 0 and not self.items:
            raise ValueError("总预算与分类限额至少设置一项")
        names = [item.category for item in self.items]
        if len(names) != len(set(names)):
            raise ValueError("分类限额中存在重复分类")
        return self
