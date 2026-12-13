"""策略引擎边界：200/2000 阈值、批量、置信度、改删与预算下调。"""

from datetime import date, timedelta
from decimal import Decimal

from agent.policy import AUTO, CLARIFY, CONFIRM, decide
from agent.schemas import Intent, RiskLevel

TODAY = date(2026, 12, 10)


def item(amount: str, day: date | None = None) -> dict:
    return {"amount": Decimal(amount), "date": day or TODAY}


def test_small_amount_auto():
    assert decide(Intent.RECORD, [item("199")], confidence=0.9, today=TODAY).action == AUTO
    assert decide(Intent.RECORD, [item("200")], confidence=0.9, today=TODAY).action == AUTO


def test_above_auto_threshold_confirms():
    d = decide(Intent.RECORD, [item("201")], confidence=0.9, today=TODAY)
    assert d.action == CONFIRM and d.risk == RiskLevel.AMOUNT
    assert not d.second_check


def test_hard_threshold_second_check():
    d = decide(Intent.RECORD, [item("2001")], confidence=0.9, today=TODAY)
    assert d.action == CONFIRM and d.risk == RiskLevel.AMOUNT_HARD and d.second_check


def test_exactly_hard_threshold_is_normal_amount():
    d = decide(Intent.RECORD, [item("2000")], confidence=0.9, today=TODAY)
    assert d.risk == RiskLevel.AMOUNT


def test_batch_confirms_before_amount():
    items = [item("100") for _ in range(3)]
    assert decide(Intent.RECORD, items, confidence=0.9, today=TODAY).action == AUTO
    items.append(item("100"))
    d = decide(Intent.RECORD, items, confidence=0.9, today=TODAY)
    assert d.action == CONFIRM and d.risk == RiskLevel.BATCH


def test_confidence_bounds():
    assert decide(Intent.RECORD, [item("35")], confidence=0.49, today=TODAY).action == CLARIFY
    assert decide(Intent.RECORD, [item("35")], confidence=0.5, today=TODAY).action == CONFIRM
    assert decide(Intent.RECORD, [item("35")], confidence=0.79, today=TODAY).action == CONFIRM
    assert decide(Intent.RECORD, [item("35")], confidence=0.8, today=TODAY).action == AUTO


def test_backdate_confirms():
    d = decide(
        Intent.RECORD,
        [item("35", TODAY - timedelta(days=1))],
        confidence=0.95,
        today=TODAY,
    )
    assert d.action == CONFIRM and d.risk == RiskLevel.BACKDATE


def test_update_and_delete_always_confirm():
    assert decide(Intent.AMEND, [], today=TODAY).risk == RiskLevel.HISTORY
    assert decide(Intent.DELETE, [], today=TODAY).risk == RiskLevel.HISTORY


def test_budget_down_confirms():
    d = decide(
        Intent.BUDGET_SET,
        [],
        today=TODAY,
        budget_total=Decimal("1000"),
        budget_spent=Decimal("1200"),
    )
    assert d.action == CONFIRM and d.risk == RiskLevel.BUDGET_DOWN


def test_budget_up_auto():
    d = decide(
        Intent.BUDGET_SET,
        [],
        today=TODAY,
        budget_total=Decimal("3000"),
        budget_spent=Decimal("1200"),
    )
    assert d.action == AUTO