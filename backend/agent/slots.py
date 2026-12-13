"""槽位抽取、合并与追问文案 —— 不猜缺失字段，能枚举就给选项。

这里只做规则级抽取：相对时间、金额、关键词、类型。真正的语义解析仍由
``bookkeeping.parse`` 负责；查询类不调用 LLM，避免多一次计费与不确定性。
"""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from agent.schemas import Intent, SlotSet
from ai.category_alias import ALIAS

_RE_NUMBER = re.compile(r"(\d{1,7}(?:\.\d{1,2})?)")
_RE_AMOUNT_WITH_UNIT = re.compile(r"(\d{1,7}(?:\.\d{1,2})?)\s*(?:元|块|块钱|rmb|RMB|¥|￥)")
_RE_BUDGET = re.compile(r"(?:预算|设为|定为|设成|改成|调整到)\D{0,8}(\d{1,7}(?:\.\d{1,2})?)")
_RE_AMEND = re.compile(r"(?:改成|改为|更正为|修正为|变成)\s*(\d{1,7}(?:\.\d{1,2})?)")
_RE_YM = re.compile(r"(\d{4})\s*[-年/]\s*(\d{1,2})\s*月?")
_RE_MONTH = re.compile(r"(?<!\d)(\d{1,2})\s*月")


def _dec(raw: str | None) -> Decimal | None:
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        return None
    return value if value > 0 else None


def extract_amount(text: str) -> Decimal | None:
    """从「预算 3000」「改成 600」这类短句里抓金额；跳过月份数字。"""
    for pattern in (_RE_BUDGET, _RE_AMEND, _RE_AMOUNT_WITH_UNIT):
        m = pattern.search(text)
        if m:
            return _dec(m.group(1))
    # 兜底：纯数字且后面不是「月/号/日」
    for m in _RE_NUMBER.finditer(text):
        tail = text[m.end():m.end() + 1]
        if tail not in ("月", "号", "日"):
            return _dec(m.group(1))
    return None


def extract_amend_value(text: str) -> str | None:
    m = _RE_AMEND.search(text)
    return m.group(1) if m else None


def _month_bounds(day: date) -> tuple[date, date]:
    start = day.replace(day=1)
    end = day.replace(day=monthrange(day.year, day.month)[1])
    return start, end


def _week_bounds(day: date) -> tuple[date, date]:
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)


def extract_period(text: str, today: date) -> tuple[date, date]:
    """相对时间 → [start, end]（含端点）；缺省本月。"""
    if "前天" in text:
        d = today - timedelta(days=2)
        return d, d
    if "昨天" in text:
        d = today - timedelta(days=1)
        return d, d
    if "今天" in text or "今日" in text:
        return today, today
    if "上周" in text:
        start, end = _week_bounds(today - timedelta(days=7))
        return start, end
    if "本周" in text or "这周" in text or "这星期" in text:
        return _week_bounds(today)
    if "上个月" in text or "上月" in text:
        first = today.replace(day=1)
        last_month_end = first - timedelta(days=1)
        return _month_bounds(last_month_end)
    if "去年" in text:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if "今年" in text:
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if "本月" in text or "这个月" in text or "这月" in text:
        return _month_bounds(today)

    m = _RE_YM.search(text)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            return _month_bounds(date(year, month, 1))

    m = _RE_MONTH.search(text)
    if m:
        month = int(m.group(1))
        if 1 <= month <= 12:
            return _month_bounds(date(today.year, month, 1))

    return _month_bounds(today)


def find_keyword(text: str, categories: list) -> tuple[str | None, int | None]:
    """在消息里找分类名或口语别名；返回 (keyword, category_id)。

    分类名命中优先（可精确过滤 category_id）；否则用别名原文做备注关键词，
    例如「外卖」不会被硬映射成「餐饮」——两者口径不同，回答里必须说明。
    """
    best_name, best_id = None, None
    for cat in categories:
        name = (getattr(cat, "name", "") or "").strip()
        if len(name) >= 2 and name in text and (best_name is None or len(name) > len(best_name)):
            best_name, best_id = name, getattr(cat, "id", None)

    best_alias = None
    for alias in ALIAS:
        if len(alias) >= 2 and alias in text and (best_alias is None or len(alias) > len(best_alias)):
            best_alias = alias
    if best_alias and (best_name is None or len(best_alias) > len(best_name)):
        return best_alias, None
    if best_name is not None:
        # 命中分类名时只用 category_id 过滤；再叠加备注关键词会过度收窄
        return None, best_id
    return None, None


def extract_query_slots(text: str, today: date, categories: list) -> SlotSet:
    start, end = extract_period(text, today)
    type_ = 1 if any(w in text for w in ("收入", "工资", "进账", "报销", "奖金")) else 0
    keyword, category_id = find_keyword(text, categories)
    return SlotSet(
        periodStart=start,
        periodEnd=end,
        type=type_,
        keyword=keyword,
        categoryId=category_id,
    )


def missing_slots(intent: Intent | str, slots: SlotSet) -> list[str]:
    intent = Intent(intent) if not isinstance(intent, Intent) else intent
    if intent == Intent.RECORD:
        return [] if slots.items or slots.amount is not None else ["amount"]
    if intent in (Intent.BUDGET_SET, Intent.ALERT_SET):
        return [] if slots.budget_total is not None else ["budget_total"]
    if intent == Intent.AMEND:
        missing = []
        if slots.record_id is None:
            missing.append("record")
        if slots.field is None:
            missing.append("field")
        if slots.new_value is None:
            missing.append("new_value")
        return missing
    if intent == Intent.DELETE:
        return [] if slots.record_id is not None else ["record"]
    return []


def clarify_text(intent: Intent | str, missing: list[str]) -> str:
    intent = Intent(intent) if not isinstance(intent, Intent) else intent
    if intent == Intent.RECORD or "amount" in missing:
        return "这笔记多少钱？比如「午饭 35 块」。"
    if intent in (Intent.BUDGET_SET, Intent.ALERT_SET) or "budget_total" in missing:
        return "你想设多少预算？比如 3000。"
    if intent == Intent.AMEND:
        return "要改哪一笔？改成多少？可以说「把刚才那笔改成 38」。"
    if intent == Intent.DELETE:
        return "要删哪一笔？可以说「删掉刚才那笔」或「删掉昨天那笔」。"
    return "能再说具体一点吗？"