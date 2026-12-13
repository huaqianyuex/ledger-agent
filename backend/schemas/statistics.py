"""统计相关 Pydantic 模型"""

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, computed_field


class MonthlyStatsOut(BaseModel):
    """月度收支汇总响应 — 对齐 API文档.md §四.1 / 04-业务接口规范.md §4.1

    金额用 Decimal 承载（响应序列化时由 jsonable_encoder 转数字）；
    balance 按文档口径在模型层派生，调用方无需重复计算。

    2026-11 增强（只加字段，既有字段语义不变，两端前端向后兼容）：
    savingsRate / expenseMomPct / expenseYoyPct 由 service 层查库计算后传入，
    基数缺失（上月/去年同期无支出）时为 None——前端展示「—」，勿当 0 渲染。
    """
    year: int
    month: int
    total_income: Decimal = Field(0, alias="totalIncome")
    total_expense: Decimal = Field(0, alias="totalExpense")
    savings_rate: float | None = Field(None, alias="savingsRate",
                                       description="结余率（收入-支出)/收入×100；收入为 0 时 null")
    expense_mom_pct: float | None = Field(None, alias="expenseMomPct",
                                          description="支出环比；上月支出为 0 时 null")
    expense_yoy_pct: float | None = Field(None, alias="expenseYoyPct",
                                          description="支出同比；去年同期支出为 0 时 null")

    model_config = ConfigDict(populate_by_name=True)

    @computed_field(alias="balance")
    @property
    def balance(self) -> Decimal:
        return self.total_income - self.total_expense


class CategoryStatisticsOut(BaseModel):
    """分类统计项 — 对齐 API文档.md §4.2 CategoryStatisticsVO

    字段口径：categoryId / categoryName / amount / percentage，
    percentage 由路由层计算（amount / 该类型总金额 * 100，保留一位小数）；
    金额用 Decimal 承载，响应时由 jsonable_encoder 转数字。
    """
    category_id: int = Field(..., alias="categoryId")
    category_name: str = Field(..., alias="categoryName")
    amount: Decimal = Field(0, alias="amount")
    percentage: float = 0

    model_config = ConfigDict(populate_by_name=True)


class TrendPointOut(BaseModel):
    """收支趋势单点 — GET /statistics/trend 出参（服务端统一口径，取代前端 N+1 拼接）

    month 为 "yyyy-MM" 字符串；expenseMomPct =（本月支出-上月支出)/上月支出×100，
    保留一位小数；上月支出为 0（或首月无上月数据）时为 None——前端展示「—」，
    **不要**改成 0（0% 会被误读为「与上月持平」）。
    """
    month: str = Field(..., description="统计月份 yyyy-MM")
    total_income: Decimal = Field(0, alias="totalIncome")
    total_expense: Decimal = Field(0, alias="totalExpense")
    balance: Decimal = Field(0, description="结余 = 收入 - 支出")
    expense_mom_pct: float | None = Field(None, alias="expenseMomPct",
                                          description="支出环比百分比；上月支出为 0 时 null")

    model_config = ConfigDict(populate_by_name=True)


class ForecastOut(BaseModel):
    """下月收支预测 — GET /statistics/forecast 出参（P2，确定性线性回归）

    预测是**参考值不是承诺**：样本不足（有效支出样本 <2）时接口返回 data=null，
    前端展示「样本不足」而不是编造数字。predicted* 保留 1 位小数。
    """
    next_month: str = Field(..., alias="nextMonth", description="预测月份 yyyy-MM")
    predicted_income: Decimal = Field(0, alias="predictedIncome",
                                      description="下月收入预测（线性回归 + 上限截断）")
    predicted_expense: Decimal = Field(0, alias="predictedExpense",
                                       description="下月支出预测（线性回归 + 上限截断）")
    predicted_balance: Decimal = Field(0, alias="predictedBalance")
    based_on_months: int = Field(..., alias="basedOnMonths", description="参与回归的月数")
    expense_trend: str = Field("flat", alias="expenseTrend",
                               description="up/down/flat（按回归斜率相对均值判定）")
    volatility: float = Field(0, description="支出月度波动幅度（标准差/均值×100，一位小数）")

    model_config = ConfigDict(populate_by_name=True)
