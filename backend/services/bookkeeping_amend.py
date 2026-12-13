"""AI 记账记录的修改 / 删除 — 变更集构造、审计日志、回显

从 routers/ai.py 搬出：``amend_bookkeeping``（215 行）与 ``delete_bookkeeping``（63 行）。
两个端点原先各写一遍的三件事收拢到本模块：

1. :func:`_load_record` —— 按 id + 归属 + status=1 取记录；
2. :func:`_find_parent_log` —— 在最近 50 条成功 created 日志里反查
   「这条记录来自哪次记账」，供 parent_id 溯源与回滚标记；
3. 审计日志写入（action=amend / delete，parent_id 指向原日志）。

⚠️ 契约不变：
- 修改返回 ``{success, record, changes, echo}``，changes 只列**实际变动**字段；
- 删除返回 ``{success, echo}``，软删 ``status=0``；
- 业务失败走 HTTP 200 + 裸 ``{"error"}``；并发超限是唯一例外（JSONResponse 429），
  与 chat 的口径一致，别改成 200。
"""

import hashlib
import json
import logging
from datetime import date

from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ai import category_alias as bk_alias
from ai import normalizers as bk_norm
from ai import security as ai_security
from ai.bookkeeping_chain import parse_bookkeeping
from crud import ai as ai_crud
from models.bookkeeping import AiBookkeepingLog
from models.category import Category
from models.record import Record
from schemas.ai import BookkeepingAmendIn
from services.common import FlowAbort as _Abort
from services.common import error_body as _error
from services.guard import (
    ConcurrencyLimited,
    QuotaExceeded,
    concurrency_body,
    llm_guard,
)
from services.ledger_scope import can_write_record, resolve_ledger_scope

logger = logging.getLogger(__name__)

# 「反查原记账日志」只扫最近 N 条：record_ids 是 JSON 列，SQL 里无法直接 WHERE，
# 全表扫描会随日志增长线性变慢。50 条覆盖「刚记完就改」的绝大多数场景，
# 找不到就退化为无 parent（不阻断修改，只是失去溯源链）。
_PARENT_SCAN_LIMIT = 50


class _Fields:
    """待应用的增量字段：``None`` = 不改这一项，空串 = 清空（仅 remark 有意义）"""

    __slots__ = ("amount", "category_id", "date", "remark")

    def __init__(self) -> None:
        self.amount = None
        self.category_id = None
        self.date = None
        self.remark = None

    def is_empty(self) -> bool:
        return all(
            v is None for v in (self.amount, self.category_id, self.date, self.remark)
        )


async def amend_record(
    db: AsyncSession, user_id: int, record_id: int, body: BookkeepingAmendIn
) -> dict:
    """6.16 修改 AI 记账：显式字段优先，message 只补缺。

    顺序不能调换：先收显式字段，再用 LLM 解析结果填 **仍然为空** 的项——
    否则用户明确传的 ``amount=45`` 会被「改成45块」的解析结果覆盖。
    """
    try:
        rec = await _load_record(db, user_id, record_id)
        ledger_id = getattr(rec, "ledger_id", None)
        fields = _explicit_fields(body)

        if body.message:
            await _merge_from_message(db, user_id, record_id, body.message, fields, ledger_id)

        if fields.is_empty():
            raise _Abort(_error("缺少修改内容"))

        changes = await _apply(db, user_id, rec, fields)
        if not changes:
            # 内容与原记录一致：视为无变动，仍返回成功
            return {
                "success": True,
                "record": _record_out(rec),
                "changes": {},
                "echo": "记录没有需要修改的内容",
            }

        await _write_amend_log(db, user_id, record_id, body, changes, ledger_id)
        return {
            "success": True,
            "record": _record_out(rec),
            "changes": {k: v for k, v in changes.items() if not k.startswith("_")},
            "echo": await _build_echo(db, rec, changes),
        }
    except _Abort as abort:
        return abort.response


async def delete_record(db: AsyncSession, user_id: int, record_id: int) -> dict:
    """6.17 删除 AI 记账：软删记录 + 原日志标记已回滚 + 追加 delete 审计日志。"""
    try:
        rec = await _load_record(db, user_id, record_id)
        cat = await _load_category(db, rec.category_id)

        # 软删（与账单模块口径一致，不物理删除）
        rec.status = 0

        parent_log = await _find_parent_log(db, user_id, record_id)
        if parent_log is not None:
            parent_log.status = 2    # 已回滚

        await ai_crud.create_bookkeeping_log(
            db,
            request_id=ai_crud.new_id("bk"),
            user_id=user_id,
            ledger_id=getattr(rec, "ledger_id", None),
            session_id=parent_log.session_id if parent_log else None,
            client_msg_id=None,
            dedup_hash=hashlib.sha256(
                f"{user_id}|delete|{record_id}".encode()
            ).hexdigest(),
            raw_text=f"删除记录 #{record_id}"[:500],
            intent="delete",
            action="delete",
            record_ids=[record_id],
            status=1,
            parent_id=parent_log.id if parent_log else None,
        )
        await db.commit()

        return {
            "success": True,
            "echo": (
                f"已删除 #{rec.id}（{cat.name if cat else '其他'} ¥{float(rec.amount):.2f}"
                f" · {rec.date.isoformat()}）"
            ),
        }
    except _Abort as abort:
        return abort.response


# ── 第 1 步：取记录与显式字段 ──────────────────────────────────────────


async def _load_record(db: AsyncSession, user_id: int, record_id: int) -> Record:
    """按 id + 账本作用域 + 写权限取记录。"""
    rec = (await db.execute(
        select(Record).where(Record.id == record_id, Record.status == 1)
    )).scalars().first()
    if rec is None:
        raise _Abort(_error("记录不存在"))
    scope = await resolve_ledger_scope(db, user_id, getattr(rec, "ledger_id", None))
    if not can_write_record(scope, rec):
        raise _Abort(_error("记录不存在"))
    return rec


async def _load_category(db: AsyncSession, category_id: int | None):
    if category_id is None:
        return None
    return (await db.execute(
        select(Category).where(Category.id == category_id)
    )).scalars().first()


def _explicit_fields(body: BookkeepingAmendIn) -> _Fields:
    """显式字段优先收集。

    金额统一 Decimal：float 直接赋给 Numeric 列会写入二进制精度垃圾
    （0.1 → 0.1000000000000000055511）。
    """
    fields = _Fields()
    if body.amount is not None:
        fields.amount = bk_norm.to_decimal(body.amount)
    fields.category_id = body.category_id
    if body.date:
        try:
            fields.date = date.fromisoformat(body.date)
        except ValueError:
            raise _Abort(_error("日期格式应为 yyyy-MM-dd"))
    fields.remark = body.remark
    return fields


# ── 第 2 步：message 解析链取增量字段（只填空缺）──────────────────────


async def _merge_from_message(
    db: AsyncSession, user_id: int, record_id: int,
    message: str, fields: _Fields, ledger_id: int | None = None,
) -> None:
    """这条路径会调 LLM，因此必须与 POST /bookkeeping 同口径走护栏：
    取套餐 → 占并发槽 → 扣 bookkeeping 配额（见 services/guard.py）。

    P0-2 之前这里**不走配额、不走并发闸门**，认证用户可无限刷修改请求烧 token。

    配额超额按 bookkeeping 既有口径返回 HTTP 200 裸 error（不用 429）；
    并发槽超限则沿用 429（两者在 amend 里本就是不同语义，勿统一）。
    """
    msg = message.strip()
    if len(msg) > 500:
        raise _Abort(_error("消息过长，最多 500 字"))

    try:
        async with llm_guard(db, user_id, "bookkeeping"):
            if ledger_id is None:
                visibility = or_(
                    Category.user_id == user_id,
                    Category.user_id.is_(None),
                )
            else:
                visibility = (Category.ledger_id == ledger_id) | (
                    Category.ledger_id.is_(None) & Category.user_id.is_(None)
                )
            cat_rows = (await db.execute(
                select(Category).where(Category.status == 1, visibility)
            )).scalars().all()
            user_cats = [c for c in cat_rows if getattr(c, "ledger_id", None) == ledger_id and c.user_id == user_id]
            sys_cats = [c for c in cat_rows if getattr(c, "ledger_id", None) is None and c.user_id is None]

            try:
                parsed = await parse_bookkeeping(
                    ai_security.sanitize_for_prompt(msg),
                    date.today().isoformat(),
                    [c.name for c in cat_rows],
                    user_id=user_id,
                )
            except Exception:
                logger.exception(
                    "amend parse failed, user_id=%s record_id=%s", user_id, record_id
                )
                raise _Abort(_error("修改解析失败，请换个说法再试"))

            # 只取第一条「消费相关且能看出金额」的条目：修改指令针对单条记录，
            # 多笔解析结果没有落点，取首条与前端「改成45块」的交互语义一致。
            item = next(
                (i for i in parsed.items
                 if i.is_expense_related and (i.amount_raw or i.amount is not None)),
                None,
            )
            if item is None:
                return

            if fields.amount is None:
                amount = bk_norm.normalize_amount(item.amount_raw, item.amount)
                if amount is not None:
                    fields.amount = amount
            if fields.category_id is None and item.category_name:
                cat, _ = bk_alias.resolve_category(item.category_name, user_cats + sys_cats)
                if cat is not None:
                    fields.category_id = cat.id
            if fields.date is None and (item.date or item.date_expr):
                fields.date = bk_norm.normalize_date(item.date_expr, item.date, date.today())
            if fields.remark is None and item.remark:
                fields.remark = item.remark
    except ConcurrencyLimited as e:
        raise _Abort(JSONResponse(status_code=429, content=concurrency_body(e.message)))
    except QuotaExceeded as e:
        raise _Abort(_error(e.error["error"], code=e.error.get("code")))


# ── 第 3 步：校验并构造变更集 ──────────────────────────────────────────


async def _apply(
    db: AsyncSession, user_id: int, rec: Record, fields: _Fields
) -> dict:
    """只把**真的变了**的字段写进 changes，并就地更新 rec。

    ``_names`` 是内部辅助键（分类改名要显示「餐饮 → 交通」而不是 id），
    出参与 parse_json 前都会被过滤掉。
    """
    changes: dict[str, dict] = {}

    if fields.amount is not None:
        if fields.amount <= 0 or fields.amount > bk_norm.MAX_AMOUNT:
            raise _Abort(_error("金额需大于 0 且不超过 99999999.99"))
        amount = bk_norm.quantize_amount(fields.amount)
        if rec.amount != amount:
            changes["amount"] = {"from": float(rec.amount), "to": float(amount)}
            rec.amount = amount

    if fields.category_id is not None:
        record_ledger_id = getattr(rec, "ledger_id", None)
        if record_ledger_id is None:
            visibility = or_(
                Category.user_id == user_id,
                Category.user_id.is_(None),
            )
        else:
            visibility = (Category.ledger_id == record_ledger_id) | (
                Category.ledger_id.is_(None) & Category.user_id.is_(None)
            )
        cat = (await db.execute(
            select(Category).where(
                Category.id == fields.category_id,
                Category.status == 1,
                visibility,
            )
        )).scalars().first()
        if cat is None:
            raise _Abort(_error("分类不存在或不可用"))
        if cat.type != rec.type:
            raise _Abort(_error("分类类型与原记录收支类型不一致"))
        if cat.id != rec.category_id:
            old_cat = await _load_category(db, rec.category_id)
            changes["categoryId"] = {"from": rec.category_id, "to": cat.id}
            changes.setdefault("_names", {})["categoryId"] = {
                "from": old_cat.name if old_cat else str(rec.category_id),
                "to": cat.name,
            }
            rec.category_id = cat.id

    if fields.date is not None and fields.date != rec.date:
        changes["recordDate"] = {
            "from": rec.date.isoformat(), "to": fields.date.isoformat(),
        }
        rec.date = fields.date

    if fields.remark is not None:
        remark = fields.remark[:200] or None
        if (remark or "") != (rec.remark or ""):
            changes["remark"] = {"from": rec.remark, "to": remark}
            rec.remark = remark

    return changes


# ── 第 4 步：审计日志 ──────────────────────────────────────────────────


async def _find_parent_log(
    db: AsyncSession, user_id: int, record_id: int
) -> AiBookkeepingLog | None:
    """反查这条记录由哪次记账产生。

    record_ids 是 JSON 列，SQL 无法直接 WHERE，只能在最近若干条里 Python 侧匹配。
    找不到返回 None —— 调用方按「无 parent」处理，不阻断修改/删除。
    """
    rows = (await db.execute(
        select(AiBookkeepingLog).where(
            AiBookkeepingLog.user_id == user_id,
            AiBookkeepingLog.action == "created",
            AiBookkeepingLog.status == 1,
        ).order_by(AiBookkeepingLog.id.desc()).limit(_PARENT_SCAN_LIMIT)
    )).scalars().all()
    return next(
        (lg for lg in rows
         if isinstance(lg.record_ids, list) and record_id in lg.record_ids),
        None,
    )


async def _write_amend_log(
    db: AsyncSession, user_id: int, record_id: int,
    body: BookkeepingAmendIn, changes: dict, ledger_id: int | None = None,
) -> None:
    """追加 action='amend' 的审计日志，parent_id 指向原记账日志。

    dedup_hash 把 changes 一起 hash 进去：同一条记录的两次**不同**修改不会被
    弱幂等窗口误判为重复，而重复提交同一变更仍可被识别。
    """
    parent_log = await _find_parent_log(db, user_id, record_id)
    amend_text = (body.message or "").strip() or f"修改记录 #{record_id}"

    await ai_crud.create_bookkeeping_log(
        db,
        request_id=ai_crud.new_id("bk"),
        user_id=user_id,
        ledger_id=ledger_id,
        session_id=parent_log.session_id if parent_log else None,
        client_msg_id=None,
        dedup_hash=hashlib.sha256(
            f"{user_id}|amend|{record_id}|"
            f"{json.dumps(changes, ensure_ascii=False, sort_keys=True, default=str)}".encode()
        ).hexdigest(),
        raw_text=amend_text[:500],
        intent="amend",
        action="amend",
        parse_json={"changes": {k: v for k, v in changes.items() if not k.startswith("_")}},
        record_ids=[record_id],
        status=1,
        parent_id=parent_log.id if parent_log else None,
    )
    await db.commit()


# ── 第 5 步：回显与出参 ────────────────────────────────────────────────


def _record_out(rec: Record) -> dict:
    return {
        "id": rec.id,
        "amount": float(rec.amount),
        "type": rec.type,
        "categoryId": rec.category_id,
        "recordDate": rec.date.isoformat(),
        "remark": rec.remark,
    }


async def _build_echo(db: AsyncSession, rec: Record, changes: dict) -> str:
    names = changes.get("_names", {}).get("categoryId", {})
    rec_cat = await _load_category(db, rec.category_id)

    parts = []
    for field, ch in changes.items():
        if field.startswith("_"):
            continue
        if field == "categoryId":
            parts.append(f"分类 {names.get('from')} → {names.get('to')}")
        elif field == "amount":
            parts.append(f"金额 ¥{ch['from']:.2f} → ¥{ch['to']:.2f}")
        elif field == "recordDate":
            parts.append(f"日期 {ch['from']} → {ch['to']}")
        else:
            parts.append(f"备注 {ch['from'] or '空'} → {ch['to'] or '空'}")

    return (
        f"已修改 #{rec.id}（{rec_cat.name if rec_cat else '其他'} "
        f"¥{float(rec.amount):.2f} · {rec.date.isoformat()}）：{'；'.join(parts)}"
    )
