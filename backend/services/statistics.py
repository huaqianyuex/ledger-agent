"""统计 service — 月度汇总、趋势与分类占比

占比是业务口径（``amount / 该类型总额 × 100``，保留一位小数，见 API 文档 §4.2），
原先写在路由里；金额一律在 Python 层用 Decimal 运算，不交给 SQL 做除法。
"""

from datetime import date
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from crud import statistics as statistics_crud
from schemas.statistics import (
    CategoryStatisticsOut, ForecastOut, MonthlyStatsOut, TrendPointOut,
)


def _growth_pct(current: Decimal, base: Decimal) -> float | None:
    """增长率百分比（一位小数）；基数 ≤0 时返回 None（无基期数据，不编造 0%）"""
    if base <= 0:
        return None
    return round(float((current - base) / base * 100), 1)


async def monthly_summary(
    db: AsyncSession,
    user_id: int,
    year: int,
    month: int,
    ledger_id: int | None = None,
) -> dict:
    """月度收支汇总（返回 camelCase 的 dict，Decimal 保留给 jsonable_encoder）

    2026-11 增强：附带结余率与支出环比/同比（只加字段，向后兼容）。
    额外两次顺序查询（上月、去年同期），单表索引聚合，首页开销可接受；
    同期查询仅在 year-1 ≥ 2000（路由入参下界）时执行。
    ⚠️ 顺序 await 口径同 trend_summary：单 AsyncSession 禁止并发 execute。
    """
    if ledger_id is None:
        total_income, total_expense = await statistics_crud.get_summary(db, user_id, year, month)
    else:
        total_income, total_expense = await statistics_crud.get_summary(
            db, user_id, year, month, ledger_id=ledger_id
        )

    prev_year, prev_month = (year, month - 1) if month > 1 else (year - 1, 12)
    if ledger_id is None:
        _, prev_expense = await statistics_crud.get_summary(db, user_id, prev_year, prev_month)
    else:
        _, prev_expense = await statistics_crud.get_summary(
            db, user_id, prev_year, prev_month, ledger_id=ledger_id
        )

    yoy_expense = Decimal("0")
    if year - 1 >= 2000:
        if ledger_id is None:
            _, yoy_expense = await statistics_crud.get_summary(db, user_id, year - 1, month)
        else:
            _, yoy_expense = await statistics_crud.get_summary(
                db, user_id, year - 1, month, ledger_id=ledger_id
            )

    savings_rate = (
        round(float((total_income - total_expense) / total_income * 100), 1)
        if total_income > 0 else None
    )
    return MonthlyStatsOut(
        year=year,
        month=month,
        total_income=total_income,
        total_expense=total_expense,
        savings_rate=savings_rate,
        expense_mom_pct=_growth_pct(total_expense, prev_expense),
        expense_yoy_pct=_growth_pct(total_expense, yoy_expense),
    ).model_dump(by_alias=True)


async def trend_summary(
    db: AsyncSession, user_id: int, months: int,
    end_year: int | None = None, end_month: int | None = None,
    ledger_id: int | None = None,
) -> list[dict]:
    """近 N 个月收支趋势（含终点月，按月升序），支出环比随点计算

    终点月缺省为服务器当前月；Dashboard 切历史月时以所选月为终点回看
    （前端 MonthPicker 语义）。环比锚点是序列内前一月（终点月的「上月」就是
    序列倒数第二个月），与「自然月邻居」一致——序列总是连续月份。

    实现取舍：逐月顺序调用 get_range_summary（≤12 条 SQL），而不是按
    DATE_FORMAT 分组一条 SQL——SQLite 测试库没有 DATE_FORMAT，项目测试
    覆盖 SQLite/MySQL 双后端，保持跨库兼容；N 有上限（≤12），性能可控。

    ⚠️ 必须**顺序 await**：单个 AsyncSession 只持有一条连接，并发 execute
    会互相抢占，属未定义行为（见 crud/statistics.py::get_summary 同款告诫）。
    """
    today = date.today()
    year_, month_ = (end_year, end_month) if (end_year and end_month) else (today.year, today.month)
    anchor = year_ * 12 + (month_ - 1)             # 月份绝对序号，回推用

    points = []
    prev_expense: Decimal | None = None
    for offset in range(months - 1, -1, -1):       # 从最早月到当月，环比才有前置值
        seq = anchor - offset
        year, month0 = divmod(seq, 12)
        month = month0 + 1

        if ledger_id is None:
            total_income, total_expense = await statistics_crud.get_summary(db, user_id, year, month)
        else:
            total_income, total_expense = await statistics_crud.get_summary(
                db, user_id, year, month, ledger_id=ledger_id
            )
        # 环比：上月支出为 0（无数据）时置 None，避免误读为「与上月持平」
        mom_pct = (
            _growth_pct(total_expense, prev_expense)
            if prev_expense is not None else None
        )
        prev_expense = total_expense

        points.append(TrendPointOut(
            month=f"{year}-{month:02d}",
            total_income=total_income,
            total_expense=total_expense,
            balance=total_income - total_expense,
            expense_mom_pct=mom_pct,
        ))
    return [point.model_dump(by_alias=True) for point in points]


async def category_breakdown(
    db: AsyncSession,
    user_id: int,
    year: int,
    month: int,
    type_: int,
    ledger_id: int | None = None,
) -> list[dict]:
    """分类统计：金额 + 占比，按金额降序（SQL 已排序）。

    ``model_dump(by_alias=True)`` 用 python 模式保留 Decimal——``mode="json"``
    会把它变字符串，前端无法参与算术，勿改。
    """
    if ledger_id is None:
        rows = await statistics_crud.get_category_stats(db, user_id, year, month, type_)
    else:
        rows = await statistics_crud.get_category_stats(
            db, user_id, year, month, type_, ledger_id=ledger_id
        )
    total = sum(amount for _, _, amount in rows)

    items = []
    for category_id, category_name, amount in rows:
        percentage = round(float(amount / total * 100), 1) if total else 0.0
        items.append(
            CategoryStatisticsOut(
                category_id=category_id,
                category_name=category_name,
                amount=amount,
                percentage=percentage,
            )
        )
    return [item.model_dump(by_alias=True) for item in items]


# ── CSV 导出（P1）────────────────────────────────────────────────────────────

_CSV_HEADER = ["账单ID", "日期", "类型", "分类", "金额", "备注"]

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t")


def _csv_safe(value: str) -> str:
    """CSV 公式注入防护（OWASP）：以公式前缀开头的单元格前置单引号，

    使 Excel/WPS 把它当文本渲染；普通文本原样输出（csv.writer 负责引号转义）。
    """
    if value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def export_records_csv(
    rows: list, year: int | None, month: int | None
) -> tuple[str, str]:
    """ORM 行 → CSV 文本（含 UTF-8 BOM，保证 Excel 直接打开不乱码）

    纯函数便于单测；金额保留两位小数字符串，禁 float 运算（只做 str 化）。
    """
    import csv as _csv
    from io import StringIO

    buf = StringIO()
    writer = _csv.writer(buf)
    writer.writerow(_CSV_HEADER)
    for record, category in rows:
        writer.writerow([
            record.id,
            record.date.isoformat(),
            "支出" if record.type == 0 else "收入",
            _csv_safe(category.name if category else "其他"),
            f"{record.amount:.2f}",
            _csv_safe(record.remark or ""),
        ])

    scope = f"{year}-{month:02d}" if (year is not None and month is not None) else "all"
    # BOM 让 Excel/WPS 把 UTF-8 识别为带 BOM 编码，双击打开不乱码
    return "\ufeff" + buf.getvalue(), f"records_{scope}.csv"


# ── 下月收支预测（P2，确定性线性回归，不依赖 LLM）─────────────────────────────

def _linear_next(values: list[float]) -> float | None:
    """最小二乘线性外推下一期；有效样本（>0）<2 时返回 None

    序列含 0（无记录月）时仍参与回归——记账空缺本身是趋势信息；
    外推结果钳位到 [0, 2×max]，防历史异常月把预测推到荒谬值。
    """
    valid = [v for v in values if v > 0]
    if len(valid) < 2:
        return None
    n = len(values)
    xs = list(range(1, n + 1))
    mean_x = sum(xs) / n
    mean_y = sum(values) / n
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope = (sum((xs[i] - mean_x) * (values[i] - mean_y) for i in range(n)) / denom) if denom else 0.0
    pred = mean_y + slope * ((n + 1) - mean_x)
    return max(0.0, min(pred, 2 * max(values)))


def _trend_label(values: list[float], slope: float) -> str:
    """按回归斜率相对均值判定趋势方向（±5% 带内视为持平）"""
    mean_y = sum(values) / len(values) if values else 0.0
    if mean_y <= 0:
        return "flat"
    rel = slope / mean_y
    if rel > 0.05:
        return "up"
    if rel < -0.05:
        return "down"
    return "flat"


async def forecast_next_month(
    db: AsyncSession, user_id: int, ledger_id: int | None = None
) -> dict | None:
    """下月收支预测：近 6 个月序列（复用 trend_summary）做线性回归

    样本不足时返回 None（HTTP 200 + data=null，前端显式提示「样本不足」）；
    口径与 trend 完全一致（status=1、含当月），因此当月账单也会参与回归。
    """
    points = await trend_summary(db, user_id, 6) if ledger_id is None else await trend_summary(
        db, user_id, 6, ledger_id=ledger_id
    )
    incomes = [float(p["totalIncome"]) for p in points]
    expenses = [float(p["totalExpense"]) for p in points]

    pred_income = _linear_next(incomes)
    pred_expense = _linear_next(expenses)
    if pred_income is None or pred_expense is None:
        return None

    anchor_year, anchor_month = int(points[-1]["month"][:4]), int(points[-1]["month"][5:])
    next_year, next_month = (
        (anchor_year + 1, 1) if anchor_month == 12 else (anchor_year, anchor_month + 1)
    )

    mean_e = sum(expenses) / len(expenses)
    if mean_e > 0:
        variance = sum((e - mean_e) ** 2 for e in expenses) / len(expenses)
        volatility = round((variance ** 0.5) / mean_e * 100, 1)
    else:
        volatility = 0.0

    # 回归斜率（与 _linear_next 同式）供趋势方向判定
    n = len(expenses)
    xs = list(range(1, n + 1))
    mean_x = sum(xs) / n
    mean_y = mean_e
    denom = sum((x - mean_x) ** 2 for x in xs)
    slope = (sum((xs[i] - mean_x) * (expenses[i] - mean_y) for i in range(n)) / denom) if denom else 0.0

    return ForecastOut(
        next_month=f"{next_year}-{next_month:02d}",
        predicted_income=Decimal(str(round(pred_income, 1))),
        predicted_expense=Decimal(str(round(pred_expense, 1))),
        predicted_balance=Decimal(str(round(pred_income - pred_expense, 1))),
        based_on_months=n,
        expense_trend=_trend_label(expenses, slope),
        volatility=volatility,
    ).model_dump(by_alias=True)
