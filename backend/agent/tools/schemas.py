"""工具入参模型 —— 全部 camelCase alias，身份字段（userId/ledgerId）一律不出现。

金额用字符串承载，工具内部转 Decimal；这样 JSON 往返不会把 35.00 变成 35.0，
也不会出现 float 精度问题。
"""

from __future__ import annotations

import re
from datetime import date as DateType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_AMOUNT_RE = re.compile(r"^\d{1,8}(\.\d{1,2})?$")


def _check_amount(value: str) -> str:
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not _AMOUNT_RE.match(value):
        raise ValueError("金额格式应为最多 8 位整数 + 最多 2 位小数")
    return value


class _Aliased(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class ParseIn(_Aliased):
    message: str = Field(..., min_length=1, max_length=500)


class ResolveCategoryIn(_Aliased):
    name: str = Field(..., min_length=1, max_length=50)


class RecordItemIn(_Aliased):
    amount: str
    type: Literal[0, 1] = 0
    category_id: int | None = Field(None, alias="categoryId", ge=1)
    category_name: str | None = Field(None, alias="categoryName", max_length=50)
    date: DateType
    remark: str | None = Field(None, max_length=200)
    confidence: float = Field(1.0, ge=0.0, le=1.0)

    _amount = field_validator("amount")(_check_amount)

    @model_validator(mode="after")
    def _need_category(self) -> "RecordItemIn":
        if self.category_id is None and not self.category_name:
            raise ValueError("categoryId 与 categoryName 至少提供一项")
        return self


class CreateTransactionsIn(_Aliased):
    items: list[RecordItemIn] = Field(..., min_length=1, max_length=10)
    idempotency_key: str = Field(..., alias="idempotencyKey", min_length=1, max_length=64)
    source: Literal["text", "voice", "import"] = "text"


class PatchIn(_Aliased):
    amount: str | None = None
    date: DateType | None = None
    category_id: int | None = Field(None, alias="categoryId", ge=1)
    type: Literal[0, 1] | None = None
    remark: str | None = Field(None, max_length=200)

    @field_validator("amount")
    @classmethod
    def _amount(cls, value: str | None) -> str | None:
        return _check_amount(value) if value is not None else None

    @model_validator(mode="after")
    def _at_least_one(self) -> "PatchIn":
        if not self.model_fields_set:
            raise ValueError("至少提供一个待修改字段")
        return self


class UpdateTransactionIn(_Aliased):
    record_id: int = Field(..., alias="recordId", ge=1)
    patch: PatchIn
    reason: str | None = Field(None, max_length=100)
    idempotency_key: str = Field(..., alias="idempotencyKey", min_length=1, max_length=64)


class DeleteTransactionIn(_Aliased):
    record_id: int = Field(..., alias="recordId", ge=1)
    reason: str | None = Field(None, max_length=100)
    idempotency_key: str = Field(..., alias="idempotencyKey", min_length=1, max_length=64)


class RestoreTransactionIn(_Aliased):
    undo_token: str = Field(..., alias="undoToken", min_length=8, max_length=128)


class ListScopesIn(_Aliased):
    pass


class QueryTransactionsIn(_Aliased):
    date_from: DateType = Field(..., alias="dateFrom")
    date_to: DateType = Field(..., alias="dateTo")
    category_id: int | None = Field(None, alias="categoryId", ge=1)
    keyword: str | None = Field(None, max_length=20)
    type: Literal[0, 1] = 0
    limit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(None, max_length=64)


class MonthlySummaryIn(_Aliased):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)


class CategoryBreakdownIn(_Aliased):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    type: Literal[0, 1] = 0
    top_n: int = Field(10, alias="topN", ge=1, le=20)


class InsightExplainIn(_Aliased):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    question: str | None = Field(None, max_length=200)


class KnowledgeSearchIn(_Aliased):
    query: str = Field(..., min_length=1, max_length=200)
    top_k: int = Field(3, alias="topK", ge=1, le=10)


class ProfileGetIn(_Aliased):
    pass


class BudgetStatusIn(_Aliased):
    year: int | None = Field(None, ge=2000, le=2100)
    month: int | None = Field(None, ge=1, le=12)


class BudgetItemIn(_Aliased):
    category_id: int = Field(..., alias="categoryId", ge=1)
    amount: str = Field(..., description="分类限额（字符串金额）")

    _amount = field_validator("amount")(_check_amount)


class BudgetUpsertIn(_Aliased):
    year: int = Field(..., ge=2000, le=2100)
    month: int = Field(..., ge=1, le=12)
    total_amount: str = Field(..., alias="totalAmount", description="总预算；0=仅分类预算")
    items: list[BudgetItemIn] = Field(default_factory=list, max_length=50)
    note: str | None = Field(None, max_length=200)

    @field_validator("total_amount")
    @classmethod
    def _total(cls, value: str) -> str:
        return _check_amount(value)

    @model_validator(mode="after")
    def _consistency(self) -> "BudgetUpsertIn":
        total = float(self.total_amount)
        if total <= 0 and not self.items:
            raise ValueError("总预算与分类限额至少设置一项")
        if total > 0 and self.items:
            if sum(float(i.amount) for i in self.items) > total:
                raise ValueError("分类限额合计不能超过总预算")
        if len({i.category_id for i in self.items}) != len(self.items):
            raise ValueError("分类限额中存在重复分类")
        return self