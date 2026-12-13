"""解析类工具：口语 → 结构化候选、分类名 → 分类/候选。

两个工具都不写库。``parse`` 内部会调一次 LLM，但只产出候选；写不写由
编排器 + 策略引擎决定。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, case, or_, select

from agent.registry import tool
from agent.schemas import RunContext, ToolResult
from agent.tools.schemas import ParseIn, ResolveCategoryIn
from ai.bookkeeping_chain import parse_bookkeeping
from ai.category_alias import resolve_with_candidates
from ai.security import sanitize_for_prompt
from models.category import Category

_INTENT_MAP = {
    "bookkeeping": "record",
    "query": "query",
    "amend": "amend",
    "delete": "delete",
    "chitchat": "chitchat",
}


def _as_of() -> str:
    return datetime.now().isoformat(timespec="seconds")


async def load_visible_categories(db, user_id: int, ledger_id: int | None) -> list:
    """当前账本可用分类，用户自定义排在系统分类之前（精确匹配优先命中）。"""
    conditions = [Category.status == 1]
    if ledger_id is None:
        conditions.extend(
            [
                Category.ledger_id.is_(None),
                or_(Category.user_id.is_(None), Category.user_id == user_id),
            ]
        )
    else:
        conditions.append(
            or_(
                and_(Category.ledger_id.is_(None), Category.user_id.is_(None)),
                Category.ledger_id == ledger_id,
            )
        )
    order = (
        case((Category.user_id == user_id, 0), else_=1),
        Category.sort_order,
        Category.id,
    )
    result = await db.execute(select(Category).where(*conditions).order_by(*order))
    return list(result.scalars().all())


@tool("bookkeeping.parse", ParseIn, write=False, timeout_ms=15000)
async def parse_message(ctx: RunContext, args: ParseIn) -> ToolResult:
    categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
    parsed = await parse_bookkeeping(
        sanitize_for_prompt(args.message),
        ctx.today.isoformat(),
        [c.name for c in categories],
        user_id=ctx.user_id,
    )
    items = []
    for item in parsed.items:
        items.append(
            {
                "amount": None if item.amount is None else f"{item.amount:.2f}",
                "amountRaw": item.amount_raw,
                "type": item.type,
                "categoryName": item.category_name,
                "dateExpr": item.date_expr,
                "date": item.date,
                "remark": item.remark,
                "confidence": float(item.confidence or 0.0),
                "isExpenseRelated": bool(item.is_expense_related),
            }
        )
    intent = _INTENT_MAP.get(parsed.intent, parsed.intent)
    warnings = []
    if intent == "record" and any(i["amount"] is None for i in items):
        warnings.append({"code": "AMOUNT_MISSING", "message": "有一笔金额未识别"})
    return ToolResult.success(
        {"intent": intent, "items": items},
        warnings=warnings,
        as_of=_as_of(),
        source="llm",
    )


@tool("category.resolve", ResolveCategoryIn, write=False, timeout_ms=2000)
async def resolve_category_tool(ctx: RunContext, args: ResolveCategoryIn) -> ToolResult:
    categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
    match = resolve_with_candidates(args.name, categories)
    category = match.category
    data = {
        "categoryId": getattr(category, "id", None),
        "name": getattr(category, "name", None),
        "type": getattr(category, "type", None),
        "matchedBy": match.matched_by,
        "candidates": [
            {"id": getattr(c, "id", None), "name": getattr(c, "name", None)}
            for c in list(match.candidates)[:3]
        ],
    }
    return ToolResult.success(data, as_of=_as_of())