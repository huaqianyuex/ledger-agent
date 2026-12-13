"""槽位抽取：相对时间、关键词/分类、缺失判定。"""

from datetime import date
from decimal import Decimal

from agent.schemas import Intent, SlotSet
from agent.slots import (
    clarify_text,
    extract_amount,
    extract_period,
    extract_query_slots,
    find_keyword,
    missing_slots,
)

TODAY = date(2026, 12, 10)


class Cat:
    def __init__(self, cid: int, name: str):
        self.id = cid
        self.name = name


CATS = [Cat(1, "餐饮"), Cat(2, "交通"), Cat(3, "其他")]


def test_default_period_is_current_month():
    assert extract_period("花了多少", TODAY) == (date(2026, 12, 1), date(2026, 12, 31))


def test_yesterday_is_single_day():
    assert extract_period("昨天花了多少", TODAY) == (date(2026, 12, 9), date(2026, 12, 9))


def test_last_month():
    assert extract_period("上个月花了多少", TODAY) == (date(2026, 11, 1), date(2026, 11, 30))


def test_explicit_year_month():
    assert extract_period("2026-11 的支出", TODAY) == (date(2026, 11, 1), date(2026, 11, 30))


def test_month_word():
    assert extract_period("3月支出", TODAY) == (date(2026, 3, 1), date(2026, 3, 31))


def test_keyword_uses_alias_not_category():
    assert find_keyword("这个月外卖花了多少", CATS) == ("外卖", None)


def test_category_name_filters_by_id_only():
    assert find_keyword("餐饮花了多少", CATS) == (None, 1)


def test_extract_amount_from_budget_and_amend():
    assert extract_amount("预算3000") == Decimal("3000")
    assert extract_amount("把刚才那笔改成38") == Decimal("38")
    assert extract_amount("午饭35块") == Decimal("35")


def test_missing_slots():
    assert missing_slots(Intent.RECORD, SlotSet()) == ["amount"]
    assert missing_slots(Intent.RECORD, SlotSet(amount=Decimal("35"))) == []
    assert missing_slots(Intent.BUDGET_SET, SlotSet()) == ["budget_total"]
    assert missing_slots(Intent.DELETE, SlotSet()) == ["record"]
    assert missing_slots(Intent.AMEND, SlotSet(record_id=1)) == ["field", "new_value"]


def test_clarify_text_is_actionable():
    assert "多少钱" in clarify_text(Intent.RECORD, ["amount"])
    assert "预算" in clarify_text(Intent.BUDGET_SET, ["budget_total"])


def test_query_slots_type_and_keyword():
    slots = extract_query_slots("这个月外卖花了多少", TODAY, CATS)
    assert slots.type == 0
    assert slots.keyword == "外卖"
    assert slots.period_start == date(2026, 12, 1)