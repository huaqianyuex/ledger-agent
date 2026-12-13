"""回答组装：数字白名单、回执模板、预算模板。"""

from decimal import Decimal

from agent.composer import record_receipt, template_answer, validate_numbers


def test_numbers_from_facts_allowed():
    facts = {"matchedCount": 18, "totalAmount": "620.00"}
    assert validate_numbers("本月 18 笔，共 620.00 元。", facts)


def test_invented_number_rejected():
    facts = {"matchedCount": 18, "totalAmount": "620.00"}
    assert not validate_numbers("本月 18 笔，共 620.00 元，比上月少 30 元。", facts)


def test_negative_and_abs_variants():
    facts = {"remaining": Decimal("-200.00")}
    assert validate_numbers("已超支 200.00 元。", facts)


def test_dates_are_whitelisted_by_caller():
    facts = {"totalAmount": "35.00"}
    assert validate_numbers("12 月 10 日记了 35.00 元。", facts, {"12", "10"})


def test_record_receipt_contains_id_and_amount():
    text = record_receipt(
        [{"id": 1234, "amount": "35.00", "categoryName": "餐饮", "date": "2026-12-10"}]
    )
    assert "#1234" in text and "35.00" in text and "撤销" in text


def test_duplicate_receipt_does_not_claim_new_write():
    text = record_receipt([], [{"id": 9, "amount": "35.00"}])
    assert "记过" in text and "没有重复记账" in text


def test_budget_template_uses_facts():
    text = template_answer(
        {"total": "3000.00", "spent": "1200.00", "remaining": "1800.00"}
    )
    assert "3000.00" in text and "1800.00" in text