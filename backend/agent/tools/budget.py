"""预算工具 —— 复用 services/budget.py，不自己算执行率。

``total_amount=0`` 合法（仅分类预算），因此校验是
「total≥0 且（total>0 或 items 非空）」，不是 total>0。
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from agent.registry import tool
from agent.schemas import RunContext, ToolErrorCode, ToolResult
from agent.tools.bookkeeping import load_visible_categories
from agent.tools.schemas import BudgetStatusIn, BudgetUpsertIn
from schemas.budget import BudgetItemIn as SchemaBudgetItemIn
from schemas.budget import BudgetUpsertIn as SchemaBudgetUpsertIn
from services import budget as budget_service


def _money(value) -> str:
    return f"{Decimal(str(value or 0)):.2f}"


def _normalize(view: dict) -> dict:
    return {
        "year": view.get("year"),
        "month": view.get("month"),
        "total": _money(view.get("totalAmount")),
        "spent": _money(view.get("totalSpent")),
        "remaining": _money(view.get("totalRemaining")),
        "ratio": view.get("totalRatio", 0.0),
        "level": view.get("totalLevel", 0),
        "items": [
            {
                "categoryId": item.get("categoryId"),
                "name": item.get("categoryName"),
                "amount": _money(item.get("amount")),
                "spent": _money(item.get("spent")),
                "remaining": _money(item.get("remaining")),
                "ratio": item.get("ratio", 0.0),
                "level": item.get("level", 0),
            }
            for item in view.get("items", [])
        ],
    }


@tool("budget.get_status", BudgetStatusIn, write=False, timeout_ms=3000)
async def get_status(ctx: RunContext, args: BudgetStatusIn) -> ToolResult:
    year = args.year or ctx.today.year
    month = args.month or ctx.today.month
    view = await budget_service.get_budget_view(
        ctx.db, ctx.user_id, year, month, ledger_id=ctx.ledger_id
    )
    return ToolResult.success(
        None if view is None else _normalize(view),
        as_of=ctx.today.isoformat(),
        configured=view is not None,
    )


@tool("budget.upsert_monthly", BudgetUpsertIn, write=True, timeout_ms=5000)
async def upsert_monthly(ctx: RunContext, args: BudgetUpsertIn) -> ToolResult:
    try:
        total = Decimal(args.total_amount)
    except (InvalidOperation, TypeError, ValueError):
        return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "预算金额格式不正确")

    items = []
    if args.items:
        categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
        by_id = {c.id: c for c in categories}
        seen: set[int] = set()
        for item in args.items:
            category = by_id.get(item.category_id)
            if category is None:
                return ToolResult.failure(
                    ToolErrorCode.INVALID_ARGUMENT, "分类不存在或不可用"
                )
            if category.type != 0:
                return ToolResult.failure(
                    ToolErrorCode.INVALID_ARGUMENT, "预算明细只能使用支出分类"
                )
            if item.category_id in seen:
                return ToolResult.failure(
                    ToolErrorCode.INVALID_ARGUMENT, "分类限额中存在重复分类"
                )
            seen.add(item.category_id)
            items.append(
                SchemaBudgetItemIn(category_id=item.category_id, amount=Decimal(item.amount))
            )

    view = await budget_service.upsert_budget(
        ctx.db,
        ctx.user_id,
        SchemaBudgetUpsertIn(
            year=args.year,
            month=args.month,
            total_amount=total,
            note=args.note,
            items=items,
        ),
        ledger_id=ctx.ledger_id,
    )
    return ToolResult.success(_normalize(view), as_of=ctx.today.isoformat())