"""统计查询工具 —— 只返回服务端算好的聚合，禁止 LLM 自己加减。"""

from __future__ import annotations

from calendar import monthrange
from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from agent.registry import tool
from agent.schemas import RunContext, ToolResult
from agent.tools.schemas import CategoryBreakdownIn, MonthlySummaryIn
from models.record import Record
from services import statistics as statistics_service


def _money(value) -> str:
    return f"{Decimal(str(value or 0)):.2f}"


def _month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _scope_conditions(ctx: RunContext, start: date, end: date) -> list:
    conditions = [Record.status == 1, Record.date >= start, Record.date <= end]
    if ctx.ledger_id is None:
        conditions.extend([Record.ledger_id.is_(None), Record.user_id == ctx.user_id])
    else:
        conditions.append(Record.ledger_id == ctx.ledger_id)
    return conditions


@tool("stats.monthly_summary", MonthlySummaryIn, write=False, timeout_ms=4000)
async def monthly_summary(ctx: RunContext, args: MonthlySummaryIn) -> ToolResult:
    data = await statistics_service.monthly_summary(
        ctx.db, ctx.user_id, args.year, args.month, ledger_id=ctx.ledger_id
    )
    income = Decimal(str(data.get("totalIncome") or 0))
    expense = Decimal(str(data.get("totalExpense") or 0))

    start, end = _month_range(args.year, args.month)
    count = (
        await ctx.db.execute(
            select(func.count(Record.id)).where(*_scope_conditions(ctx, start, end))
        )
    ).scalar_one()

    return ToolResult.success(
        {
            "year": args.year,
            "month": args.month,
            "income": _money(income),
            "expense": _money(expense),
            "net": _money(income - expense),
            "recordCount": int(count),
            "savingsRate": data.get("savingsRate"),
            "expenseMomPct": data.get("expenseMomPct"),
            "expenseYoyPct": data.get("expenseYoyPct"),
        },
        as_of=ctx.today.isoformat(),
    )


@tool("stats.category_breakdown", CategoryBreakdownIn, write=False, timeout_ms=4000)
async def category_breakdown(ctx: RunContext, args: CategoryBreakdownIn) -> ToolResult:
    rows = await statistics_service.category_breakdown(
        ctx.db, ctx.user_id, args.year, args.month, args.type, ledger_id=ctx.ledger_id
    )
    items = [
        {
            "categoryId": row.get("categoryId"),
            "name": row.get("categoryName"),
            "amount": _money(row.get("amount")),
            "percentage": row.get("percentage", 0.0),
        }
        for row in rows[: args.top_n]
    ]
    total = sum((Decimal(str(row.get("amount") or 0)) for row in rows), Decimal("0"))
    return ToolResult.success(
        {
            "year": args.year,
            "month": args.month,
            "type": args.type,
            "items": items,
            "total": _money(total),
        },
        as_of=ctx.today.isoformat(),
    )