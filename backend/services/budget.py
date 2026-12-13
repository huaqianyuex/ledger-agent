"""预算管理 service — 编排、执行进度聚合与预警规则

进度口径（schemas/budget.py 头注的权威定义，这里只做实现）：
- ratio   = spent / limit × 100（一位小数）；limit=0 视为「未设限额」，
  ratio/level 恒 0，remaining 记为 0 - spent（前端展示「未设限额，已花 X」）；
- level   0 正常（<80）/ 1 接近超支（80≤ratio<100）/ 2 已超支（≥100）；
- 总额级进度仅当 total_amount>0 时计算；total_amount=0 的「仅分类预算」
  总额级 ratio/level/remaining 恒 0。

预警消息不含账单备注原文（备注可能含 PII，与 ai.py::_safe_user_text 口径一致）。
"""

import logging
from datetime import date
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from crud import budget as budget_crud
from crud import ledger as ledger_crud
from crud import user as user_crud
from schemas.budget import (
    BudgetItemIn, BudgetItemOut, BudgetOut, BudgetUpdateIn, BudgetUpsertIn,
)
from services.ledger_scope import require_manager, resolve_ledger_scope

# 预警阈值（规则引擎常量，P1 扫描任务与查询现算共用同一口径）
logger = logging.getLogger(__name__)

ALERT_NEAR_RATIO = Decimal("80")     # 执行率 ≥80% 触发「接近超支」
ALERT_OVER_RATIO = Decimal("100")    # 执行率 ≥100% 触发「已超支」


def month_range(year: int, month: int) -> tuple[date, date]:
    """「年月」→ [月初, 次月初) 半开区间（口径同 crud/statistics.py::get_summary）"""
    start_date = date(year, month, 1)
    end_date = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start_date, end_date


async def _get_spent_map(db, user_id, start_date, end_date, ledger_id=None):
    """个人账本走旧签名，保持现有 monkeypatch/测试兼容；家庭账本传 ledger_id。"""
    if ledger_id is None:
        return await budget_crud.get_spent_map(db, user_id, start_date, end_date)
    return await budget_crud.get_spent_map(
        db, user_id, start_date, end_date, ledger_id=ledger_id
    )


def calc_progress(spent: Decimal, limit: Decimal) -> tuple[float, int, Decimal]:
    """执行进度三元组 (ratio, level, remaining)，纯函数便于单测

    - limit=0：未设限额，ratio/level 恒 0，remaining 记 0-spent（可为负）；
    - ratio 四舍五入一位小数（与分类统计 percentage 同精度）。
    """
    remaining = limit - spent
    if limit <= 0:
        return 0.0, 0, remaining
    raw_ratio = spent / limit * 100
    ratio = round(float(raw_ratio), 1)
    # 预警阈值按真实执行率判定，展示比例才四舍五入，避免 79.95% 被误报为 80%。
    if raw_ratio >= ALERT_OVER_RATIO:
        level = 2
    elif raw_ratio >= ALERT_NEAR_RATIO:
        level = 1
    else:
        level = 0
    return ratio, level, remaining


def build_alert_message(
    category_name: str | None, spent: Decimal, limit: Decimal, level: int
) -> str:
    """预警展示文案（P1 扫描任务写入 budget_alert_logs 时使用；P0 预留）"""
    name = category_name or "总预算"
    if level == 2:
        return f"{name}已超支：预算 {limit} 元，已支出 {spent} 元"
    return f"{name}接近超支：预算 {limit} 元，已支出 {spent} 元"


def _assemble_view(
    budget, items: list[tuple], spent_map: dict[int, Decimal]
) -> dict:
    """ORM 行 + 支出聚合 → BudgetOut 出参 dict（camelCase，保留 Decimal）"""
    item_outs = []
    for row, category in items:
        spent = spent_map.get(row.category_id, Decimal("0"))
        ratio, level, remaining = calc_progress(spent, row.amount)
        item_outs.append(BudgetItemOut(
            id=row.id,
            category_id=row.category_id,
            category_name=category.name if category else "其他",
            amount=row.amount,
            spent=spent,
            ratio=ratio,
            level=level,
            remaining=remaining,
        ))

    total_spent = sum(spent_map.values(), Decimal("0"))
    if budget.total_amount > 0:
        total_ratio, total_level, total_remaining = calc_progress(
            total_spent, budget.total_amount
        )
    else:  # 仅分类预算：总额级不参与进度/预警
        total_ratio, total_level, total_remaining = 0.0, 0, Decimal("0")

    view = BudgetOut(
        id=budget.id,
        year=budget.year,
        month=budget.month,
        total_amount=budget.total_amount,
        note=budget.note,
        ledger_id=budget.ledger_id,
        creator_name_snapshot=budget.creator_name_snapshot,
        items=item_outs,
        total_spent=total_spent,
        total_ratio=total_ratio,
        total_level=total_level,
        total_remaining=total_remaining,
        item_total_budget=sum((item.amount for item in item_outs), Decimal("0")),
    )
    return view.model_dump(by_alias=True)


async def get_budget_view(
    db: AsyncSession,
    user_id: int,
    year: int,
    month: int,
    ledger_id: int | None = None,
) -> dict | None:
    """月度预算执行视图；未设置预算返回 None（不是错误，前端展示引导页）"""
    budget = await budget_crud.get_budget_by_period(db, user_id, year, month, ledger_id)
    if budget is None or budget.status != 1:
        return None

    items = await budget_crud.get_active_items(db, budget.id)
    start_date, end_date = month_range(budget.year, budget.month)
    spent_map = await _get_spent_map(db, user_id, start_date, end_date, ledger_id)
    return _assemble_view(budget, items, spent_map)


async def _resolve_budget_scope(db: AsyncSession, user_id: int, budget_id: int):
    budget = await budget_crud.get_budget_any_by_id(db, budget_id)
    if budget is None or budget.status != 1:
        raise HTTPException(status_code=404, detail="预算不存在")
    scope = await resolve_ledger_scope(db, user_id, budget.ledger_id)
    return budget, scope


async def get_budget_view_by_id(
    db: AsyncSession, user_id: int, budget_id: int
) -> dict:
    """按 ID 查执行视图（归属校验在 crud.get_budget_by_id，404 防越权）"""
    _, scope = await _resolve_budget_scope(db, user_id, budget_id)
    budget = await budget_crud.get_budget_by_id(db, user_id, budget_id) if scope.ledger_id is None else await budget_crud.get_budget_by_id(
        db, user_id, budget_id, ledger_id=scope.ledger_id
    )
    items = await budget_crud.get_active_items(db, budget.id)
    start_date, end_date = month_range(budget.year, budget.month)
    spent_map = await _get_spent_map(db, user_id, start_date, end_date, scope.ledger_id)
    return _assemble_view(budget, items, spent_map)


async def upsert_budget(
    db: AsyncSession,
    user_id: int,
    data: BudgetUpsertIn,
    ledger_id: int | None = None,
) -> dict:
    """创建/更新预算（POST 即 UPSERT），返回更新后的执行视图"""
    if ledger_id is not None:
        scope = await resolve_ledger_scope(db, user_id, ledger_id)
        require_manager(scope)
    if ledger_id is None:
        budget = await budget_crud.upsert_budget(
            db, user_id, data.year, data.month,
            data.total_amount, data.note, data.items,
        )
    else:
        user = await user_crud.get_user_by_id(db, user_id)
        snapshot = (user.nickname or user.username) if user else None
        budget = await budget_crud.upsert_budget(
            db, user_id, data.year, data.month,
            data.total_amount, data.note, data.items,
            ledger_id, snapshot,
        )
    items = await budget_crud.get_active_items(db, budget.id)
    start_date, end_date = month_range(budget.year, budget.month)
    spent_map = await _get_spent_map(db, user_id, start_date, end_date, ledger_id)
    return _assemble_view(budget, items, spent_map)


async def update_budget(
    db: AsyncSession, user_id: int, budget_id: int, data: BudgetUpdateIn
) -> dict:
    """更新预算（PUT /{id}，年月不可改），返回更新后的执行视图"""
    _, scope = await _resolve_budget_scope(db, user_id, budget_id)
    if scope.is_family:
        require_manager(scope)
    if scope.ledger_id is None:
        budget = await budget_crud.update_budget(
            db, user_id, budget_id, data.total_amount, data.note, data.items,
        )
    else:
        budget = await budget_crud.update_budget(
            db, user_id, budget_id, data.total_amount, data.note, data.items,
            scope.ledger_id,
        )
    items = await budget_crud.get_active_items(db, budget.id)
    start_date, end_date = month_range(budget.year, budget.month)
    spent_map = await _get_spent_map(db, user_id, start_date, end_date, scope.ledger_id)
    return _assemble_view(budget, items, spent_map)


async def delete_budget(db: AsyncSession, user_id: int, budget_id: int) -> None:
    """软删预算（主行 + 明细行同置 status=0）"""
    _, scope = await _resolve_budget_scope(db, user_id, budget_id)
    if scope.is_family:
        require_manager(scope)
    if scope.ledger_id is None:
        await budget_crud.soft_delete_budget(db, user_id, budget_id)
    else:
        await budget_crud.soft_delete_budget(db, user_id, budget_id, scope.ledger_id)


# ── 预警扫描与预警中心（P1）────────────────────────────────────────────────

async def collect_alert_candidates(db: AsyncSession, budget) -> list[dict]:
    """单预算的预警候选：执行率触达阈值（level≥1）的总额级/分类级条目

    结构：{item_id, level, spent, limit, category_name}；item_id=0 表示总额级。
    未设总额（total_amount=0）不产生总额级候选；分类限额=0 视为未设限额。
    """
    items = await budget_crud.get_active_items(db, budget.id)
    start, end = month_range(budget.year, budget.month)
    spent_map = await _get_spent_map(db, budget.user_id, start, end, budget.ledger_id)

    candidates = []
    if budget.total_amount > 0:
        total_spent = sum(spent_map.values(), Decimal("0"))
        ratio, level, _ = calc_progress(total_spent, budget.total_amount)
        if level >= 1:
            candidates.append({
                "item_id": 0, "level": level,
                "spent": total_spent, "limit": budget.total_amount,
                "category_name": None,
            })
    for row, category in items:
        spent = spent_map.get(row.category_id, Decimal("0"))
        _, level, _ = calc_progress(spent, row.amount)
        if level >= 1:
            candidates.append({
                "item_id": row.id, "level": level,
                "spent": spent, "limit": row.amount,
                "category_name": category.name if category else "其他",
            })
    return candidates


async def scan_budget_alerts(db: AsyncSession) -> dict:
    """跑一轮全量预警扫描：逐预算现算进度并落留痕（uk 去重）

    返回计数汇总（日志/测试断言用）。每预算独立短事务：单人失败不影响他人
    （口径同 tasks/profile.py）。
    """
    summary = {"budgets": 0, "created": 0, "failed": 0}
    budgets = await budget_crud.list_active_budgets(db)
    for budget in budgets:
        try:
            if budget.ledger_id is None:
                recipients = [budget.user_id]
            else:
                recipients = [member.user_id for member, _ in await ledger_crud.list_members(db, budget.ledger_id)
                              if member.status == 1]
            for cand in await collect_alert_candidates(db, budget):
                message = build_alert_message(
                    cand["category_name"], cand["spent"], cand["limit"], cand["level"]
                )
                for recipient in recipients:
                    if budget.ledger_id is None:
                        created = await budget_crud.upsert_alert(
                            db, recipient, budget.id, cand["item_id"], cand["level"],
                            cand["spent"], cand["limit"], message,
                        )
                    else:
                        created = await budget_crud.upsert_alert(
                            db, recipient, budget.id, cand["item_id"], cand["level"],
                            cand["spent"], cand["limit"], message,
                            ledger_id=budget.ledger_id,
                        )
                    if created:
                        summary["created"] += 1
            summary["budgets"] += 1
        except Exception:
            await db.rollback()
            summary["failed"] += 1
            logger.exception("budget alert scan failed, budget_id=%s", budget.id)
    return summary


def _alert_out(log) -> dict:
    from schemas.budget import BudgetAlertOut
    return BudgetAlertOut(
        id=log.id,
        budget_id=log.budget_id,
        item_id=log.item_id,
        alert_level=log.alert_level,
        spent_amount=log.spent_amount,
        budget_amount=log.budget_amount,
        message=log.message,
        read_status=log.read_status,
        created_at=log.created_at,
    ).model_dump(by_alias=True)


async def get_alert_list(
    db: AsyncSession,
    user_id: int,
    page: int,
    size: int,
    unread_only: bool,
    ledger_id: int | None = None,
) -> dict:
    """预警中心列表（倒序分页）"""
    result = await budget_crud.list_user_alerts(db, user_id, page, size, unread_only) if ledger_id is None else await budget_crud.list_user_alerts(
        db, user_id, page, size, unread_only, ledger_id=ledger_id
    )
    return {
        "list": [_alert_out(log) for log in result["rows"]],
        "total": result["total"],
        "page": page,
        "size": size,
    }


async def mark_alert_read(db: AsyncSession, user_id: int, alert_id: int) -> None:
    await budget_crud.mark_alert_read(db, user_id, alert_id)


async def mark_all_alerts_read(
    db: AsyncSession, user_id: int, ledger_id: int | None = None
) -> int:
    return await budget_crud.mark_all_alerts_read(db, user_id) if ledger_id is None else await budget_crud.mark_all_alerts_read(
        db, user_id, ledger_id=ledger_id
    )


async def adopt_ai_budget(db: AsyncSession, user_id: int, data) -> dict:
    """AI 预算建议一键采纳（打通 /ai/analyze/budget → 结构化预算）

    分类按**名称**精确映射（用户自定义分类优先于系统预设），仅接受支出分类；
    未匹配的分类跳过并回告（LLM 输出可能含用户分类表里不存在的名称），
    全部未匹配且未设总额时 400——否则会生成一份空预算。
    """
    from models.category import Category

    ledger_id = data.ledger_id
    if ledger_id is not None:
        scope = await resolve_ledger_scope(db, user_id, ledger_id)
        require_manager(scope)
        visibility = (Category.ledger_id == ledger_id) | (
            Category.ledger_id.is_(None) & Category.user_id.is_(None)
        )
    else:
        visibility = Category.ledger_id.is_(None) & (
            (Category.user_id == user_id) | Category.user_id.is_(None)
        )

    # 名称 → 支出分类（当前账本可用分类，家庭/自定义优先）
    result = await db.execute(
        select(Category).where(Category.status == 1, visibility)
    )
    name_map: dict[str, Category] = {}
    for cat in result.scalars():
        if cat.type != 0:
            continue
        if cat.name not in name_map or cat.user_id is not None:
            name_map[cat.name] = cat

    matched: list[BudgetItemIn] = []
    unmatched: list[str] = []
    for item in data.items:
        cat = name_map.get(item.category)
        if cat is None:
            unmatched.append(item.category)
        else:
            matched.append(BudgetItemIn(**{"categoryId": cat.id, "amount": item.limit}))

    if data.monthly_budget == 0 and not matched:
        raise HTTPException(
            status_code=400,
            detail=f"建议中的分类均无法匹配到您的支出分类：{'、'.join(unmatched)}",
        )

    if ledger_id is None:
        budget = await budget_crud.upsert_budget(
            db, user_id, data.year, data.month, data.monthly_budget, data.note, matched
        )
    else:
        user = await user_crud.get_user_by_id(db, user_id)
        snapshot = (user.nickname or user.username) if user else None
        budget = await budget_crud.upsert_budget(
            db, user_id, data.year, data.month, data.monthly_budget, data.note, matched,
            ledger_id, snapshot,
        )
    items = await budget_crud.get_active_items(db, budget.id)
    start, end = month_range(budget.year, budget.month)
    spent_map = await budget_crud.get_spent_map(db, user_id, start, end, ledger_id)
    view = _assemble_view(budget, items, spent_map)
    view["unmatchedCategories"] = unmatched      # 采纳回告：未匹配的分类名
    return view
