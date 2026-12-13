"""Agent 编排公共类型 —— 工具结果信封、运行上下文、意图与槽位。

约定：
- 工具返回统一信封 ``ToolResult``，编排器只认这个结构；
- ``RunContext`` 由服务端构造，``user_id/ledger_id`` 只存在于这里，
  **不进入任何工具的 JSON Schema**（水平越权的第一道闸）；
- 金额在工具入参里是字符串，内部转 Decimal（records.amount 是 Numeric(10,2)）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as DateType
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from services.ledger_scope import LedgerScope


class Intent(str, Enum):
    RECORD = "record"
    QUERY = "query"
    AMEND = "amend"
    DELETE = "delete"
    BUDGET_CHECK = "budget_check"
    BUDGET_SET = "budget_set"
    ALERT_SET = "alert_set"
    KNOWLEDGE = "knowledge"
    CHITCHAT = "chitchat"
    REFUSE = "refuse"


class RunStatus(str, Enum):
    RECEIVED = "received"
    ROUTED = "routed"
    CLARIFYING = "clarifying"
    PLANNED = "planned"
    EXECUTING = "executing"
    AWAITING_CONFIRM = "awaiting_confirm"
    VERIFIED = "verified"
    COMPOSED = "composed"
    DONE = "done"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class RiskLevel(str, Enum):
    HISTORY = "history"
    AMOUNT = "amount"
    AMOUNT_HARD = "amount_hard"
    BATCH = "batch"
    CONFIDENCE = "confidence"
    BACKDATE = "backdate"
    BUDGET_DOWN = "budget_down"


class ToolErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    CONFLICT = "CONFLICT"
    LIMIT_EXCEEDED = "LIMIT_EXCEEDED"
    UPSTREAM_BUSY = "UPSTREAM_BUSY"
    INTERNAL = "INTERNAL"
    VERIFY_FAILED = "VERIFY_FAILED"


class ToolError(BaseModel):
    code: ToolErrorCode
    message: str


class ToolResult(BaseModel):
    """工具统一返回信封（见方案 §3.1）"""

    ok: bool
    data: Any | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    error: ToolError | None = None
    meta: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def success(cls, data: Any = None, *, warnings: list[dict] | None = None,
                **meta: Any) -> "ToolResult":
        return cls(ok=True, data=data, warnings=warnings or [], meta=meta)

    @classmethod
    def failure(cls, code: ToolErrorCode | str, message: str,
                *, retryable: bool = False, **meta: Any) -> "ToolResult":
        return cls(
            ok=False,
            error=ToolError(code=ToolErrorCode(code), message=message),
            meta={**meta, "retryable": retryable},
        )


class SlotSet(BaseModel):
    """跨轮槽位快照；全字段可选，缺什么由 slots.missing_slots 判定。"""

    model_config = ConfigDict(populate_by_name=True)

    amount: Decimal | None = None
    type: int | None = None
    category_id: int | None = Field(None, alias="categoryId")
    category_name: str | None = Field(None, alias="categoryName")
    date: DateType | None = None
    remark: str | None = None
    period_start: DateType | None = Field(None, alias="periodStart")
    period_end: DateType | None = Field(None, alias="periodEnd")
    keyword: str | None = None
    record_id: int | None = Field(None, alias="recordId")
    field: str | None = None
    new_value: str | None = Field(None, alias="newValue")
    budget_total: Decimal | None = Field(None, alias="budgetTotal")
    budget_items: list[dict] = Field(default_factory=list, alias="budgetItems")
    confidence: float | None = None
    # 追问续写：原始文本 + 已解析条目（多笔场景）
    raw_text: str | None = Field(None, alias="rawText")
    items: list[dict] = Field(default_factory=list)

    def merged(self, patch: "SlotSet") -> "SlotSet":
        """把新槽位合并到旧槽位；只覆盖显式提供的字段。"""
        base = self.model_dump(exclude_unset=True)
        base.update(patch.model_dump(exclude_unset=True))
        return SlotSet.model_validate(base)


class IntentResult(BaseModel):
    """意图 LLM 的结构化输出（function_calling）"""

    intent: Intent
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    slots: SlotSet = Field(default_factory=SlotSet)


class AgentRunIn(BaseModel):
    """POST /api/agent/run 请求体"""

    model_config = ConfigDict(populate_by_name=True)

    session_id: str | None = Field(None, alias="sessionId")
    run_id: str | None = Field(None, alias="runId")
    message: str = Field(..., min_length=1, max_length=500)
    client_msg_id: str | None = Field(None, alias="clientMsgId", max_length=64)
    channel: Literal["web", "wechat_mp", "h5"] = "web"
    ledger_id: int | None = Field(None, alias="ledgerId", ge=0)


class ConfirmIn(BaseModel):
    token: str = Field(..., min_length=8, max_length=128)
    # 确认卡改过的金额覆盖（[{index, amount}]），确认时回写到定稿 payload
    overrides: list[dict] = Field(default_factory=list)


class UndoIn(BaseModel):
    token: str = Field(..., alias="undoToken", min_length=8, max_length=128)

    model_config = ConfigDict(populate_by_name=True)


@dataclass
class RunContext:
    """一次 run 的服务端上下文；工具只能从这里拿身份与账本。"""

    db: AsyncSession
    user_id: int
    run_id: str
    session_id: str | None
    channel: str
    scope: LedgerScope
    today: DateType
    idempotency_key: str
    seq: int = 0
    steps: int = 0
    tool_calls: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def ledger_id(self) -> int | None:
        return self.scope.ledger_id

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def can_call_tool(self) -> bool:
        from config.settings import AGENT_MAX_TOOL_CALLS

        return self.tool_calls < AGENT_MAX_TOOL_CALLS