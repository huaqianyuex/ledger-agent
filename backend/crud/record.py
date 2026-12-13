"""记账记录数据访问层

注意：排序字段为 Record.date（旧代码误用 Record.record_time，已修正）。
"""

from datetime import date

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.category import Category
from models.record import Record
from schemas.record import RecordCreate

# 修复 B2: 移除了 delete 导入 —— 删除一律走软删 status=0，不允许物理删行


class LedgerScopeRequired(Exception):
    """记录属于家庭账本，但调用方尚未提供账本作用域。"""


def _scope_conditions(user_id: int, ledger_id: int | None) -> list:
    """个人/家庭账本的统一查询条件。"""
    if ledger_id is None:
        return [Record.ledger_id.is_(None), Record.user_id == user_id]
    return [Record.ledger_id == ledger_id]


async def _get_validated_category(
    db: AsyncSession,
    category_id: int,
    user_id: int,
    ledger_id: int | None = None,
) -> Category:
    """校验并返回当前账本可用分类。

    个人账本：系统预设 + 本人分类；
    家庭账本：系统预设 + 当前家庭分类，个人分类不可直接使用。
    """
    result = await db.execute(
        select(Category).where(Category.id == category_id, Category.status == 1)
    )
    category = result.scalar_one_or_none()
    if category is None:
        raise HTTPException(status_code=404, detail="分类不存在")
    is_system = category.ledger_id is None and category.user_id is None
    if ledger_id is None:
        allowed = is_system or (category.ledger_id is None and category.user_id == user_id)
    else:
        allowed = is_system or category.ledger_id == ledger_id
    if not allowed:
        raise HTTPException(status_code=404, detail="分类不存在")
    return category


async def get_records_by_user(
    db: AsyncSession,
    user_id: int,
    page: int = 1,
    size: int = 10,
    category_id: int | None = None,
    type_: int | None = None,
    month: str | None = None,
    ledger_id: int | None = None,
):
    """分页查询用户记账记录（按 date 倒序）

    修复 C2: ①新增 categoryId/type/month 可选筛选（API 文档列表接口参数表）
    ②LEFT JOIN categories 带出 categoryName/categoryType（库表不冗余存这两个字段，
    前端列表直接读 categoryName）③同时返回 total 供分页。
    返回 {"rows": [(Record, Category | None), ...], "total": int}
    """
    conditions = [*_scope_conditions(user_id, ledger_id), Record.status == 1]
    if category_id is not None:
        conditions.append(Record.category_id == category_id)
    if type_ is not None:
        conditions.append(Record.type == type_)
    # month 格式 yyyy-MM（router 已做正则预检），转成该月 [1号, 次月1号) 半开区间
    if month is not None:
        year, m = month.split("-")
        start = date(int(year), int(m), 1)
        end = date(int(year) + 1, 1, 1) if int(m) == 12 else date(int(year), int(m) + 1, 1)
        conditions.append(Record.date >= start)
        conditions.append(Record.date < end)

    # 修复 C2②: total 与列表用同一组筛选条件，先查总数
    total = (
        await db.execute(select(func.count(Record.id)).where(*conditions))
    ).scalar_one()

    result = await db.execute(
        select(Record, Category)
        .outerjoin(Category, Record.category_id == Category.id)
        .where(*conditions)
        # 修复 D2: 加 id desc 次级排序，同一天的多条记录分页顺序才稳定
        .order_by(Record.date.desc(), Record.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return {"rows": result.all(), "total": total}


async def get_record_with_category(db: AsyncSession, record_id: int):
    """按 ID 查单条记录 + LEFT JOIN 分类（详情接口用）

    返回 (Record | None, Category | None)；分类被物理删除时 category 为 None，
    categoryName 序列化为 null（API 文档分类模块业务规则），记录仍正常返回。
    """
    result = await db.execute(
        select(Record, Category)
        .outerjoin(Category, Record.category_id == Category.id)
        .where(Record.id == record_id)
    )
    row = result.one_or_none()
    if row is None:
        return None, None
    record, category = row
    return record, category


async def create_record(
    db: AsyncSession,
    data: RecordCreate,
    user_id: int,
    ledger_id: int | None = None,
    creator_name_snapshot: str | None = None,
) -> Record:
    """新增记账记录

    修复 A3: 签名改为 (db, data: RecordCreate, user_id)——原桩期望 ORM Record，
    router 却把 Pydantic 对象传进来，且 user_id 从未落库。现在在这里统一做
    分类校验 + type 推导 + 构造 ORM 实体。
    """
    category = await _get_validated_category(db, data.category_id, user_id, ledger_id)
    if data.type is not None and data.type != category.type:
        raise HTTPException(status_code=400, detail="账单类型与分类类型不一致")

    record = Record(
        user_id=user_id,
        ledger_id=ledger_id,
        creator_name_snapshot=creator_name_snapshot,
        category_id=data.category_id,
        type=category.type,
        amount=data.amount,
        date=data.date,
        remark=data.remark,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)  # 回读自增 id 和 created_at/updated_at
    return record


async def create_records_batch(
    db: AsyncSession,
    rows: list[RecordCreate],
    user_id: int,
    ledger_id: int | None = None,
    creator_name_snapshot: str | None = None,
) -> list[Record]:
    """批量新增记账记录 —— **只 flush，不 commit**。

    为什么单独加一个函数：``create_record`` 内部逐条 commit，Agent 的
    「先全量校验、再一次事务写入」语义会被打断——第 3 条校验失败时前 2 条
    已经落库，账本进入半写状态。本函数只构造实体并 flush 取 id，由调用方
    统一 commit/rollback。

    校验口径与单条完全一致（分类可用性 + type 一致性），任一失败抛
    HTTPException，调用方负责 rollback。
    """
    records: list[Record] = []
    for data in rows:
        category = await _get_validated_category(db, data.category_id, user_id, ledger_id)
        if data.type is not None and data.type != category.type:
            raise HTTPException(status_code=400, detail="账单类型与分类类型不一致")
        records.append(
            Record(
                user_id=user_id,
                ledger_id=ledger_id,
                creator_name_snapshot=creator_name_snapshot,
                category_id=data.category_id,
                type=category.type,
                amount=data.amount,
                date=data.date,
                remark=data.remark,
            )
        )
    db.add_all(records)
    await db.flush()
    return records


async def update_record(
    db: AsyncSession,
    record_id: int,
    user_id: int,
    *,
    ledger_id: int | None = None,
    allow_owner: bool = False,
    **fields,
) -> Record:
    """按需更新记账记录。

    个人账本仅本人可改；家庭账本默认仅创建人可改，Owner 可传 allow_owner=True。
    """
    result = await db.execute(select(Record).where(Record.id == record_id))
    record = result.scalar_one_or_none()
    if record is None or record.status != 1:
        raise HTTPException(status_code=404, detail="记录不存在")
    if ledger_id is None:
        if getattr(record, "ledger_id", None) is not None:
            raise LedgerScopeRequired()
        if record.user_id != user_id:
            raise HTTPException(status_code=404, detail="记录不存在")
    else:
        if record.ledger_id != ledger_id:
            raise HTTPException(status_code=404, detail="记录不存在")
        if not allow_owner and record.user_id != user_id:
            raise HTTPException(status_code=403, detail="只能修改自己创建的账单")

    new_category_id = fields.get("category_id")
    category = None
    if new_category_id is not None:
        category = await _get_validated_category(db, new_category_id, user_id, ledger_id)

    if fields.get("type") is not None:
        # 只改 type 时也要按当前分类校验，不能绕过分类的收支语义。
        if category is None:
            category = await _get_validated_category(db, record.category_id, user_id, ledger_id)
        if fields["type"] != category.type:
            raise HTTPException(status_code=400, detail="账单类型与分类类型不一致")

    # 改了分类且未显式传 type：沿用新分类的类型，保证收支归类一致。
    if category is not None and fields.get("type") is None:
        fields["type"] = category.type

    # 修复 A4 配套: fields 为空 dict 时直接返回现值，不发无效 UPDATE
    if fields:
        # updated_at 由 TimestampMixin 的 onupdate=func.now() 对 Core update 同样生效，无需手动填
        await db.execute(update(Record).where(Record.id == record_id).values(**fields))
        await db.commit()
        result = await db.execute(select(Record).where(Record.id == record_id))
        record = result.scalar_one()
    return record


async def soft_delete_record(
    db: AsyncSession,
    record_id: int,
    user_id: int,
    *,
    ledger_id: int | None = None,
    allow_owner: bool = False,
):
    """软删除记账记录（status=0），权限口径同 update_record。"""
    result = await db.execute(select(Record).where(Record.id == record_id))
    record = result.scalar_one_or_none()
    if record is None or record.status != 1:
        raise HTTPException(status_code=404, detail="记录不存在")
    if ledger_id is None:
        if getattr(record, "ledger_id", None) is not None:
            raise LedgerScopeRequired()
        if record.user_id != user_id:
            raise HTTPException(status_code=404, detail="记录不存在")
    else:
        if record.ledger_id != ledger_id:
            raise HTTPException(status_code=404, detail="记录不存在")
        if not allow_owner and record.user_id != user_id:
            raise HTTPException(status_code=403, detail="只能删除自己创建的账单")

    await db.execute(update(Record).where(Record.id == record_id).values(status=0))
    await db.commit()


async def get_records_for_export(
    db: AsyncSession, user_id: int,
    year: int | None = None, month: int | None = None,
    ledger_id: int | None = None,
):
    """导出用全量查询（不分页）：JOIN 分类名，按日期升序

    year/month 都传时限定该月（[月初, 次月初) 半开区间），都缺省导出全部
    有效记录。个人账单量级在千条级，一次拉全可接受；导出另有限流兜底
    （routers/statistics.py::export_rate_limiter）。
    """
    conditions = [*_scope_conditions(user_id, ledger_id), Record.status == 1]
    if year is not None and month is not None:
        start = date(year, month, 1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        conditions.append(Record.date >= start)
        conditions.append(Record.date < end)
    result = await db.execute(
        select(Record, Category)
        .outerjoin(Category, Record.category_id == Category.id)
        .where(*conditions)
        .order_by(Record.date.asc(), Record.id.asc())
    )
    return result.all()
