"""账本读写工具 —— Agent 唯一允许改账本的入口。

写路径的三条硬约束：
1. 批量"先全量校验、再一次 commit"，任一条不合法整批不写；
2. 写入后按 record_id 回读比对，不一致走补偿软删并返回 VERIFY_FAILED；
3. 金额一律 Decimal，日期不得晚于今天。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, update

from agent import store, undo
from agent.registry import tool
from agent.schemas import RunContext, ToolErrorCode, ToolResult
from agent.tools.bookkeeping import load_visible_categories
from agent.tools.schemas import (
    CreateTransactionsIn,
    DeleteTransactionIn,
    ListScopesIn,
    QueryTransactionsIn,
    RestoreTransactionIn,
    UpdateTransactionIn,
)
from crud import record as record_crud
from crud import user as user_crud
from models.category import Category
from models.record import Record
from schemas.record import RecordCreate, RecordUpdate
from services import record as record_service
from services.ledger_scope import can_write_record, resolve_ledger_scope
from utils.security import escape_like

MIN_DATE = date(2020, 1, 1)
MAX_AGENT_AMOUNT = Decimal("100000")
_CENT = Decimal("0.01")


def _amount(raw: str, *, limit: Decimal = MAX_AGENT_AMOUNT) -> Decimal | None:
    try:
        value = Decimal(raw).quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if value <= 0 or value > limit:
        return None
    return value


def _money(value: Decimal | None) -> str:
    return f"{Decimal(value or 0):.2f}"


def _snapshot(record: Record, category: Category | None) -> dict:
    return {
        "id": record.id,
        "amount": _money(record.amount),
        "type": record.type,
        "categoryId": record.category_id,
        "categoryName": getattr(category, "name", None),
        "date": record.date.isoformat(),
        "remark": record.remark,
        "ledgerId": getattr(record, "ledger_id", None),
    }


def _pick_category(item, categories: list) -> tuple[Category | None, str]:
    if item.category_id is not None:
        for cat in categories:
            if cat.id == item.category_id:
                return cat, "id"
        return None, "id"
    if item.category_name:
        from ai.category_alias import resolve_with_candidates

        match = resolve_with_candidates(item.category_name, categories)
        return match.category, match.matched_by
    return None, "none"


async def _write_scope(db, ctx: RunContext, record: Record):
    """按记录自身账本解析作用域；无写权限统一 403（不区分不存在）。"""
    scope = await resolve_ledger_scope(db, ctx.user_id, getattr(record, "ledger_id", None))
    if not can_write_record(scope, record):
        raise HTTPException(status_code=403, detail="只能修改/删除自己创建的账单")
    return scope


@tool("ledger.create_transactions", CreateTransactionsIn, write=True, timeout_ms=6000)
async def create_transactions(ctx: RunContext, args: CreateTransactionsIn) -> ToolResult:
    existing = await store.find_successful_step(ctx.db, ctx.run_id, "ledger.create_transactions")
    if existing is not None:
        data = (existing.result_json or {}).get("data") or {}
        created = data.get("created") or []
        return ToolResult.success(
            {**data, "duplicates": created},
            as_of=ctx.today.isoformat(),
            replayed=True,
        )

    categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
    rows: list[RecordCreate] = []
    metas: list[dict] = []
    rejected: list[dict] = []

    for index, item in enumerate(args.items):
        amount = _amount(item.amount)
        if amount is None:
            rejected.append({"index": index, "code": "INVALID_AMOUNT", "message": "金额超出范围"})
            continue
        if item.date < MIN_DATE or item.date > ctx.today:
            rejected.append({"index": index, "code": "INVALID_DATE", "message": "日期超出允许范围"})
            continue
        category, matched_by = _pick_category(item, categories)
        if category is None:
            rejected.append(
                {"index": index, "code": "UNKNOWN_CATEGORY", "message": "分类不存在或不可用"}
            )
            continue
        if category.type != item.type:
            rejected.append(
                {"index": index, "code": "TYPE_MISMATCH", "message": "收支类型与分类不一致"}
            )
            continue
        rows.append(
            RecordCreate(
                category_id=category.id,
                amount=amount,
                date=item.date,
                remark=item.remark,
                type=item.type,
            )
        )
        metas.append(
            {
                "index": index,
                "amount": amount,
                "categoryId": category.id,
                "categoryName": category.name,
                "date": item.date,
                "matchedBy": matched_by,
            }
        )

    if rejected:
        return ToolResult.failure(
            ToolErrorCode.INVALID_ARGUMENT,
            f"{len(rejected)} 笔未通过校验，整批未写入",
            rejected=rejected,
        )

    snapshot = None
    if ctx.ledger_id is not None:
        user = await user_crud.get_user_by_id(ctx.db, ctx.user_id)
        snapshot = (user.nickname or user.username) if user else None

    try:
        records = await record_crud.create_records_batch(
            ctx.db, rows, ctx.user_id, ctx.ledger_id, snapshot
        )
        await ctx.db.commit()
        for record in records:
            await ctx.db.refresh(record)
    except HTTPException as exc:
        await ctx.db.rollback()
        return ToolResult.failure(
            ToolErrorCode.INVALID_ARGUMENT, str(exc.detail), http_status=exc.status_code
        )
    except Exception:
        await ctx.db.rollback()
        raise

    ids = [r.id for r in records]
    stored = (
        await ctx.db.execute(select(Record).where(Record.id.in_(ids)))
    ).scalars().all()
    by_id = {r.id: r for r in stored}

    for record, meta in zip(records, metas):
        db_record = by_id.get(record.id)
        if (
            db_record is None
            or db_record.status != 1
            or db_record.amount != meta["amount"]
            or db_record.date != meta["date"]
            or db_record.category_id != meta["categoryId"]
        ):
            await ctx.db.execute(
                update(Record).where(Record.id.in_(ids)).values(status=0)
            )
            await ctx.db.commit()
            return ToolResult.failure(
                ToolErrorCode.VERIFY_FAILED,
                "写入后校验不一致，已撤销本批记录",
            )

    created = [
        {
            "id": record.id,
            "amount": _money(record.amount),
            "type": record.type,
            "categoryId": record.category_id,
            "categoryName": meta["categoryName"],
            "date": record.date.isoformat(),
            "remark": record.remark,
        }
        for record, meta in zip(records, metas)
    ]
    return ToolResult.success(
        {"created": created, "duplicates": [], "rejected": []},
        as_of=ctx.today.isoformat(),
    )


@tool("ledger.update_transaction", UpdateTransactionIn, write=True, timeout_ms=6000)
async def update_transaction(ctx: RunContext, args: UpdateTransactionIn) -> ToolResult:
    record, category = await record_crud.get_record_with_category(ctx.db, args.record_id)
    if record is None or record.status != 1:
        return ToolResult.failure(ToolErrorCode.NOT_FOUND, "记录不存在")
    await _write_scope(ctx.db, ctx, record)

    before = _snapshot(record, category)
    patch = args.patch
    values: dict = {}

    if patch.amount is not None:
        amount = _amount(patch.amount)
        if amount is None:
            return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "金额超出范围")
        values["amount"] = amount
    if patch.date is not None:
        if patch.date < MIN_DATE or patch.date > ctx.today:
            return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "日期超出允许范围")
        values["date"] = patch.date
    if patch.remark is not None:
        values["remark"] = patch.remark

    target_category = category
    if patch.category_id is not None:
        categories = await load_visible_categories(ctx.db, ctx.user_id, ctx.ledger_id)
        target_category = next((c for c in categories if c.id == patch.category_id), None)
        if target_category is None:
            return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "分类不存在或不可用")
        values["category_id"] = target_category.id

    if patch.type is not None:
        if target_category is not None and patch.type != target_category.type:
            return ToolResult.failure(
                ToolErrorCode.INVALID_ARGUMENT, "收支类型与分类不一致"
            )
        values["type"] = patch.type
    elif patch.category_id is not None and target_category is not None:
        values["type"] = target_category.type

    try:
        updated = await record_service.update_record(
            ctx.db, ctx.user_id, args.record_id, RecordUpdate(**values)
        )
    except HTTPException as exc:
        return ToolResult.failure(
            ToolErrorCode.INVALID_ARGUMENT, str(exc.detail), http_status=exc.status_code
        )

    after = updated.model_dump()
    mismatched = (
        ("amount" in values and updated.amount != values["amount"])
        or ("date" in values and updated.date != values["date"])
        or ("category_id" in values and updated.category_id != values["category_id"])
        or ("type" in values and updated.type != values["type"])
        or ("remark" in values and updated.remark != values["remark"])
    )
    if mismatched:
        try:
            await record_service.update_record(
                ctx.db,
                ctx.user_id,
                args.record_id,
                RecordUpdate(
                    amount=Decimal(before["amount"]),
                    date=date.fromisoformat(before["date"]),
                    category_id=before["categoryId"],
                    type=before["type"],
                    remark=before["remark"],
                ),
            )
        except Exception:
            pass
        return ToolResult.failure(
            ToolErrorCode.VERIFY_FAILED, "修改后校验不一致，已尝试恢复原值"
        )

    token, _ = await undo.issue(
        ctx.db,
        user_id=ctx.user_id,
        record_id=args.record_id,
        action="update",
        snapshot=before,
        ttl=undo.UPDATE_TTL,
    )
    return ToolResult.success(
        {"before": before, "after": after, "undoToken": token},
        as_of=ctx.today.isoformat(),
        reason=args.reason,
    )


@tool("ledger.delete_transaction", DeleteTransactionIn, write=True, timeout_ms=5000)
async def delete_transaction(ctx: RunContext, args: DeleteTransactionIn) -> ToolResult:
    record, category = await record_crud.get_record_with_category(ctx.db, args.record_id)
    if record is None:
        return ToolResult.failure(ToolErrorCode.NOT_FOUND, "记录不存在")
    if record.status != 1:
        return ToolResult.success(
            {"deletedId": args.record_id, "alreadyDeleted": True},
            as_of=ctx.today.isoformat(),
        )
    await _write_scope(ctx.db, ctx, record)
    before = _snapshot(record, category)

    try:
        await record_service.delete_record(ctx.db, ctx.user_id, args.record_id)
    except HTTPException as exc:
        return ToolResult.failure(
            ToolErrorCode.INVALID_ARGUMENT, str(exc.detail), http_status=exc.status_code
        )

    after, _ = await record_crud.get_record_with_category(ctx.db, args.record_id)
    if after is None or after.status != 0:
        return ToolResult.failure(
            ToolErrorCode.VERIFY_FAILED, "删除后校验失败，记录状态未变更"
        )
    token, _ = await undo.issue(
        ctx.db,
        user_id=ctx.user_id,
        record_id=args.record_id,
        action="delete",
        snapshot=before,
        ttl=undo.DELETE_TTL,
    )
    return ToolResult.success(
        {"deletedId": args.record_id, "before": before, "undoToken": token, "undoDays": 7},
        as_of=ctx.today.isoformat(),
        reason=args.reason,
    )


@tool("ledger.restore_transaction", RestoreTransactionIn, write=True, timeout_ms=5000)
async def restore_transaction(ctx: RunContext, args: RestoreTransactionIn) -> ToolResult:
    """按撤销令牌回滚 —— 删除恢复 7 天，修改恢复 5 分钟；不调用 LLM。"""
    consumed = await undo.consume(ctx.db, args.undo_token)
    token = consumed.token
    if token is None:
        return ToolResult.failure(ToolErrorCode.NOT_FOUND, "撤销令牌不存在")
    if consumed.expired:
        return ToolResult.failure(ToolErrorCode.NOT_FOUND, "撤销已过期，请重新发起")
    if consumed.replayed:
        return ToolResult.success({"alreadyRestored": True}, as_of=ctx.today.isoformat())
    if token.user_id != ctx.user_id:
        return ToolResult.failure(ToolErrorCode.FORBIDDEN, "无权撤销该记录")

    record, _ = await record_crud.get_record_with_category(ctx.db, token.record_id)
    if record is None:
        return ToolResult.failure(ToolErrorCode.NOT_FOUND, "记录不存在")
    scope = await resolve_ledger_scope(ctx.db, ctx.user_id, record.ledger_id)
    # 软删记录 status=0，can_write_record 的 view 前置会误判；按归属直接校验
    if record.status == 1 and not can_write_record(scope, record):
        return ToolResult.failure(ToolErrorCode.FORBIDDEN, "无权撤销该记录")
    if scope.is_family:
        allowed = record.ledger_id == scope.ledger_id and (
            record.user_id == ctx.user_id or scope.is_owner
        )
    else:
        allowed = record.ledger_id is None and record.user_id == ctx.user_id
    if not allowed:
        return ToolResult.failure(ToolErrorCode.FORBIDDEN, "无权撤销该记录")

    snapshot = token.snapshot_json or {}

    if token.action == "delete":
        await ctx.db.execute(
            update(Record).where(Record.id == token.record_id, Record.status == 0).values(status=1)
        )
        await ctx.db.commit()
    else:
        before = snapshot.get("before") or snapshot
        await record_service.update_record(
            ctx.db,
            ctx.user_id,
            token.record_id,
            RecordUpdate(
                amount=Decimal(before.get("amount") or "0"),
                date=date.fromisoformat(before.get("date") or ctx.today.isoformat()),
                category_id=before.get("categoryId"),
                type=before.get("type", 0),
                remark=before.get("remark"),
            ),
        )
        updated, _ = await record_crud.get_record_with_category(ctx.db, token.record_id)
        if updated is None or updated.amount != Decimal(before.get("amount") or "0"):
            return ToolResult.failure(ToolErrorCode.VERIFY_FAILED, "恢复后校验不一致")

    return ToolResult.success(
        {"recordId": token.record_id, "action": token.action},
        as_of=ctx.today.isoformat(),
    )


@tool("ledger.list_scopes", ListScopesIn, write=False, timeout_ms=2000)
async def list_scopes(ctx: RunContext, args: ListScopesIn) -> ToolResult:
    """个人账本 + 已加入的家庭账本（含角色），只返回 status=1。"""
    from config.settings import FAMILY_LEDGER_ENABLED

    scopes = [{"scope": "personal", "ledgerId": None, "name": "个人账本", "role": 1}]
    if FAMILY_LEDGER_ENABLED:
        from crud import ledger as ledger_crud

        rows = await ledger_crud.list_ledgers(ctx.db, ctx.user_id)
        for row in rows or []:
            scopes.append(
                {
                    "scope": "family",
                    "ledgerId": row.get("id"),
                    "name": row.get("name"),
                    "role": row.get("role", 0),
                }
            )
    return ToolResult.success({"scopes": scopes}, as_of=ctx.today.isoformat())


def _scope_conditions(ctx: RunContext) -> list:
    if ctx.ledger_id is None:
        return [Record.ledger_id.is_(None), Record.user_id == ctx.user_id]
    return [Record.ledger_id == ctx.ledger_id]


@tool("ledger.query_transactions", QueryTransactionsIn, write=False, timeout_ms=4000)
async def query_transactions(ctx: RunContext, args: QueryTransactionsIn) -> ToolResult:
    if args.date_from > args.date_to:
        return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "开始日期不能晚于结束日期")
    if (args.date_to - args.date_from).days > 366:
        return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "查询范围不能超过 366 天")

    base = [
        *_scope_conditions(ctx),
        Record.status == 1,
        Record.date >= args.date_from,
        Record.date <= args.date_to,
        Record.type == args.type,
    ]
    if args.category_id is not None:
        base.append(Record.category_id == args.category_id)
    if args.keyword:
        base.append(Record.remark.like(f"%{escape_like(args.keyword)}%", escape="\\"))

    page_conditions = list(base)
    if args.cursor:
        raw_date, _, raw_id = args.cursor.partition(":")
        try:
            cursor_date, cursor_id = date.fromisoformat(raw_date), int(raw_id)
        except (TypeError, ValueError):
            return ToolResult.failure(ToolErrorCode.INVALID_ARGUMENT, "游标格式不正确")
        page_conditions.append(
            or_(
                Record.date < cursor_date,
                and_(Record.date == cursor_date, Record.id < cursor_id),
            )
        )

    count = (
        await ctx.db.execute(select(func.count(Record.id)).where(*base))
    ).scalar_one()
    total = (
        await ctx.db.execute(
            select(func.coalesce(func.sum(Record.amount), 0)).where(*base)
        )
    ).scalar_one()

    rows = (
        await ctx.db.execute(
            select(Record, Category)
            .outerjoin(Category, Record.category_id == Category.id)
            .where(*page_conditions)
            .order_by(Record.date.desc(), Record.id.desc())
            .limit(args.limit + 1)
        )
    ).all()

    has_more = len(rows) > args.limit
    rows = rows[: args.limit]
    items = [
        {
            "id": record.id,
            "amount": _money(record.amount),
            "type": record.type,
            "categoryId": record.category_id,
            "categoryName": getattr(category, "name", None),
            "date": record.date.isoformat(),
            "remark": record.remark,
        }
        for record, category in rows
    ]
    next_cursor = None
    if has_more and rows:
        last = rows[-1][0]
        next_cursor = f"{last.date.isoformat()}:{last.id}"

    return ToolResult.success(
        {
            "items": items,
            "matchedCount": int(count),
            "totalAmount": _money(total),
            "nextCursor": next_cursor,
            "scope": "family" if ctx.ledger_id is not None else "personal",
        },
        as_of=ctx.today.isoformat(),
    )