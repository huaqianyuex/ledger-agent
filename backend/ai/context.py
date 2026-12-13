"""用户财务上下文组装 — 查询 MySQL → UserFinanceContext"""

from datetime import date, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from crud.statistics import get_category_stats, get_summary


async def _get_summary(db, user_id, year, month, ledger_id=None):
    if ledger_id is None:
        return await get_summary(db, user_id, year, month)
    return await get_summary(db, user_id, year, month, ledger_id=ledger_id)


async def _get_category_stats(db, user_id, year, month, stat_type=0, ledger_id=None):
    if ledger_id is None:
        return await get_category_stats(db, user_id, year, month, stat_type)
    return await get_category_stats(db, user_id, year, month, stat_type, ledger_id=ledger_id)


async def build_user_context(db: AsyncSession, user_id: int, ledger_id: int | None = None) -> dict:
    """构建用户财务上下文，传给 LLM

    组包口径（06-AI模块.md）：
    - 当月收支汇总（get_summary，Decimal → float 仅用于 JSON 序列化展示）；
    - 当月支出 Top5 分类（get_category_stats，含占比与分类环比 trend）；
    - 上月总支出做环比（trend 由 LLM 在分析时引用）。
    """
    today = date.today()
    this_start = today.replace(day=1)
    last_end = this_start - timedelta(days=1)  # 上月最后一天
    last_start = last_end.replace(day=1)

    # ⚠️ 以下查询必须**顺序** await，不能改成 asyncio.gather 并发：
    # 这里所有查询共用同一个请求级 AsyncSession，而单个 AsyncSession 只持有一条
    # 连接，并发 execute 会互相抢占连接/driver 游标，属未定义行为（口径同
    # crud/statistics.py::get_summary 的 docstring）。历史上曾用 gather 在此并发，
    # 在并发请求下出现过结果串行错位与 "another operation is in progress" 报错，
    # 属于数据正确性问题——而本函数是 /chat、/chat/stream、/analyze/* 的公共
    # 前置步骤，错一次就污染整轮回答。
    # 顺序执行共 4 次往返（get_summary 内部已把收入/支出合并为单条 CASE WHEN），
    # 单次为走索引的月度聚合，耗时可忽略；正确性优先于这点延迟。
    (this_income, this_expense) = await _get_summary(db, user_id, today.year, today.month, ledger_id)
    (_, last_expense) = await _get_summary(db, user_id, last_start.year, last_start.month, ledger_id)
    cat_rows = await _get_category_stats(db, user_id, today.year, today.month, 0, ledger_id)
    # 分类环比（P2-3：补齐 schemas/ai.py 声明却从未填充的 trend 字段）：
    # 上月分类支出作基期，基期缺失/为 0 时 trend=None（不编造 0%）
    last_cat_rows = await _get_category_stats(
        db, user_id, last_start.year, last_start.month, 0, ledger_id
    )
    last_cat_map = {name: float(amount) for _, name, amount in last_cat_rows}

    top = []
    for _, name, amount in cat_rows[:5]:
        amt = float(amount)
        pct = round(amt / float(this_expense) * 100, 1) if this_expense else 0.0
        prev_amt = last_cat_map.get(name)
        trend = (
            round((amt - prev_amt) / prev_amt * 100, 1)
            if prev_amt is not None and prev_amt > 0 else None
        )
        top.append({"name": name, "amount": amt, "percentage": pct, "trend": trend})

    return {
        "this_month": f"{today.year}-{today.month:02d}",
        "ledger_id": ledger_id,
        "total_income": float(this_income),
        "total_expense": float(this_expense),
        "last_month_expense": float(last_expense),
        "top_categories": top,
    }


async def build_finance_block(
    db: AsyncSession, user_id: int, ledger_id: int | None = None
) -> str:
    """构建对话用财务数据块（系统查库组包，供对话 LLM 引用）

    修复「账单分析查不到数据」：/chat 与 /chat/stream 原本只给模型
    system+历史+提问，模型对用户账单一无所知，只能自保式回答
    "没查到本月数据"。本块把真实查询结果拼进 system，模型据此分析。

    - 查询失败**不返回空串**：返回「数据暂时查不到」的显式口径块。
      历史 bug 是 except 里 return ""，而本块同时承担着「禁止编造数据」这条
      强约束——DB 一抖动整条约束随空串一起消失，模型立刻恢复自由发挥并
      臆测数字。降级必须是显式的，不能靠"删掉约束"实现。
    - 本月无记录时显式写明"暂无任何记账记录"，让模型如实回答而不是臆测。
    """
    try:
        ctx = await build_user_context(db, user_id, ledger_id) if ledger_id is not None else await build_user_context(db, user_id)
    except Exception:
        # 数据不可用 ≠ 没有数据：显式告知查不到，保留「禁止编造」约束
        return (
            "\n\n[系统实时查询的用户财务数据（来自数据库，可信）]\n"
            "⚠️ 本次未能查询到用户的账本数据（数据库查询失败）。"
            "回答收支、消费分析、预算、储蓄类问题时，必须如实告知用户"
            "「暂时查不到你的账单数据，请稍后重试」；"
            "禁止编造或臆测任何金额、比例、排名。\n"
            "统计月份：（查询失败）\n"
        )
    income = float(ctx["total_income"])
    expense = float(ctx["total_expense"])

    if income == 0 and expense == 0:
        month_line = f"统计月份: {ctx['this_month']}（本月暂无任何记账记录）"
        top_line = "本月支出Top分类: （无）"
    else:
        month_line = f"统计月份: {ctx['this_month']}"
        top_line = "本月支出Top分类: " + (
            "、".join(
                f"{t['name']} ¥{t['amount']:.2f}（{t['percentage']}%）"
                for t in ctx["top_categories"]
            )
            or "（无）"
        )

    scope_line = "家庭账本" if ledger_id is not None else "个人账本"
    return (
        f"\n\n[系统实时查询的{scope_line}财务数据（来自数据库，可信）]\n"
        "回答收支、消费分析、预算、储蓄类问题时，必须以下列数据为准并引用具体数字；"
        "禁止编造或臆测任何数据；数据中不存在的信息要如实说明。\n"
        f"{month_line}\n"
        f"本月总收入: ¥{income:.2f}\n"
        f"本月总支出: ¥{expense:.2f}\n"
        f"上月总支出: ¥{float(ctx['last_month_expense']):.2f}\n"
        f"{top_line}\n"
    )
