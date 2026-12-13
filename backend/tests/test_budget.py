"""预算管理模块测试（P0）

三层覆盖（口径对齐 test_permissions.py / test_outbox_lease.py）：

1. **纯函数**（services/budget.py）：预警阈值边界、月份区间换算、预警文案；
2. **真实 SQLite**（aiosqlite 内存库）：UPSERT 恢复软删行、明细全量同步、
   支出聚合口径、越权 404 —— 这些是 SQL 语义，FakeDB 验证不了；
3. **路由层**（TestClient + 依赖覆写）：422 校验、未设置预算 data=null、
   管理员 403、非本人预算 404、trend 端点结构。

约定：不连真实 MySQL；SQLite 默认不启用外键强制，孤儿 category_id 可以
插入（正好用来测「分类被物理删除 → 名称回落『其他』」的 outerjoin 兜底）。
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from crud import budget as budget_crud
from crud import statistics as statistics_crud
from config.db_config import get_db
from main import app
from models.base import Base
from models.budget import Budget, BudgetAlertLog, BudgetItem
from models.category import Category
from models.record import Record
from schemas.budget import BudgetItemIn, BudgetUpdateIn, BudgetUpsertIn
from services import budget as budget_service
from utils import auth as auth_utils
from utils.auth import get_current_user


# ── 1. 纯函数：预警规则 ─────────────────────────────────────────────────────

class TestCalcProgress:
    """阈值边界：80% / 100% 的开闭区间决定 level（规则引擎的核心契约）"""

    def test_zero_limit_is_unlimited(self):
        """限额 0 = 未设限额：ratio/level 恒 0，remaining 记 0-spent"""
        ratio, level, remaining = budget_service.calc_progress(Decimal("30"), Decimal("0"))
        assert (ratio, level, remaining) == (0.0, 0, Decimal("-30"))

    def test_below_threshold(self):
        assert budget_service.calc_progress(Decimal("50"), Decimal("100")) == (50.0, 0, Decimal("50"))

    def test_just_below_near_threshold(self):
        """79.9% 仍是正常级（80 为闭区间下界）"""
        ratio, level, _ = budget_service.calc_progress(Decimal("79.9"), Decimal("100"))
        assert ratio == 79.9 and level == 0

    def test_at_near_threshold(self):
        """80% 整触达「接近超支」"""
        ratio, level, remaining = budget_service.calc_progress(Decimal("80"), Decimal("100"))
        assert (ratio, level, remaining) == (80.0, 1, Decimal("20"))

    def test_at_over_threshold(self):
        """100% 整触达「已超支」"""
        ratio, level, _ = budget_service.calc_progress(Decimal("100"), Decimal("100"))
        assert (ratio, level) == (100.0, 2)

    def test_over_limit(self):
        ratio, level, remaining = budget_service.calc_progress(Decimal("150"), Decimal("100"))
        assert (ratio, level, remaining) == (150.0, 2, Decimal("-50"))

    def test_ratio_rounded_to_one_decimal(self):
        """1/3 → 33.3（与分类统计 percentage 同精度）"""
        ratio, _, _ = budget_service.calc_progress(Decimal("1"), Decimal("3"))
        assert ratio == 33.3

    def test_zero_spent(self):
        ratio, level, remaining = budget_service.calc_progress(Decimal("0"), Decimal("500"))
        assert (ratio, level, remaining) == (0.0, 0, Decimal("500"))


class TestMonthRange:
    def test_normal_month(self):
        assert budget_service.month_range(2026, 5) == (date(2026, 5, 1), date(2026, 6, 1))

    def test_december_rolls_year(self):
        assert budget_service.month_range(2026, 12) == (date(2026, 12, 1), date(2027, 1, 1))

    def test_january(self):
        assert budget_service.month_range(2026, 1) == (date(2026, 1, 1), date(2026, 2, 1))


class TestAlertMessage:
    def test_over_message(self):
        msg = budget_service.build_alert_message("餐饮", Decimal("600"), Decimal("500"), 2)
        assert "餐饮" in msg and "已超支" in msg and "600" in msg

    def test_near_message(self):
        msg = budget_service.build_alert_message(None, Decimal("4500"), Decimal("5000"), 1)
        assert "总预算" in msg and "接近超支" in msg


# ── 2. 真实 SQLite：crud 语义 ───────────────────────────────────────────────

_TABLES = [Budget.__table__, BudgetItem.__table__, Category.__table__,
           Record.__table__, BudgetAlertLog.__table__]   # 软删预算会清理预警留痕


@pytest_asyncio.fixture()
async def db():
    """独立内存库：只建预算相关四表，不连 MySQL、不碰业务库"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all, tables=_TABLES)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _seed_categories(db):
    """系统预设支出分类 ×2 / 用户私有支出分类 / 收入分类 / 禁用分类"""
    db.add_all([
        Category(id=1, user_id=None, name="餐饮", type=0, sort_order=1, status=1),
        Category(id=2, user_id=1, name="我的购物", type=0, sort_order=2, status=1),
        Category(id=3, user_id=None, name="工资", type=1, sort_order=3, status=1),
        Category(id=4, user_id=None, name="旧分类", type=0, sort_order=4, status=0),
        Category(id=5, user_id=None, name="交通", type=0, sort_order=5, status=1),
    ])
    await db.commit()


def _item(cid, amount):
    return BudgetItemIn(**{"categoryId": cid, "amount": Decimal(str(amount))})


class TestBudgetCrudRealDb:
    @pytest.mark.asyncio
    async def test_upsert_updates_same_row(self, db):
        """同月重复 POST 是覆盖而非新增：uk(user_id, year, month) 只允许一行"""
        b1 = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        b2 = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("6000"), "改了", [])
        assert b1.id == b2.id and b2.total_amount == Decimal("6000") and b2.note == "改了"

    @pytest.mark.asyncio
    async def test_upsert_restores_soft_deleted(self, db):
        """软删后重建必须恢复原行（软删行占唯一键，insert 会撞 uk）"""
        b1 = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        await budget_crud.soft_delete_budget(db, 1, b1.id)
        assert b1.status == 0
        b2 = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("7000"), None, [])
        assert b2.id == b1.id and b2.status == 1 and b2.total_amount == Decimal("7000")

    @pytest.mark.asyncio
    async def test_sync_items_full_replace(self, db):
        """明细全量同步：集合内恢复/更新、集合外软删、新增插入"""
        await _seed_categories(db)
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("0"), None,
                                        [_item(1, 500), _item(2, 300)])
        budget = await budget_crud.get_budget_by_period(db, 1, 2026, 11)
        await budget_crud.update_budget(db, 1, budget.id, Decimal("0"), None,
                                        [_item(2, 400), _item(5, 200)])
        rows = {row.category_id: row for row, _ in await budget_crud.get_active_items(db, budget.id)}
        assert set(rows) == {2, 5}
        assert rows[2].amount == Decimal("400")

        # 被换下的分类 1：软删行仍占 uk，再次加回必须是恢复而不是撞唯一键
        await budget_crud.update_budget(db, 1, budget.id, Decimal("0"), None,
                                        [_item(1, 600)])
        rows2 = {row.category_id: row for row, _ in await budget_crud.get_active_items(db, budget.id)}
        assert rows2[1].amount == Decimal("600") and set(rows2) == {1}

    @pytest.mark.asyncio
    async def test_soft_delete_cascades_items(self, db):
        await _seed_categories(db)
        budget = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None,
                                                 [_item(1, 500)])
        await budget_crud.soft_delete_budget(db, 1, budget.id)
        items = await budget_crud.get_active_items(db, budget.id)
        assert items == []

    @pytest.mark.asyncio
    async def test_get_budget_by_id_rejects_other_user(self, db):
        """水平越权：他人预算统一 404（与记录不存在不可区分，防枚举）"""
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        budget = await budget_crud.get_budget_by_period(db, 1, 2026, 11)
        with pytest.raises(HTTPException) as e:
            await budget_crud.get_budget_by_id(db, 2, budget.id)
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_get_budget_by_id_rejects_deleted(self, db):
        budget = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        await budget_crud.soft_delete_budget(db, 1, budget.id)
        with pytest.raises(HTTPException) as e:
            await budget_crud.get_budget_by_id(db, 1, budget.id)
        assert e.value.status_code == 404

    @pytest.mark.asyncio
    async def test_spent_map_counts_expense_only_active(self, db):
        """聚合口径：只算 status=1 的支出（收入与软删不计）"""
        db.add_all([
            Record(user_id=1, category_id=1, type=0, amount=Decimal("100"),
                   date=date(2026, 11, 5), status=1),
            Record(user_id=1, category_id=1, type=1, amount=Decimal("200"),
                   date=date(2026, 11, 6), status=1),      # 收入不计
            Record(user_id=1, category_id=1, type=0, amount=Decimal("50"),
                   date=date(2026, 11, 7), status=0),      # 软删不计
            Record(user_id=1, category_id=2, type=0, amount=Decimal("30.5"),
                   date=date(2026, 11, 8), status=1),
            Record(user_id=1, category_id=1, type=0, amount=Decimal("999"),
                   date=date(2026, 10, 31), status=1),     # 上月不计（半开区间）
        ])
        await db.commit()
        spent = await budget_crud.get_spent_map(db, 1, date(2026, 11, 1), date(2026, 12, 1))
        assert spent[1] == Decimal("100") and spent[2] == Decimal("30.5")

    @pytest.mark.asyncio
    async def test_category_validation(self, db):
        await _seed_categories(db)
        with pytest.raises(HTTPException) as income_err:      # 收入分类 → 400
            await budget_crud._get_validated_expense_category(db, 3, 1)
        assert income_err.value.status_code == 400
        with pytest.raises(HTTPException) as disabled_err:    # 禁用分类 → 404
            await budget_crud._get_validated_expense_category(db, 4, 1)
        assert disabled_err.value.status_code == 404
        with pytest.raises(HTTPException) as owner_err:       # 他人私有分类 → 404
            await budget_crud._get_validated_expense_category(db, 2, 99)
        assert owner_err.value.status_code == 404
        await budget_crud._get_validated_expense_category(db, 1, 1)   # 系统预设放行
        await budget_crud._get_validated_expense_category(db, 2, 1)   # 本人私有放行


# ── 3. 服务层：执行视图组装（真实 SQLite）────────────────────────────────────

class TestBudgetServiceRealDb:
    @pytest.mark.asyncio
    async def test_view_none_when_no_budget(self, db):
        assert await budget_service.get_budget_view(db, 1, 2026, 11) is None

    @pytest.mark.asyncio
    async def test_view_null_after_delete(self, db):
        """软删后的月份回到「未设置」态，而不是返回已删视图"""
        budget = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        await budget_crud.soft_delete_budget(db, 1, budget.id)
        assert await budget_service.get_budget_view(db, 1, 2026, 11) is None

    @pytest.mark.asyncio
    async def test_view_with_progress_and_alert_levels(self, db):
        """总预算 1000 + 餐饮限额 500，餐饮实际花 400 → 分类级 level=1（80% 整触达）"""
        await _seed_categories(db)
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("400"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("1000"), None, [_item(1, 500)])

        view = await budget_service.get_budget_view(db, 1, 2026, 11)
        assert view["totalAmount"] == Decimal("1000")
        assert view["totalSpent"] == Decimal("400")
        assert view["totalRatio"] == 40.0 and view["totalLevel"] == 0
        assert view["totalRemaining"] == Decimal("600")
        assert view["itemTotalBudget"] == Decimal("500")
        item = view["items"][0]
        assert item["categoryName"] == "餐饮"
        assert item["spent"] == Decimal("400") and item["ratio"] == 80.0
        assert item["level"] == 1 and item["remaining"] == Decimal("100")

    @pytest.mark.asyncio
    async def test_view_items_only_budget_no_total_level(self, db):
        """totalAmount=0（仅分类预算）：总额级 progress 恒 0，不误报预警"""
        await _seed_categories(db)
        db.add(Record(user_id=1, category_id=1, type=0, amount=Decimal("400"),
                      date=date(2026, 11, 10), status=1))
        await db.commit()
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("0"), None, [_item(1, 500)])
        view = await budget_service.get_budget_view(db, 1, 2026, 11)
        assert (view["totalRatio"], view["totalLevel"], view["totalRemaining"]) == (0.0, 0, Decimal("0"))
        assert view["items"][0]["level"] == 1        # 分类级预警照常生效

    @pytest.mark.asyncio
    async def test_view_category_name_fallback(self, db):
        """分类事后消失（生产 FK RESTRICT 挡住物理删，此为数据异常兜底）：
        outerjoin 取不到分类时名称回落「其他」，进度照常返回"""
        await _seed_categories(db)
        await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("0"), None, [_item(1, 100)])
        budget = await budget_crud.get_budget_by_period(db, 1, 2026, 11)
        row, _ = (await budget_crud.get_active_items(db, budget.id))[0]
        row.category_id = 999          # 制造孤儿明细（绕过写入校验，模拟异常数据）
        await db.commit()

        view = await budget_service.get_budget_view(db, 1, 2026, 11)
        assert view["items"][0]["categoryName"] == "其他"

    @pytest.mark.asyncio
    async def test_service_upsert_returns_camel_view(self, db):
        await _seed_categories(db)
        out = await budget_service.upsert_budget(
            db, 1, BudgetUpsertIn(**{"year": 2026, "month": 11,
                                     "totalAmount": 1000,
                                     "items": [{"categoryId": 1, "amount": 500}]})
        )
        assert out["id"] > 0 and out["items"][0]["categoryId"] == 1

    @pytest.mark.asyncio
    async def test_service_update_404_for_other_user(self, db):
        budget = await budget_crud.upsert_budget(db, 1, 2026, 11, Decimal("5000"), None, [])
        body = BudgetUpdateIn(**{"totalAmount": 100, "items": []})
        with pytest.raises(HTTPException):
            await budget_service.update_budget(db, 2, budget.id, body)


# ── 4. 路由层：契约与权限 ───────────────────────────────────────────────────

class FakeDB:
    """假 AsyncSession：未打桩的查询一律失败，防止测试偷偷触库"""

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
    app.dependency_overrides[get_current_user] = lambda: 1   # 登录态：固定 user_id=1
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


class TestBudgetRouter:
    def test_get_budget_null_when_unset(self, client, monkeypatch):
        """未设置预算 data=null（200，不是 404）——前端引导页的判据"""
        async def _none(db, user_id, year, month):
            return None

        monkeypatch.setattr(budget_service, "get_budget_view", _none)
        resp = client.get("/api/budgets?year=2026&month=11")
        assert resp.status_code == 200
        assert resp.json()["data"] is None

    def test_get_budget_view(self, client, monkeypatch):
        async def _view(db, user_id, year, month):
            return {"year": 2026, "month": 11, "items": []}

        monkeypatch.setattr(budget_service, "get_budget_view", _view)
        resp = client.get("/api/budgets?year=2026&month=11")
        assert resp.json()["data"]["month"] == 11

    def test_current_endpoint(self, client, monkeypatch):
        async def _view(db, user_id, year, month):
            return {"year": year, "month": month}

        monkeypatch.setattr(budget_service, "get_budget_view", _view)
        resp = client.get("/api/budgets/current")
        assert resp.status_code == 200 and "year" in resp.json()["data"]

    def test_post_success(self, client, monkeypatch):
        captured = {}

        async def _upsert(db, user_id, data):
            captured["user_id"] = user_id
            captured["data"] = data
            return {"year": data.year, "month": data.month}

        monkeypatch.setattr(budget_service, "upsert_budget", _upsert)
        resp = client.post("/api/budgets", json={
            "year": 2026, "month": 11, "totalAmount": 5000,
            "items": [{"categoryId": 1, "amount": 1500}],
        })
        assert resp.status_code == 200
        assert captured["user_id"] == 1
        assert captured["data"].total_amount == Decimal("5000")
        assert captured["data"].items[0].category_id == 1

    def test_post_rejects_both_empty_422(self, client):
        resp = client.post("/api/budgets", json={"year": 2026, "month": 11})
        assert resp.status_code == 422

    def test_post_rejects_duplicate_category_422(self, client):
        resp = client.post("/api/budgets", json={
            "year": 2026, "month": 11, "totalAmount": 1000,
            "items": [{"categoryId": 1, "amount": 100}, {"categoryId": 1, "amount": 200}],
        })
        assert resp.status_code == 422

    def test_post_rejects_over_max_amount_422(self, client):
        resp = client.post("/api/budgets", json={
            "year": 2026, "month": 11, "totalAmount": 100000000,   # > 99999999.99
        })
        assert resp.status_code == 422

    def test_post_rejects_bad_month_422(self, client):
        resp = client.post("/api/budgets", json={"year": 2026, "month": 13, "totalAmount": 100})
        assert resp.status_code == 422

    def test_put_success_ignores_period(self, client, monkeypatch):
        async def _update(db, user_id, budget_id, data):
            assert not hasattr(data, "year") or data.year is None  # PUT 无年月字段
            return {"id": budget_id, "year": 2026, "month": 11}

        monkeypatch.setattr(budget_service, "update_budget", _update)
        resp = client.put("/api/budgets/5", json={"totalAmount": 800, "items": []})
        assert resp.status_code == 200 and resp.json()["data"]["id"] == 5

    def test_put_404_when_not_owner(self, client, monkeypatch):
        """非本人预算：service 抛 404，路由透传"""
        async def _update(db, user_id, budget_id, data):
            raise HTTPException(status_code=404, detail="预算不存在")

        monkeypatch.setattr(budget_service, "update_budget", _update)
        resp = client.put("/api/budgets/5", json={"totalAmount": 800, "items": []})
        assert resp.status_code == 404

    def test_delete_success(self, client, monkeypatch):
        called = {}

        async def _delete(db, user_id, budget_id):
            called.update(user_id=user_id, budget_id=budget_id)

        monkeypatch.setattr(budget_service, "delete_budget", _delete)
        resp = client.delete("/api/budgets/5")
        assert resp.status_code == 200 and called == {"user_id": 1, "budget_id": 5}

    def test_admin_forbidden_403(self, client, monkeypatch):
        """管理员不得使用用户侧预算功能（get_current_regular_user 矩阵）"""
        async def _fake_get_user(db, user_id):
            return SimpleNamespace(id=user_id, role=1, status=1)

        monkeypatch.setattr(auth_utils, "get_user_by_id", _fake_get_user)
        resp = client.get("/api/budgets/current")
        assert resp.status_code == 403

    def test_progress_endpoint(self, client, monkeypatch):
        async def _view(db, user_id, budget_id):
            return {"id": budget_id, "items": []}

        monkeypatch.setattr(budget_service, "get_budget_view_by_id", _view)
        resp = client.get("/api/budgets/5/progress")
        assert resp.status_code == 200 and resp.json()["data"]["id"] == 5


class TestTrendRouter:
    def test_months_out_of_range_422(self, client):
        assert client.get("/api/statistics/trend?months=13").status_code == 422
        assert client.get("/api/statistics/trend?months=0").status_code == 422

    def test_trend_structure_and_mom(self, client, monkeypatch):
        """月份序列升序含当月；环比 =（本月-上月）/上月；零支出月 mom=null"""
        fixed = date(2026, 11, 15)

        class _date:
            @classmethod
            def today(cls):
                return fixed

        monkeypatch.setattr("services.statistics.date", _date)

        # 2026-06..2026-11 支出：0, 100, 0, 300, 200, 400
        expenses = {6: 0, 7: 100, 8: 0, 9: 300, 10: 200, 11: 400}

        async def _summary(db, user_id, year, month):
            return Decimal("1000"), Decimal(str(expenses[month]))

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        resp = client.get("/api/statistics/trend?months=6")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert [p["month"] for p in data] == [
            "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"
        ]
        assert data[0]["expenseMomPct"] is None                    # 首月无前置
        assert data[1]["expenseMomPct"] is None                    # 上月(6月)支出 0 → 分母 0
        assert data[2]["expenseMomPct"] == -100.0                  # 本月归零：(0-100)/100，有效信息
        assert data[3]["expenseMomPct"] is None                    # 上月(8月)支出 0 → 分母 0
        assert data[4]["expenseMomPct"] == -33.3                   # (200-300)/300
        assert data[5]["expenseMomPct"] == 100.0                   # (400-200)/200
        assert data[5]["balance"] == 600                           # 1000-400

    def test_default_months_is_six(self, client, monkeypatch):
        calls = []

        async def _summary(db, user_id, year, month):
            calls.append((year, month))
            return Decimal("0"), Decimal("0")

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        monkeypatch.setattr("services.statistics.date", type("_d", (), {
            "today": classmethod(lambda cls: date(2026, 11, 15))}))
        client.get("/api/statistics/trend")
        assert len(calls) == 6

    def test_trend_anchor_month(self, client, monkeypatch):
        """传 year/month 锚定历史月：序列以锚定月为终点（Dashboard 切月语义）"""
        calls = []

        async def _summary(db, user_id, year, month):
            calls.append((year, month))
            return Decimal("0"), Decimal("0")

        monkeypatch.setattr(statistics_crud, "get_summary", _summary)
        resp = client.get("/api/statistics/trend?months=3&year=2025&month=8")
        assert resp.status_code == 200
        assert [tuple(c) for c in calls] == [(2025, 6), (2025, 7), (2025, 8)]

    def test_trend_admin_forbidden_403(self, client, monkeypatch):
        async def _fake_get_user(db, user_id):
            return SimpleNamespace(id=user_id, role=1, status=1)

        monkeypatch.setattr(auth_utils, "get_user_by_id", _fake_get_user)
        assert client.get("/api/statistics/trend").status_code == 403
