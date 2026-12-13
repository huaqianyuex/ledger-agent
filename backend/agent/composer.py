"""回答组装 —— 数字白名单是最后一道防幻觉闸。

写操作回执走确定性模板（不调 LLM）；查询/分析才让模型组织话术，并在输出后
校验「文本里的每个数字都能在本轮工具结果里找到」，否则重生成一次、仍失败
就退化为模板句。
"""

from __future__ import annotations

import json
import logging
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from ai.llm import get_chat_llm
from ai.retry import with_retry

logger = logging.getLogger(__name__)

_RE_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")

_SYSTEM = (
    "你是个人记账助手。只能引用用户消息与「本轮工具结果」中的数字与事实，"
    "禁止编造金额、比例、排名或余额；数据里没有的就直说没有。"
    "回答用中文，简洁口语化，150 字以内。"
)


def _variants(value: Decimal | int | float | str) -> set[str]:
    out: set[str] = set()
    try:
        dec = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, TypeError, ValueError):
        return out
    out.add(str(value))
    out.add(format(dec, "f"))
    out.add(f"{dec:.2f}")
    if dec == dec.to_integral_value():
        out.add(str(int(dec)))
    out.add(format(abs(dec), "f"))
    if abs(dec) == abs(dec).to_integral_value():
        out.add(str(int(abs(dec))))
    return out


def collect_numbers(value: Any, out: set[str] | None = None, _depth: int = 0) -> set[str]:
    if out is None:
        out = set()
    if _depth > 8:
        return out
    if isinstance(value, bool) or value is None:
        return out
    if isinstance(value, (int, float, Decimal)):
        out |= _variants(value)
        return out
    if isinstance(value, str):
        stripped = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+(?:\.\d+)?", stripped):
            out |= _variants(stripped)
        return out
    if isinstance(value, dict):
        for v in value.values():
            collect_numbers(v, out, _depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        for v in value:
            collect_numbers(v, out, _depth + 1)
    return out


def validate_numbers(text: str, facts: Any, extra: set[str] | None = None) -> bool:
    allowed = collect_numbers(facts)
    if extra:
        allowed |= {str(x) for x in extra}
    for raw in _RE_NUMBER.findall(text or ""):
        token = raw.replace(",", "")
        candidates = _variants(token)
        if not (candidates & allowed):
            return False
    return True


def record_receipt(created: list[dict], duplicates: list[dict] | None = None) -> str:
    if duplicates:
        first = duplicates[0]
        return (
            f"这条我已经记过啦（#{first.get('id')} · ¥{first.get('amount')}），没有重复记账。"
        )
    if not created:
        return "没有写入任何记录。"
    lines = []
    for item in created:
        lines.append(
            f"¥{item.get('amount')} · {item.get('categoryName') or '未分类'} · "
            f"{item.get('date')}（#{item.get('id')}）"
        )
    if len(lines) == 1:
        return f"已记 {lines[0]}。5 分钟内回复「撤销」可撤回。"
    return "已记 %d 笔：%s。5 分钟内回复「撤销」可撤回。" % (len(lines), "；".join(lines))


def template_answer(facts: Any) -> str:
    data = facts or {}
    if isinstance(data, dict):
        if "totalExpense" in data or "totalIncome" in data:
            return (
                f"本月收入 {data.get('totalIncome')} 元，支出 {data.get('totalExpense')} 元，"
                f"结余 {data.get('net')} 元。"
            )
        if "income" in data and "expense" in data:
            return (
                f"{data.get('year')} 年 {data.get('month')} 月收入 {data.get('income')} 元，"
                f"支出 {data.get('expense')} 元，结余 {data.get('net')} 元。"
            )
        if "matchedCount" in data:
            return (
                f"共 {data.get('matchedCount')} 笔，合计 {data.get('totalAmount')} 元。"
            )
        if "items" in data and isinstance(data.get("items"), list):
            items = data["items"][:5]
            body = "；".join(
                f"{i.get('name') or i.get('categoryName')} {i.get('amount')} 元"
                for i in items
                if isinstance(i, dict)
            )
            return f"分类支出：{body}。" if body else "没有可展示的分类数据。"
        if "spent" in data and "total" in data:
            return (
                f"本月预算 {data.get('total')} 元，已花 {data.get('spent')} 元，"
                f"剩余 {data.get('remaining')} 元。"
            )
    return "我已经查到结果，但暂时无法组织成一句话，请到账单页查看明细。"


def knowledge_answer(snippets: list[dict] | None) -> str:
    """知识检索结果 —— 只整理检索片段，原文随用户可见；其中的数字不当账本事实。"""
    snippets = snippets or []
    if not snippets:
        return "知识库里没查到相关内容，可以到知识库管理页录入后再问。"
    lines = []
    for index, snippet in enumerate(snippets[:3], 1):
        title = snippet.get("title") or "（无标题）"
        text = (snippet.get("text") or "")[:200]
        lines.append(f"[{index}] {title}\n{text}")
    return "知识检索结果：\n" + "\n".join(lines)


async def compose_answer(
    message: str,
    facts: Any,
    *,
    extra_numbers: set[str] | None = None,
) -> str:
    """让模型基于 facts 组织话术；数字校验不过则回退模板。"""
    if facts in (None, {}, []):
        return template_answer(facts)

    payload = json.dumps(facts, ensure_ascii=False, default=str)[:4000]
    messages = [
        SystemMessage(content=_SYSTEM),
        HumanMessage(content=f"用户问题：{message}\n\n本轮工具结果（唯一事实来源）：\n{payload}"),
    ]
    try:
        llm = get_chat_llm()
        content = await with_retry(lambda: llm.ainvoke(messages))
        text = (content.content or "").strip()
        if text and validate_numbers(text, facts, extra_numbers):
            return text

        retry_messages = [
            SystemMessage(
                content=_SYSTEM
                + " 上一次回答出现了工具结果里没有的数字。只允许使用给定数字，重新回答。"
            ),
            HumanMessage(content=f"用户问题：{message}\n\n工具结果：\n{payload}"),
        ]
        content = await with_retry(lambda: llm.ainvoke(retry_messages))
        text = (content.content or "").strip()
        if text and validate_numbers(text, facts, extra_numbers):
            return text
    except Exception:
        logger.exception("agent composer failed, fallback template")

    return template_answer(facts)