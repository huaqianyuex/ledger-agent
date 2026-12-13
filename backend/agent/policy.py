"""策略引擎 —— 把「自动 / 确认 / 追问」收成一个纯函数，便于边界单测。

顺序不可交换（先硬后软）：大额 → 批量 → 金额 → 低置信 → 回溯日期。
写操作（改/删）不走自动路径，永远人工确认。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from agent.schemas import Intent, RiskLevel
from config.settings import (
    AGENT_AUTO_CONFIRM_AMOUNT,
    AGENT_CLARIFY_CONFIDENCE,
    AGENT_CONFIRM_BATCH,
    AGENT_HARD_CONFIRM_AMOUNT,
    AGENT_REJECT_CONFIDENCE,
)

AUTO = "auto"
CONFIRM = "confirm"
CLARIFY = "clarify"


@dataclass
class Decision:
    action: str
    risk: RiskLevel | None = None
    reasons: list[str] = field(default_factory=list)
    second_check: bool = False

    @property
    def needs_confirm(self) -> bool:
        return self.action == CONFIRM

    @property
    def needs_clarify(self) -> bool:
        return self.action == CLARIFY


def _amount_of(item: Any) -> Decimal:
    raw = item.get("amount") if isinstance(item, dict) else getattr(item, "amount", None)
    if isinstance(raw, Decimal):
        return raw
    try:
        return Decimal(str(raw or "0"))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _date_of(item: Any) -> date | None:
    value = item.get("date") if isinstance(item, dict) else getattr(item, "date", None)
    return value if isinstance(value, date) else None


def decide(
    intent: Intent | str,
    items: Iterable[Any] = (),
    *,
    confidence: float = 1.0,
    today: date,
    budget_total: Decimal | None = None,
    budget_spent: Decimal | None = None,
) -> Decision:
    intent = Intent(intent) if not isinstance(intent, Intent) else intent
    items = list(items)

    # 1) 改/删：一律确认
    if intent in (Intent.AMEND, Intent.DELETE):
        return Decision(CONFIRM, RiskLevel.HISTORY, ["修改/删除历史记录需要确认"])

    # 2) 预算下调到低于已花金额
    if intent == Intent.BUDGET_SET and budget_total is not None and budget_spent is not None:
        if budget_total < budget_spent:
            return Decision(
                CONFIRM,
                RiskLevel.BUDGET_DOWN,
                [f"本月已花 {budget_spent:.2f}，预算调到 {budget_total:.2f} 会立即超支"],
            )

    amounts = [_amount_of(i) for i in items]
    max_amount = max(amounts) if amounts else Decimal("0")

    # 3) 硬阈值（>2000）
    if max_amount > AGENT_HARD_CONFIRM_AMOUNT:
        return Decision(
            CONFIRM,
            RiskLevel.AMOUNT_HARD,
            [f"金额 {max_amount:.2f} 超过 {AGENT_HARD_CONFIRM_AMOUNT:.0f}，请二次确认"],
            second_check=True,
        )

    # 4) 批量
    if len(items) > AGENT_CONFIRM_BATCH:
        return Decision(
            CONFIRM,
            RiskLevel.BATCH,
            [f"一次识别到 {len(items)} 笔，超过 {AGENT_CONFIRM_BATCH} 笔，请确认"],
        )

    # 5) 普通大额（>200）
    if max_amount > AGENT_AUTO_CONFIRM_AMOUNT:
        return Decision(
            CONFIRM,
            RiskLevel.AMOUNT,
            [f"金额 {max_amount:.2f} 超过自动入账上限 {AGENT_AUTO_CONFIRM_AMOUNT:.0f}"],
        )

    # 6) 极低置信：不写，追问
    if confidence < AGENT_REJECT_CONFIDENCE:
        return Decision(
            CLARIFY,
            RiskLevel.CONFIDENCE,
            [f"解析置信度 {confidence:.2f} 过低，需要补充信息"],
        )

    # 7) 低置信：确认卡
    if confidence < AGENT_CLARIFY_CONFIDENCE:
        return Decision(
            CONFIRM,
            RiskLevel.CONFIDENCE,
            [f"解析置信度 {confidence:.2f}，请核对金额与分类"],
        )

    # 8) 回溯日期
    if any(d is not None and d != today for d in (_date_of(i) for i in items)):
        return Decision(CONFIRM, RiskLevel.BACKDATE, ["记账日期不是今天，请确认"])

    return Decision(AUTO)