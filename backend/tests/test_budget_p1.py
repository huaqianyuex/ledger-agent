"""预算模块 P1 增量测试：monthly 增强 / annual / CSV 导出 / 预警扫描与预警中心 / AI 采纳

分层口径同 test_budget.py：
- 纯函数（CSV 注入防护、BOM）；
- 真实 SQLite（扫描落库、去重、级别升级、已读、采纳映射）；
- 路由层（monthly 增强字段、annual 锚定、导出限流 429、Content-Disposition）。
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from crud import budget as budget_crud
from crud import record as record_crud
from crud import statistics as statistics_crud
from config.db_config import get_db
from main import app
from models.base import Base
from models.budget import Budget, BudgetAlertLog, BudgetItem
from models.category import Category
from models.record import Record
from models.user import User
from services import budget as budget_service
from services import statistics as statistics_service
from utils import auth as auth_utils
from utils.auth import get_current_user


# ── 1. CSV 组装纯函数 ───────────────────────────────────────────────────────

def _row(rid, d, rtype, amount, remark=None, cname=None, cid=1):
    record = SimpleNamespace(id=rid, date=d, type=rtype, amount=Decimal(str(amount)),
                             remark=remark)
    category = SimpleNamespace(name=cname) if cname else None
    return record, category


class TestCsvExport:
    def test_bom_and_header(self):
        content, filename = statistics_service.export_records_csv(
            [_row(1, date(2026, 11, 5), 0, "15.5", "午饭", "餐饮")],
            2026, 11,
        )
        assert content.startswith("\ufeff")
        assert "账单ID,日期,类型,分类,金额,备注" in content
        assert "1,2026-11-05,支出,餐饮,15.50,午饭" in content
        assert filename == "records_2026-11.csv"

    def test_all_scope_filename(self):
        _, filename = statistics_service.export_records_csv([], None, None)
        assert filename == "records_all.csv"

    def test_income_type_label(self):
        content, _ = statistics_service.export_records_csv(
            [_row(2, date(2026, 11, 1), 1, "12000", None, "工资")], 2026, 11,
        )
        assert "收入,工资,12000.00," in content

    def test_missing_category_falls_back(self):
        content, _ = statistics_service.export_records_csv(
            [_row(3, date(2026, 11, 2), 0, "9", None, None)], 2026, 11,
        )
        assert ",其他,9.00," in content

    @pytest.mark.parametrize("payload", ["=1+1", "+8613800000000", "-2", "@cmd", "\tcmd"])
    def test_formula_injection_neutralized(self, payload):
        """OWASP CSV 注入：公式前缀开头必须前置单引号"""
        content, _ = statistics_service.export_records_csv(
            [_row(4, date(2026, 11, 2), 0, "1", payload, "餐饮")], 2026, 11,
        )
        assert f"'{payload}" in content

    def test_normal_dash_not_escaped(self):
        """普通文案中的 '-' 不在行首不受影响（只防单元格首字符）"""
        content, _ = statistics_service.export_records_csv(
            [_row(5, date(2026, 11, 2), 0, "1", "地铁-通勤", "交通")], 2026, 11,
        )
        assert "地铁-通勤" in content


# ── 2. 真实 SQLite：预警扫描与采纳 ───────────────────────────────────────────


@pytest_asyncio.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=[
            Budget.__table__, BudgetItem.__table__, Category.__table__,
            Record.__table__, User.__table__,   # 扫描任务 JOIN users 过滤禁用用户
            BudgetAlertLog.__table__,           # 预警留痕
        ])
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        # 主角用户（扫描任务的 JOIN 过滤要求 users.status=1）
        session.add(User(id=1, username="u1", password="x", role=0, status=1))
        await session.commit()
        yield session
    await engine.dispose()


async def _seed(db, with_alert_log_table=False):
    db.add_all([
        Category(id=1, user_id=None, name="餐饮", type=0, sort_order=1, status=1),
        Category(id=2, user_id=1, name="日用", type=0, sort_order=2, status=1),
        Category(id=3, user_id=None, name="日用", type=0, sort_order=3, status=1),  # 同名系统预设
    ])
    await db.commit()


class TestAlertScanRealDb:
    @pytest.mark.asyncio
    async def test_scan_creates_alerts_and_dedupes(self, db):
        """触达 80% 生成提醒；重复扫描去重（created=0 不刷屏）"""
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("1000"), None, [])
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("850"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()

        first = await budget_service.scan_budget_alerts(db)
        assert first["budgets"] == 1 and first["created"] == 1 and first["failed"] == 0
        second = await budget_service.scan_budget_alerts(db)
        assert second["created"] == 0

        result = await budget_crud.list_user_alerts(db, 1)
        assert result["total"] == 1
        rows = result["rows"]
        assert rows[0].item_id == 0 and rows[0].alert_level == 1
        assert rows[0].message.startswith("总预算")

    @pytest.mark.asyncio
    async def test_level_upgrade_creates_new_row(self, db):
        """接近(1) → 超支(2)：级别升级自然产生新行，旧行保留（审计）"""
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("1000"), None, [])
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("850"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()
        await budget_service.scan_budget_alerts(db)

        rec = (await db.execute(__import__("sqlalchemy").select(Record))).scalars().first()
        rec.amount = Decimal("1200")
        await db.commit()
        summary = await budget_service.scan_budget_alerts(db)
        assert summary["created"] == 1

        result = await budget_crud.list_user_alerts(db, 1)
        assert result["total"] == 2
        levels = {log.alert_level for log in result["rows"]}
        assert levels == {1, 2}

    @pytest.mark.asyncio
    async def test_disabled_user_skipped(self, db):
        """禁用用户的预算不产生提醒（避免积压永不阅读的通知）"""
        from models.user import User
        db.add_all([
            User(id=9, username="disabled", password="x", role=0, status=0),
            Category(id=1, user_id=None, name="餐饮", type=0, sort_order=1, status=1),
        ])
        await db.commit()
        await budget_crud.upsert_budget(db, 9, 2026, 11, Decimal("100"), None, [])
        db.add(Record(user_id=9, category_id=1, type=0, amount=Decimal("200"),
                      date=date(2026, 11, 5), status=1))
        await db.commit()
        summary = await budget_service.scan_budget_alerts(db)
        assert summary["budgets"] == 0 and summary["created"] == 0

    @pytest.mark.asyncio
    async def test_mark_read_and_cross_user_404(self, db):
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("1000"), None, [])
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("900"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()
        await budget_service.scan_budget_alerts(db)
        alert = (await budget_crud.list_user_alerts(db, 1))["rows"][0]

        from fastapi import HTTPException
        with pytest.raises(HTTPException):
            await budget_crud.mark_alert_read(db, 2, alert.id)      # 他人 404
        await budget_crud.mark_alert_read(db, 1, alert.id)
        assert alert.read_status == 1

        count = await budget_crud.mark_all_alerts_read(db, 1)
        assert count == 0                                            # 已无未读

    @pytest.mark.asyncio
    async def test_soft_delete_budget_clears_alerts(self, db):
        """删除预算连带清预警：UPSERT 复用行后旧预警不得串周期"""
        budget = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("1000"), None, [])
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("900"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()
        await budget_service.scan_budget_alerts(db)
        assert (await budget_crud.list_user_alerts(db, 1))["total"] == 1

        await budget_crud.soft_delete_budget(db, 1, budget.id)
        assert (await budget_crud.list_user_alerts(db, 1))["total"] == 0


class TestAdoptAiBudgetRealDb:
    @pytest.mark.asyncio
    async def test_adopt_maps_user_category_over_system(self, db):
        """同名分类：用户自定义优先于系统预设"""
        await _seed(db)
        from schemas.budget import BudgetAdoptIn
        out = await budget_service.adopt_ai_budget(db, 1, BudgetAdoptIn(**{
            "year": 2026, "month": 11, "monthlyBudget": 2000,
            "items": [{"category": "日用", "limit": 500},
                      {"category": "餐饮", "limit": 800}],
        }))
        assert out["totalAmount"] == Decimal("2000")
        assert out["unmatchedCategories"] == []
        cat_ids = {item["categoryId"] for item in out["items"]}
        assert 2 in cat_ids          # id=2 是用户自定义「日用」
        assert 1 in cat_ids          # id=1 系统预设「餐饮」

    @pytest.mark.asyncio
    async def test_adopt_reports_unmatched(self, db):
        """LLM 输出的未知分类跳过并回告，不影响其余落库"""
        await _seed(db)
        from schemas.budget import BudgetAdoptIn
        out = await budget_service.adopt_ai_budget(db, 1, BudgetAdoptIn(**{
            "year": 2026, "month": 11, "monthlyBudget": 2000,
            "items": [{"category": "宠物美容", "limit": 300},
                      {"category": "餐饮", "limit": 800}],
        }))
        assert out["unmatchedCategories"] == ["宠物美容"]
        assert len(out["items"]) == 1

    @pytest.mark.asyncio
    async def test_adopt_all_unmatched_400(self, db):
        """全部未匹配且未设总额 → 400，避免生成空预算"""
        await _seed(db)
        from fastapi import HTTPException
        from schemas.budget import BudgetAdoptIn
        with pytest.raises(HTTPException) as e:
            await budget_service.adopt_ai_budget(db, 1, BudgetAdoptIn(**{
                "year": 2026, "month": 11, "monthlyBudget": 0,
                "items": [{"category": "不存在", "limit": 100}],
            }))
        assert e.value.status_code == 400


# ── 3. 路由层 ───────────────────────────────────────────────────────────────

class FakeDB:
    async def commit(self):
        return None

    async def rollback(self):
        return None

    async def refresh(self, obj):
        return None

    async def execute(self, *args, **kwargs):
        raise AssertionError("测试未 monkeypatch 的查询不应触库")


@pytest.fixture()
def client(monkeypatch):
    async def _override_get_db():
        yield FakeDB()

    async def _fake_get_user(db, user_id):
        return SimpleNamespace(id=user_id, role=0, status=1)

    monkeypatch.setattr(auth_utils, "get_user_by_id", _fake_get_user)
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


class TestMonthlyEnhanced:
    def test_new_fields_present(self, client, monkeypatch):
        """/monthly 增强字段：savingsRate / expenseMomPct / expenseYoyPct（向后兼容）"""
        fixed = date(2026, 11, 15)
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: fixed)}))
        # 当月/上月/去年同期：收入 10000，支出 5000 / 4000 / 8000
        async def _summary(db, user_id, year, month):
            if (year, month) == (2026, 11):
                return Decimal("10000"), Decimal("5000")
            if (year, month) == (2026, 10):
                return Decimal("9000"), Decimal("4000")
            return Decimal("9000"), Decimal("8000")            # 2025-11 去年同期

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        resp = client.get("/api/statistics/monthly?year=2026&month=11")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["totalIncome"] == 10000 and data["balance"] == 5000   # 既有字段不动
        assert data["savingsRate"] == 50.0
        assert data["expenseMomPct"] == 25.0                              # (5000-4000)/4000
        assert data["expenseYoyPct"] == -37.5                             # (5000-8000)/8000

    def test_null_growth_when_no_base(self, client, monkeypatch):
        """上月/去年同期无支出 → null（前端展示「—」，勿当 0）"""
        async def _summary(db, user_id, year, month):
            if (year, month) == (2026, 11):
                return Decimal("10000"), Decimal("5000")
            return Decimal("0"), Decimal("0")

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        resp = client.get("/api/statistics/monthly?year=2026&month=11")
        data = resp.json()["data"]
        assert data["expenseMomPct"] is None and data["expenseYoyPct"] is None


class TestAnnualEndpoint:
    def test_annual_covers_full_year(self, client, monkeypatch):
        calls = []

        async def _summary(db, user_id, year, month):
            calls.append((year, month))
            return Decimal("0"), Decimal("0")

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        resp = client.get("/api/statistics/annual?year=2025")
        assert resp.status_code == 200
        assert [tuple(c) for c in calls] == [(2025, m) for m in range(1, 13)]
        assert len(resp.json()["data"]) == 12

    def test_annual_requires_year(self, client):
        assert client.get("/api/statistics/annual").status_code == 422


class TestExportEndpoint:
    def test_export_csv_file(self, client, monkeypatch):
        async def _rows(db, user_id, year, month):
            assert (year, month) == (2026, 11)
            return [_row(1, date(2026, 11, 5), 0, "15.5", "午饭", "餐饮")]

        monkeypatch.setattr(record_crud, "get_records_for_export", _rows)
        resp = client.get("/api/statistics/export?year=2026&month=11")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/csv")
        assert 'filename="records_2026-11.csv"' in resp.headers["content-disposition"]
        body = resp.content.decode("utf-8")
        assert body.startswith("\ufeff") and "支出,餐饮,15.50,午饭" in body

    def test_export_rate_limited_429(self, client, monkeypatch):
        """第 7 次触发 429（6 次/分钟），且响应是信封口径"""
        async def _rows(db, user_id, year, month):
            return []

        monkeypatch.setattr(record_crud, "get_records_for_export", _rows)
        for _ in range(6):
            resp = client.get("/api/statistics/export?year=2026&month=11")
            assert resp.status_code == 200
        limited = client.get("/api/statistics/export?year=2026&month=11")
        assert limited.status_code == 429
        assert limited.json()["code"] == 429

    def test_export_failure_refunds_quota(self, client, monkeypatch):
        """生成失败 refund：失败不占配额，下一次仍可用"""
        from fastapi import HTTPException

        async def _rows(db, user_id, year, month):
            raise HTTPException(status_code=404, detail="记录不存在")

        monkeypatch.setattr(record_crud, "get_records_for_export", _rows)
        assert client.get("/api/statistics/export?year=2026&month=11").status_code == 404
        # refund 后仍有完整 6 次配额
        async def _rows_ok(db, user_id, year, month):
            return []

        monkeypatch.setattr(record_crud, "get_records_for_export", _rows_ok)
        for _ in range(6):
            assert client.get("/api/statistics/export?year=2026&month=11").status_code == 200

    def test_export_month_without_year_scope(self, client, monkeypatch):
        """仅传 month（缺 year）：参数原样透传，由 crud 按「不成对即全部导出」处理"""
        captured = {}

        async def _rows(db, user_id, year, month):
            captured.update(year=year, month=month)
            return []

        monkeypatch.setattr(record_crud, "get_records_for_export", _rows)
        resp = client.get("/api/statistics/export?month=11")
        assert resp.status_code == 200
        assert captured == {"year": None, "month": 11}


class TestAlertEndpoints:
    def test_alert_list_envelope(self, client, monkeypatch):
        async def _list(db, user_id, page, size, unread_only):
            assert unread_only is True
            return {"list": [{"id": 1, "message": "x"}], "total": 1, "page": page, "size": size}

        monkeypatch.setattr(budget_service, "get_alert_list", _list)
        resp = client.get("/api/budgets/alerts?unreadOnly=true&page=2&size=5")
        assert resp.status_code == 200
        assert resp.json()["data"]["total"] == 1

    def test_mark_read_404_passthrough(self, client, monkeypatch):
        from fastapi import HTTPException

        async def _read(db, user_id, alert_id):
            raise HTTPException(status_code=404, detail="提醒不存在")

        monkeypatch.setattr(budget_service, "mark_alert_read", _read)
        assert client.put("/api/budgets/alerts/99/read").status_code == 404

    def test_read_all(self, client, monkeypatch):
        async def _read_all(db, user_id):
            return 3

        monkeypatch.setattr(budget_service, "mark_all_alerts_read", _read_all)
        resp = client.post("/api/budgets/alerts/read-all")
        assert resp.status_code == 200 and resp.json()["data"]["count"] == 3


class TestAdoptEndpoint:
    def test_adopt_endpoint_contract(self, client, monkeypatch):
        captured = {}

        async def _adopt(db, user_id, data):
            captured["data"] = data
            return {"year": 2026, "month": 11, "unmatchedCategories": []}

        monkeypatch.setattr(budget_service, "adopt_ai_budget", _adopt)
        resp = client.post("/api/budgets/adopt-ai", json={
            "year": 2026, "month": 11, "monthlyBudget": 3000,
            "items": [{"category": "餐饮", "limit": 1200}],
        })
        assert resp.status_code == 200
        assert captured["data"].monthly_budget == Decimal("3000")
        assert captured["data"].items[0].category == "餐饮"
        assert "unmatchedCategories" in resp.json()["data"]

    def test_adopt_rejects_duplicate_category_422(self, client):
        resp = client.post("/api/budgets/adopt-ai", json={
            "year": 2026, "month": 11, "monthlyBudget": 3000,
            "items": [{"category": "餐饮", "limit": 1200},
                      {"category": "餐饮", "limit": 800}],
        })
        assert resp.status_code == 422

    def test_adopt_rejects_both_empty_422(self, client):
        resp = client.post("/api/budgets/adopt-ai", json={"year": 2026, "month": 11})
        assert resp.status_code == 422


class TestForecast:
    """下月预测（P2）：确定性线性回归的样本门槛与外推值"""

    def _month_points(self, expenses, incomes=None):
        fixed = date(2026, 11, 15)
        points = []
        for i, e in enumerate(expenses):
            m = 6 + i
            income = (incomes or [10000] * len(expenses))[i]
            points.append({
                "month": f"2026-{m:02d}",
                "totalIncome": income, "totalExpense": e,
                "balance": income - e, "expenseMomPct": None,
            })
        return points, fixed

    def test_forecast_insufficient_sample_null(self, client, monkeypatch):
        """有效支出样本 <2 → data=null（不编造预测）"""
        points, fixed = self._month_points([0, 0, 0, 500, 0, 0])
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: fixed)}))
        async def _trend(db, user_id, months, year=None, month=None):
            return points
        monkeypatch.setattr(statistics_service, "trend_summary", _trend)
        resp = client.get("/api/statistics/forecast")
        assert resp.status_code == 200 and resp.json()["data"] is None

    def test_forecast_linear_extrapolation(self, client, monkeypatch):
        """等差序列 100..600：回归斜率 100 → 下月 700；nextMonth=2026-12"""
        points, fixed = self._month_points([100, 200, 300, 400, 500, 600])
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: fixed)}))
        async def _trend(db, user_id, months, year=None, month=None):
            return points
        monkeypatch.setattr(statistics_service, "trend_summary", _trend)
        resp = client.get("/api/statistics/forecast")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["nextMonth"] == "2026-12"
        assert abs(data["predictedExpense"] - 700.0) < 0.01
        assert abs(data["predictedIncome"] - 10000.0) < 0.01
        assert data["expenseTrend"] == "up"
        assert data["basedOnMonths"] == 6
        assert data["volatility"] > 0

    def test_forecast_constant_is_flat(self, client, monkeypatch):
        """恒定支出 → 持平 + 波动为 0"""
        points, fixed = self._month_points([500] * 6)
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: fixed)}))
        async def _trend(db, user_id, months, year=None, month=None):
            return points
        monkeypatch.setattr(statistics_service, "trend_summary", _trend)
        data = client.get("/api/statistics/forecast").json()["data"]
        assert data["expenseTrend"] == "flat" and data["volatility"] == 0.0
        assert abs(data["predictedExpense"] - 500.0) < 0.01

    def test_forecast_clamped_to_2x_max(self, client, monkeypatch):
        """陡增序列外推被钳位到 2×max（防历史异常月推到荒谬值）"""
        points, fixed = self._month_points([100, 100, 100, 100, 100, 1000])
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: fixed)}))
        async def _trend(db, user_id, months, year=None, month=None):
            return points
        monkeypatch.setattr(statistics_service, "trend_summary", _trend)
        data = client.get("/api/statistics/forecast").json()["data"]
        assert data["predictedExpense"] <= 2000.0
