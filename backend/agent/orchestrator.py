"""Agent 编排器 —— 意图 → 槽位 → 计划 → 工具 → 校验 → 确认 → 回执。

写路径只走固定计划；查询类按槽位确定性选择工具。所有账本数字都来自
工具返回值，模型只负责组织话术（且过数字白名单）。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, AsyncIterator

from fastapi import HTTPException
from sqlalchemy import select

from agent import composer, confirm, planner, router, store
from agent.executor import execute
from agent.schemas import (
    AgentRunIn,
    Intent,
    RiskLevel,
    RunContext,
    RunStatus,
    SlotSet,
)
from agent.slots import (
    clarify_text,
    extract_amend_value,
    extract_amount,
    extract_query_slots,
    missing_slots,
)
from agent.tools.bookkeeping import load_visible_categories
from ai.category_alias import resolve_with_candidates
from config.settings import (
    AGENT_CONFIRM_TTL_SECONDS,
    AGENT_RUN_TTL_MINUTES,
)
from crud import ai as ai_crud
from crud import record as record_crud
from models.category import Category
from models.record import Record
from services.ledger_scope import resolve_ledger_scope

logger = logging.getLogger(__name__)

_ACTIVE = {
    RunStatus.RECEIVED.value,
    RunStatus.ROUTED.value,
    RunStatus.CLARIFYING.value,
    RunStatus.PLANNED.value,
    RunStatus.EXECUTING.value,
    RunStatus.AWAITING_CONFIRM.value,
}


def _ev(kind: str, **fields: Any) -> dict:
    return {"type": kind, **fields}


def _err(code: str, message: str) -> dict:
    return _ev("error", code=code, message=message)


def _text(message: str) -> dict:
    return _ev("content", delta=message)


async def _persist_done(db, run_id: str, text: str) -> None:
    await store.update_run(
        db,
        run_id,
        status=RunStatus.DONE.value,
        response=text,
        finished_at=datetime.now(),
    )


async def _persist_clarify(db, run_id: str, intent: Intent, slots: SlotSet,
                           text: str, plan: list[str]) -> None:
    await store.update_run(
        db,
        run_id,
        status=RunStatus.CLARIFYING.value,
        intent=intent.value,
        slots_json=slots.model_dump(by_alias=True),
        plan_json=plan,
        response=text,
        expires_at=datetime.now() + timedelta(minutes=AGENT_RUN_TTL_MINUTES),
    )


async def _persist_failed(db, run_id: str, code: str, message: str) -> None:
    await store.update_run(
        db,
        run_id,
        status=RunStatus.FAILED.value,
        error_code=code,
        response=message,
        finished_at=datetime.now(),
        client_msg_id=None,
    )


def _ctx(db, user_id: int, run_id: str, session_id: str | None,
         channel: str, scope, today: date) -> RunContext:
    return RunContext(
        db=db,
        user_id=user_id,
        run_id=run_id,
        session_id=session_id,
        channel=channel,
        scope=scope,
        today=today,
        idempotency_key=run_id,
    )


async def _recent_text(db, session_id: str | None) -> list[str]:
    if not session_id:
        return []
    messages = await ai_crud.list_messages_tail(db, session_id, 3)
    return [m.content for m in messages if getattr(m, "role", "") == "user"]


async def _resolve_target(ctx: RunContext, text: str, slots: SlotSet) -> tuple[int | None, list[dict]]:
    """定位「刚才那笔 / 昨天那笔」：唯一才用，多条让用户选，绝不猜。"""
    if slots.record_id is not None:
        return slots.record_id, []

    recent = await store.recent_created_records(ctx.db, ctx.user_id, ctx.session_id, limit=5)
    if len(recent) == 1:
        return int(recent[0]["id"]), []
    if len(recent) > 1:
        return None, recent

    target: date | None = None
    if "昨天" in text:
        target = ctx.today - timedelta(days=1)
    elif "今天" in text:
        target = ctx.today
    if target is None:
        return None, []

    conditions = [Record.status == 1, Record.date == target]
    if ctx.ledger_id is None:
        conditions.extend([Record.ledger_id.is_(None), Record.user_id == ctx.user_id])
    else:
        conditions.append(Record.ledger_id == ctx.ledger_id)
    rows = (
        await ctx.db.execute(
            select(Record, Category)
            .outerjoin(Category, Record.category_id == Category.id)
            .where(*conditions)
            .order_by(Record.id.desc())
            .limit(5)
        )
    ).all()
    candidates = [
        {
            "id": record.id,
            "amount": f"{Decimal(record.amount):.2f}",
            "date": record.date.isoformat(),
            "categoryName": getattr(category, "name", None),
        }
        for record, category in rows
    ]
    if len(candidates) == 1:
        return int(candidates[0]["id"]), []
    return None, candidates


def _candidate_text(candidates: list[dict]) -> str:
    lines = [
        f"{i + 1}) ¥{c.get('amount')} · {c.get('categoryName') or '未分类'} · {c.get('date')}"
        for i, c in enumerate(candidates[:5])
    ]
    return "找到多笔，请说序号或更具体一点：\n" + "\n".join(lines)


async def _handle_record(ctx: RunContext, parsed: dict, slots: SlotSet, plan: list[str]):
    """返回 (action, text, confirm_payload, decision)。action ∈ auto/confirm/clarify。"""
    from agent.policy import decide

    items = [i for i in parsed.get("items", []) if i.get("isExpenseRelated", True)]
    if not items:
        return "clarify", "这不像一笔消费记录。想记账可以说「今天打车花了18块」。", None, None

    categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
    create_items: list[dict] = []
    policy_items: list[dict] = []
    confidences: list[float] = []

    for item in items:
        raw_amount = item.get("amount")
        if raw_amount is None:
            return "clarify", "有一笔没识别出金额，能补一下吗？比如「午饭 35 块」。", None, None
        try:
            amount = Decimal(str(raw_amount))
        except Exception:
            return "clarify", "金额没听清，能再说一次吗？", None, None
        if amount <= 0 or amount > Decimal("100000"):
            return "clarify", "金额超出可记账范围，请核对一下。", None, None

        type_ = item.get("type")
        type_ = 0 if type_ is None else int(type_)
        name = item.get("categoryName") or ""
        match = resolve_with_candidates(name, categories)
        category = match.category

        if len(match.candidates) >= 2 and match.matched_by == "anchor":
            options = "、".join(getattr(c, "name", "?") for c in match.candidates[:3])
            return "clarify", f"「{name}」可能是 {options}，你想记到哪个？", None, None

        if category is None:
            category = next(
                (c for c in categories if c.name == "其他" and c.type == type_), None
            )
            if category is None:
                return "clarify", f"没找到「{name}」对应的分类，想记到哪个分类？", None, None

        if category.type != type_:
            type_ = category.type

        raw_date = item.get("date")
        try:
            record_date = date.fromisoformat(raw_date) if raw_date else ctx.today
        except ValueError:
            record_date = ctx.today
        if record_date > ctx.today:
            return "clarify", "记账日期不能晚于今天，请确认一下日期。", None, None

        create_items.append(
            {
                "amount": f"{amount:.2f}",
                "type": type_,
                "categoryId": category.id,
                "date": record_date.isoformat(),
                "remark": (item.get("remark") or None),
            }
        )
        policy_items.append({"amount": amount, "date": record_date})
        confidences.append(float(item.get("confidence") or 0.0))

    confidence = min(confidences) if confidences else 0.0
    decision = decide(Intent.RECORD, policy_items, confidence=confidence, today=ctx.today)
    if decision.needs_clarify:
        return "clarify", clarify_text(Intent.RECORD, ["amount"]), None, decision

    payload = {
        "tool": "ledger.create_transactions",
        "args": {
            "items": create_items,
            "idempotencyKey": ctx.idempotency_key,
            "source": "text",
        },
    }
    if decision.needs_confirm:
        return "confirm", "", payload, decision
    return "auto", "", payload, decision


async def _run_tool_event(ctx: RunContext, name: str, args: dict):
    """返回 (event_running, event_done, result) 三元组，便于外层 yield。"""
    running = _ev("tool", name=name, status="running")
    result = await execute(ctx, name, args)
    done = _ev(
        "tool",
        name=name,
        status="ok" if result.ok else "error",
        summary=(result.error.message if result.error else None),
    )
    return running, done, result


async def run_agent(db, user_id: int, body: AgentRunIn) -> AsyncIterator[dict]:
    text = (body.message or "").strip()
    if not text:
        yield _err("INVALID_ARGUMENT", "消息不能为空")
        return

    if body.session_id:
        session = await ai_crud.get_user_session(db, body.session_id, user_id)
        if session is None:
            yield _err("NOT_FOUND", "会话不存在")
            return
        session_id = session.id
    else:
        session = await ai_crud.create_session(db, user_id, text[:20])
        session_id = session.id

    try:
        scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
    except HTTPException:
        yield _err("FORBIDDEN", "账本不存在或无权访问")
        return

    if body.client_msg_id:
        existing = await store.find_by_client_msg(db, user_id, body.client_msg_id)
        if existing is not None:
            if existing.status == RunStatus.DONE.value and existing.response:
                yield _ev("run", runId=existing.run_id)
                yield _text(existing.response)
                yield _ev("done", runId=existing.run_id, usage={"tokens": 0, "ms": 0})
                return
            if existing.status in _ACTIVE:
                yield _err("RUN_IN_PROGRESS", "上一次请求还在处理中，请稍后")
                return
            await store.release_client_msg(db, existing.run_id)

    run_id = ai_crud.new_id("r")
    today = date.today()
    await store.create_run(
        db,
        run_id=run_id,
        user_id=user_id,
        channel=body.channel,
        session_id=session_id,
        ledger_id=scope.ledger_id,
        client_msg_id=body.client_msg_id,
        expires_at=datetime.now() + timedelta(minutes=AGENT_RUN_TTL_MINUTES),
    )
    yield _ev("run", runId=run_id)
    ctx = _ctx(db, user_id, run_id, session_id, body.channel, scope, today)

    resume = None
    if body.run_id:
        resume = await store.get_run(db, body.run_id)
        if resume is None or resume.user_id != user_id:
            await _persist_failed(db, run_id, "NOT_FOUND", "会话任务不存在")
            yield _err("NOT_FOUND", "会话任务不存在")
            return
        if resume.expires_at and resume.expires_at < datetime.now():
            await _persist_failed(db, run_id, "EXPIRED", "上一条已过期")
            yield _err("EXPIRED", "上一条已过期，请重新说一遍")
            return
        if resume.status == RunStatus.DONE.value and resume.response:
            await _persist_done(db, run_id, resume.response)
            yield _text(resume.response)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return
        if resume.status != RunStatus.CLARIFYING.value:
            await _persist_failed(db, run_id, "CONFLICT", "当前任务不能续写")
            yield _err("CONFLICT", "当前任务不能续写，请重新说一遍")
            return

    slots = SlotSet.model_validate(resume.slots_json or {}) if resume else SlotSet()
    plan: list[str] = []

    if resume is not None:
        intent = Intent(resume.intent or Intent.CHITCHAT.value)
        if intent == Intent.RECORD:
            text = f"{slots.raw_text or ''} {text}".strip()[:500]
        elif intent in (Intent.BUDGET_SET, Intent.ALERT_SET):
            amount = extract_amount(text)
            if amount is not None:
                slots = slots.merged(SlotSet(budgetTotal=amount))
        elif intent == Intent.AMEND:
            value = extract_amend_value(text)
            if value:
                slots = slots.merged(SlotSet(newValue=value))
        confidence = float(resume.intent_confidence or 0.0)
    else:
        intent, confidence, _source = await router.classify_intent(
            text, today, await _recent_text(db, session_id)
        )

    yield _ev("intent", intent=intent.value, confidence=confidence)

    # 记账类先解析；解析链的 intent 可以覆盖规则
    parsed: dict | None = None
    if intent == Intent.RECORD:
        running, done, result = await _run_tool_event(ctx, "bookkeeping.parse", {"message": text})
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        parsed = result.data or {}
        parsed_intent = parsed.get("intent", "record")
        if parsed_intent in ("query", "chitchat"):
            intent = Intent(parsed_intent)
        confidence = min(
            [float(i.get("confidence") or 0.0) for i in parsed.get("items", [])] or [confidence]
        )
        # 把解析结果写进槽位，避免 missing_slots 误判「缺金额」
        expense_items = [
            i for i in parsed.get("items", []) if i.get("isExpenseRelated", True)
        ]
        if expense_items:
            first_amount = expense_items[0].get("amount")
            slots = slots.merged(
                SlotSet(
                    amount=Decimal(first_amount) if first_amount else None,
                    items=expense_items,
                    confidence=confidence,
                    rawText=text,
                )
            )

    if intent == Intent.REFUSE:
        message = "这个我不能做。我只帮你记账、查账和管预算。"
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    if intent == Intent.CHITCHAT:
        message = "我是记账助手，可以说「午饭 35 块」记账，或问「这个月花了多少」。"
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    if intent == Intent.KNOWLEDGE:
        running, done, result = await _run_tool_event(
            ctx, "knowledge.search", {"query": text, "topK": 5}
        )
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        message = composer.knowledge_answer(result.data.get("snippets"))
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # 查询槽位（规则抽取，不调 LLM）
    if intent == Intent.QUERY:
        categories = await load_visible_categories(db, user_id, scope.ledger_id)
        slots = slots.merged(extract_query_slots(text, today, categories))

    plan = planner.build(intent)
    try:
        planner.validate(plan)
    except ValueError as exc:
        logger.warning("invalid plan: %s", exc)
        await _persist_failed(db, run_id, "INVALID_ARGUMENT", str(exc))
        yield _err("INVALID_ARGUMENT", "任务计划不合法")
        return

    await store.update_run(
        db,
        run_id,
        status=RunStatus.ROUTED.value,
        intent=intent.value,
        intent_confidence=confidence,
        slots_json=slots.model_dump(by_alias=True),
        plan_json=plan,
    )

    missing = missing_slots(intent, slots)
    if missing:
        message = clarify_text(intent, missing)
        if intent == Intent.RECORD and slots.raw_text is None:
            slots = slots.merged(SlotSet(rawText=text))
        await _persist_clarify(db, run_id, intent, slots, message, plan)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 记账 ──────────────────────────────────────────────────────────
    if intent == Intent.RECORD:
        action, message, payload, decision = await _handle_record(ctx, parsed or {}, slots, plan)
        if action == "clarify":
            slots = slots.merged(SlotSet(rawText=text))
            await _persist_clarify(db, run_id, intent, slots, message, plan)
            yield _text(message)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return
        if action == "confirm":
            risk = (decision.risk if decision and decision.risk else RiskLevel.AMOUNT)
            token, _ = await confirm.issue(db, run_id=run_id, risk=risk, payload=payload)
            await store.update_run(
                db,
                run_id,
                status=RunStatus.AWAITING_CONFIRM.value,
                slots_json=slots.model_dump(by_alias=True),
                plan_json=plan,
                expires_at=datetime.now() + timedelta(seconds=AGENT_CONFIRM_TTL_SECONDS),
            )
            yield _ev(
                "confirm",
                token=token,
                risk=risk.value,
                preview={"items": payload["args"]["items"], "reasons": decision.reasons},
                expiresIn=AGENT_CONFIRM_TTL_SECONDS,
            )
            yield _text("请确认金额与分类，确认后才会写入账本。")
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return

        running, done, result = await _run_tool_event(
            ctx, "ledger.create_transactions", payload["args"]
        )
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        created = (result.data or {}).get("created") or []
        duplicates = (result.data or {}).get("duplicates") or []
        message = composer.record_receipt(created, duplicates)
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 改 / 删 ───────────────────────────────────────────────────────
    if intent in (Intent.AMEND, Intent.DELETE):
        record_id, candidates = await _resolve_target(ctx, text, slots)
        if record_id is None:
            message = _candidate_text(candidates) if candidates else "没找到对应记录，请说具体一点。"
            slots = slots.merged(SlotSet(rawText=text))
            await _persist_clarify(db, run_id, intent, slots, message, plan)
            yield _text(message)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return

        if intent == Intent.AMEND:
            value = slots.new_value or extract_amend_value(text)
            if not value:
                message = "要改成多少？比如「把刚才那笔改成 38」。"
                slots = slots.merged(SlotSet(rawText=text))
                await _persist_clarify(db, run_id, intent, slots, message, plan)
                yield _text(message)
                yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
                return
            tool_name = "ledger.update_transaction"
            tool_args = {
                "recordId": record_id,
                "patch": {"amount": str(value)},
                "reason": "用户对话修改",
                "idempotencyKey": ctx.idempotency_key,
            }
        else:
            tool_name = "ledger.delete_transaction"
            tool_args = {
                "recordId": record_id,
                "reason": "用户对话删除",
                "idempotencyKey": ctx.idempotency_key,
            }

        token, _ = await confirm.issue(
            db, run_id=run_id, risk=RiskLevel.HISTORY,
            payload={"tool": tool_name, "args": tool_args},
        )
        await store.update_run(
            db,
            run_id,
            status=RunStatus.AWAITING_CONFIRM.value,
            slots_json=slots.model_dump(by_alias=True),
            plan_json=plan,
            expires_at=datetime.now() + timedelta(seconds=AGENT_CONFIRM_TTL_SECONDS),
        )
        yield _ev(
            "confirm",
            token=token,
            risk=RiskLevel.HISTORY.value,
            preview={"recordId": record_id, "patch": tool_args.get("patch")},
            expiresIn=AGENT_CONFIRM_TTL_SECONDS,
        )
        yield _text("修改/删除历史记录需要确认，确认后才会执行。")
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 查询 ──────────────────────────────────────────────────────────
    if intent == Intent.QUERY:
        start = slots.period_start or today.replace(day=1)
        end = slots.period_end or today
        use_keyword = bool(slots.keyword or slots.category_id)
        single_day = start == end
        is_breakdown = any(w in text for w in ("分类", "占比", "排行"))

        if is_breakdown:
            tool_name = "stats.category_breakdown"
            tool_args = {
                "year": start.year, "month": start.month,
                "type": slots.type if slots.type is not None else 0, "topN": 10,
            }
        elif use_keyword or single_day:
            tool_name = "ledger.query_transactions"
            tool_args = {
                "dateFrom": start.isoformat(),
                "dateTo": end.isoformat(),
                "type": slots.type if slots.type is not None else 0,
                "limit": 50,
            }
            if slots.keyword:
                tool_args["keyword"] = slots.keyword
            if slots.category_id:
                tool_args["categoryId"] = slots.category_id
        else:
            tool_name = "stats.monthly_summary"
            tool_args = {"year": start.year, "month": start.month}

        running, done, result = await _run_tool_event(ctx, tool_name, tool_args)
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return

        extra = {str(today.year), str(today.month), str(today.day)}
        message = await composer.compose_answer(text, result.data, extra_numbers=extra)
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 预算查询 ──────────────────────────────────────────────────────
    if intent == Intent.BUDGET_CHECK:
        running, done, result = await _run_tool_event(
            ctx, "budget.get_status", {"year": today.year, "month": today.month}
        )
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        if result.data is None:
            message = "本月还没设预算。想设多少？比如「预算 3000」。"
            slots = slots.merged(SlotSet(rawText=text))
            await _persist_clarify(db, run_id, Intent.BUDGET_SET, slots, message, plan)
            yield _text(message)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return
        message = composer.template_answer(result.data)
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 提醒：已有预算则直接确认开启，不重复写预算 ─────────────────────
    if intent == Intent.ALERT_SET:
        running, done, status = await _run_tool_event(
            ctx, "budget.get_status", {"year": today.year, "month": today.month}
        )
        yield running
        yield done
        if status.ok and status.data is not None:
            message = "已开启：本月预算超 80% 和超支时会在预警中心提示。"
            await _persist_done(db, run_id, message)
            yield _text(message)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return
        message = "你还没设本月预算。想设多少？比如「预算 3000」。"
        slots = slots.merged(SlotSet(rawText=text))
        await _persist_clarify(db, run_id, Intent.BUDGET_SET, slots, message, plan)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    # ── 预算设置 ──────────────────────────────────────────────────────
    if intent == Intent.BUDGET_SET:
        total = slots.budget_total or extract_amount(text)
        if total is None:
            message = "你想设多少预算？比如 3000。"
            slots = slots.merged(SlotSet(rawText=text))
            await _persist_clarify(db, run_id, intent, slots, message, plan)
            yield _text(message)
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return

        running, done, status = await _run_tool_event(
            ctx, "budget.get_status", {"year": today.year, "month": today.month}
        )
        yield running
        yield done
        spent = Decimal(str((status.data or {}).get("spent") or 0)) if status.ok else Decimal("0")

        from agent.policy import decide

        decision = decide(
            Intent.BUDGET_SET, [], today=today, budget_total=total, budget_spent=spent
        )
        payload = {
            "tool": "budget.upsert_monthly",
            "args": {
                "year": today.year,
                "month": today.month,
                "totalAmount": f"{total:.2f}",
            },
        }
        if decision.needs_confirm:
            token, _ = await confirm.issue(
                db, run_id=run_id, risk=decision.risk or RiskLevel.BUDGET_DOWN, payload=payload
            )
            await store.update_run(
                db,
                run_id,
                status=RunStatus.AWAITING_CONFIRM.value,
                slots_json=slots.model_dump(by_alias=True),
                plan_json=plan,
                expires_at=datetime.now() + timedelta(seconds=AGENT_CONFIRM_TTL_SECONDS),
            )
            yield _ev(
                "confirm",
                token=token,
                risk=(decision.risk or RiskLevel.BUDGET_DOWN).value,
                preview={"total": f"{total:.2f}", "spent": f"{spent:.2f}"},
                expiresIn=AGENT_CONFIRM_TTL_SECONDS,
            )
            yield _text("预算低于本月已花金额，请确认后再保存。")
            yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
            return

        running, done, result = await _run_tool_event(ctx, "budget.upsert_monthly", payload["args"])
        yield running
        yield done
        if not result.ok:
            await _persist_failed(db, run_id, result.error.code.value, result.error.message)
            yield _err(result.error.code.value, result.error.message)
            return
        message = f"本月预算已设为 {total:.2f} 元。"
        await _persist_done(db, run_id, message)
        yield _text(message)
        yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})
        return

    message = "这个我暂时处理不了，可以说「午饭 35 块」或「这个月花了多少」。"
    await _persist_done(db, run_id, message)
    yield _text(message)
    yield _ev("done", runId=run_id, usage={"tokens": 0, "ms": 0})