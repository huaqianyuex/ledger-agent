"""分析、知识检索与画像工具（P1）。

- ``insight.explain``：服务端先算好 facts，再让模型只做解读（数字白名单兜底）；
- ``knowledge.search``：FAQ / RAG 检索，带来源；其中的数字**不得**当作用户账本事实；
- ``profile.get``：财务画像只读快照，标注是否过期。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from agent.composer import compose_answer
from agent.registry import tool
from agent.schemas import RunContext, ToolResult
from agent.tools.schemas import InsightExplainIn, KnowledgeSearchIn, ProfileGetIn
from ai.faq_retriever import search_faq_detailed
from rag import retriever as rag_retriever
from services import profile as profile_service
from services import statistics as statistics_service

_PROFILE_STALE_DAYS = 7


@tool("insight.explain", InsightExplainIn, write=False, timeout_ms=15000)
async def explain(ctx: RunContext, args: InsightExplainIn) -> ToolResult:
    data = await statistics_service.monthly_summary(
        ctx.db, ctx.user_id, args.year, args.month, ledger_id=ctx.ledger_id
    )
    income = data.get("totalIncome") or 0
    expense = data.get("totalExpense") or 0
    facts = {
        "year": args.year,
        "month": args.month,
        "income": f"{income:.2f}" if isinstance(income, (int, float)) else str(income),
        "expense": f"{expense:.2f}" if isinstance(expense, (int, float)) else str(expense),
        "net": f"{(income - expense):.2f}" if isinstance(income, (int, float)) and isinstance(expense, (int, float)) else None,
        "recordCount": data.get("recordCount"),
        "expenseMomPct": data.get("expenseMomPct"),
        "expenseYoyPct": data.get("expenseYoyPct"),
    }
    narrative = await compose_answer(
        args.question or f"{args.year} 年 {args.month} 月消费分析",
        facts,
        extra_numbers={str(args.year), str(args.month)},
    )
    return ToolResult.success({"facts": facts, "narrative": narrative}, as_of=ctx.today.isoformat())


@tool("knowledge.search", KnowledgeSearchIn, write=False, timeout_ms=5000)
async def search(ctx: RunContext, args: KnowledgeSearchIn) -> ToolResult:
    results, mode = await rag_retriever.search_knowledge(ctx.db, args.query, top_k=args.topK)
    snippets = [
        {
            "text": r.get("content") or "",
            "sourceId": r.get("entry_id"),
            "title": r.get("title"),
            "score": r.get("score", 0.0),
        }
        for r in (results or [])
    ]
    if not snippets:
        faq_results, faq_mode = await search_faq_detailed(args.query, top_k=args.topK)
        mode = faq_mode or "faq"
        snippets = [
            {
                "text": f"{r.get('question') or ''}：{r.get('answer') or ''}",
                "sourceId": f"faq:{r.get('id')}",
                "title": r.get("question"),
                "score": r.get("score", 0.0),
            }
            for r in (faq_results or [])
        ]
    return ToolResult.success({"snippets": snippets[: args.topK], "mode": mode}, as_of=ctx.today.isoformat())


@tool("profile.get", ProfileGetIn, write=False, timeout_ms=3000)
async def get_profile(ctx: RunContext, args: ProfileGetIn) -> ToolResult:
    data = await profile_service.get_profile_view(ctx.db, ctx.user_id)
    profile = data.get("profile")
    stale = True
    if profile:
        generated = profile.get("generated_at") or profile.get("generateTime")
        if isinstance(generated, str):
            try:
                generated = datetime.fromisoformat(generated)
            except ValueError:
                generated = None
        stale = generated is None or (datetime.now() - generated) > timedelta(days=_PROFILE_STALE_DAYS)
    return ToolResult.success(
        {"profile": profile, "eligibility": data.get("eligibility"), "stale": stale},
        as_of=ctx.today.isoformat(),
    )