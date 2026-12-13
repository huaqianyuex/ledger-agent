"""Batch 2 一致性 / 健壮性修复的回归用例

每条用例对应一项**行为变更**（纯配置项不补，见文末说明）：

- P1-09  待审批订单收到 ``fail`` 回调：幂等应答，不再写出 from=to=1 的矛盾审计；
- P1-10  管理端会员过期判定下推到 DB 时钟（不再用 ``datetime.now()`` 二次裁剪）；
- P1-11  管理端账单 ``type`` 过滤与用户端同口径（``records.type``，count 不再 JOIN）；
- P1-03  注册按 IP 限流（3 次/小时，第 4 次 429）；
- P1-05  分类越权 / 预设分类操作统一 404（不再 403 泄露「该 id 存在」）；
- P1-06  ``PUT /api/records/{id}`` 出参补齐 categoryName / categoryType；
- P1-07  ``POST /api/categories`` 出参从 null 变为创建后的对象。

约定：不连真实 MySQL —— crud 层用假 AsyncSession + 假 ORM 行，
路由层用 ``dependency_overrides`` + ``monkeypatch``（与 tests/test_recharge.py 同款）。
配置项 P1-01（连接池 pre_ping/recycle）与 P1-13（OpenAPI 随 DEBUG_MODE 开关）
没有可断言的行为分支，由代码注释与上线检查项覆盖，这里不补用例。
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from config.db_config import get_db
from crud import admin as admin_crud
from crud import category as category_crud
from crud import recharge as recharge_crud
from crud import record as record_crud
from crud import user as user_crud
from main import app
from utils.auth import get_current_regular_user, get_current_user
from utils.recharge_security import PaymentEvent


# ── 测试替身 ────────────────────────────────────────────────────────────────


class _Result:
    """假 Result：同时支持标量 / 集合 / 单行三种取值风格

    被测代码会按语句形态调用 ``scalars().first()``、``scalars().all()``、
    ``scalar_one()``、``all()`` 等，这里统一兜住，避免为每条语句写一个假类。
    """

    def __init__(self, items=None):
        self._items = list(items or [])

    def scalars(self):
        return self

    def first(self):
        return self._items[0] if self._items else None

    def all(self):
        return list(self._items)

    def one_or_none(self):
        return self._items[0] if self._items else None

    def scalar_one(self):
        return self._items[0] if self._items else 0

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None


class FakeDB:
    """假 AsyncSession：``execute`` 按队列依次返回，未打桩的查询直接判失败

    ``statements`` 留存编译后的 SQL 文本，供「过滤口径落在哪个表」这类断言使用；
    ``added`` / ``commits`` 用来断言「有没有写审计 / 有没有提交」。
    """

    def __init__(self, *results):
        self._results = list(results)
        self.statements: list[str] = []
        self.added: list[object] = []
        self.commits = 0

    async def execute(self, stmt):
        self.statements.append(str(stmt))
        if not self._results:
            raise AssertionError("测试未打桩的查询不应触库")
        return self._results.pop(0)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        return None


def _client(db):
    """带登录态 + 假 DB 的测试客户端

    不进入 ``with``（不触发 lifespan）：这些用例不依赖启动期的 FAQ 索引，
    省掉一次「连真实库失败」的噪声日志与等待。
    """
    async def _override_get_db():
        yield db

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    """每个用例后清空依赖覆盖，避免污染其它测试文件"""
    yield
    app.dependency_overrides.clear()


# ── P1-09：待审批订单的失败回调 ────────────────────────────────────────────


def _pending_review_order() -> SimpleNamespace:
    """待审批订单行（钱已收，命中风控，等管理员放行）"""
    return SimpleNamespace(
        id=1, order_no="RCH1", user_id=1, amount=Decimal("18.00"),
        status=recharge_crud.STATUS_PENDING_REVIEW, risk_flags="SINGLE_AMOUNT",
        paid_at=None, days=30,
    )


class TestPendingReviewCallback:
    """待审批 = 钱已收：success / fail 都必须幂等应答，且一条审计都不写"""

    @pytest.mark.asyncio
    async def test_fail_callback_writes_no_contradictory_audit(self):
        row = _pending_review_order()
        db = FakeDB(_Result([row]))                      # 唯一查询：按订单号加行锁
        event = PaymentEvent(order_no="RCH1", amount="18.00", status="fail")

        ok, msg, returned = await recharge_crud.apply_payment_callback(db, event, "127.0.0.1")

        assert ok is True, "支付失败回调对待审批订单不应判为业务失败"
        assert returned is row
        assert msg == "订单已支付，等待管理员审核"
        # 关键回归点：此前会写一条 PAY_FAIL，from_status=to_status=1（状态没动却记失败）
        assert db.added == [], "待审批订单收到 fail 回调不得写任何审计"
        assert db.commits == 0
        assert row.status == recharge_crud.STATUS_PENDING_REVIEW, "状态不得被降级"

    @pytest.mark.asyncio
    async def test_success_callback_stays_idempotent(self):
        """原有「success 重复回调幂等」的行为必须保留（回归护栏）"""
        row = _pending_review_order()
        db = FakeDB(_Result([row]))
        event = PaymentEvent(order_no="RCH1", amount="18.00", status="success")

        ok, msg, returned = await recharge_crud.apply_payment_callback(db, event, None)

        assert ok is True and returned is row
        assert msg == "订单已支付，等待管理员审核"
        assert db.added == [] and db.commits == 0


# ── P1-10：管理端会员过期判定用 DB 时钟 ────────────────────────────────────


class TestAdminUserListClock:
    """过期判定下推 SQL NOW()：应用与 DB 有钟差时管理端不再与用户端打架"""

    @pytest.mark.asyncio
    async def test_membership_expiry_judged_by_db_clock(self):
        user_row = SimpleNamespace(
            id=7, username="alice", role=0, status=1,
            created_at=datetime(2026, 1, 1, 0, 0, 0),
        )
        # 已过期（应用时钟看是过去的）：假 DB 扮演「SQL 已按 NOW() 过滤完」的角色，
        # 它返回什么就认什么 —— 若调用方还用 datetime.now() 二次裁剪，这条会被剔除。
        stale = SimpleNamespace(user_id=7, tier=1, expires_at=datetime.now() - timedelta(days=1))
        db = FakeDB(_Result([1]), _Result([user_row]), _Result([stale]))

        res = await admin_crud.list_users(db, page=1, size=10)

        assert res["total"] == 1
        assert res["rows"] == [user_row]
        assert res["member_map"] == {7: stale}, "过期判定应由 SQL 负责，不再按应用时钟裁剪"
        sql = db.statements[-1].lower()
        assert "now()" in sql, "会员过期判定必须用 DB 时钟（SQL NOW()）"
        assert "user_membership.tier" in sql and "user_membership.expires_at" in sql

    @pytest.mark.asyncio
    async def test_no_rows_skips_membership_query(self):
        """空页不发会员查询（保持原有的「有行才查」优化）"""
        db = FakeDB(_Result([0]), _Result([]))

        res = await admin_crud.list_users(db, page=1, size=10)

        assert res["member_map"] == {} and len(db.statements) == 2


# ── P1-11：管理端账单 type 过滤口径 ────────────────────────────────────────


class TestAdminRecordTypeFilter:
    """type 过滤落在 records.type（与 crud/record.py 同口径），count 不再 JOIN"""

    @pytest.mark.asyncio
    async def test_filter_uses_record_type_not_category_type(self):
        db = FakeDB(_Result([0]), _Result([]))

        await admin_crud.get_all_records(db, page=1, size=10, type_=0)

        count_sql = db.statements[0].lower()
        rows_sql = db.statements[1].lower()
        # 只看 WHERE 子句：rows 的 SELECT 列表里当然会带 categories.type（出参字段来源）
        count_where = count_sql.split("where", 1)[-1]
        rows_where = rows_sql.split("where", 1)[-1]

        assert "records.type" in count_where, "过滤条件必须是 records.type"
        assert "categories.type" not in count_where
        assert "records.type" in rows_where, "过滤不得再依赖分类的 type"
        assert "categories.type" not in rows_where
        # 列表仍需 JOIN 取 categoryName / categoryType（出参字段来源）
        assert "categories.name" in rows_sql
        assert "left outer join categories" in rows_sql
        # count 去掉 JOIN 才能让优化器用上 idx_records_user_status_date
        assert "join categories" not in count_sql


# ── P1-03：注册限流 ────────────────────────────────────────────────────────


class TestRegisterRateLimit:
    """每个新账号白拿免费额度，注册必须限流；3 次/小时/IP"""

    def test_fourth_register_from_same_ip_is_429(self, monkeypatch):
        created: list[str] = []

        async def _fake_get(db, username):
            return None          # 不重名

        async def _fake_create(db, data):
            created.append(data.username)
            return SimpleNamespace(id=len(created))

        monkeypatch.setattr(user_crud, "get_user_by_username", _fake_get)
        monkeypatch.setattr(user_crud, "create_user", _fake_create)
        client = _client(FakeDB())

        for i in range(3):
            res = client.post(
                "/api/user/register",
                json={"username": f"user{i}", "password": "123456"},
            )
            assert res.status_code == 200, res.text

        blocked = client.post(
            "/api/user/register", json={"username": "user999", "password": "123456"}
        )

        assert blocked.status_code == 429
        assert "注册过于频繁" in blocked.json()["message"]
        assert created == ["user0", "user1", "user2"], "超限的请求不应落到建号逻辑"


# ── P1-05：分类越权统一 404 ────────────────────────────────────────────────


class TestCategoryOwnership404:
    """越权访问分类返回 404 而非 403：403 等于确认「该 id 存在」"""

    def _patch_category(self, monkeypatch, category_row):
        async def _fake_get(db, category_id):
            return category_row

        monkeypatch.setattr(category_crud, "get_category_by_id", _fake_get)

    def test_delete_other_users_category_404(self, monkeypatch):
        self._patch_category(monkeypatch, SimpleNamespace(
            id=5, user_id=2, name="别人的分类", type=0, status=1,
        ))
        res = _client(FakeDB()).delete("/api/categories/5")

        assert res.status_code == 404
        assert res.json()["message"] == "分类不存在"

    def test_delete_preset_category_404(self, monkeypatch):
        self._patch_category(monkeypatch, SimpleNamespace(
            id=1, user_id=None, name="餐饮", type=0, status=1,
        ))
        res = _client(FakeDB()).delete("/api/categories/1")

        assert res.status_code == 404
        assert res.json()["message"] == "分类不存在"

    def test_update_other_users_category_404(self, monkeypatch):
        self._patch_category(monkeypatch, SimpleNamespace(
            id=5, user_id=2, name="别人的分类", type=0, status=1,
        ))
        res = _client(FakeDB()).put("/api/categories/5", json={"name": "改个名"})

        assert res.status_code == 404
        assert res.json()["message"] == "分类不存在"


# ── P1-06：更新账单出参补 categoryName / categoryType ──────────────────────


class TestUpdateRecordReturnsCategory:
    """PUT 与 GET 出参同源：前端改完分类后能直接拿到新分类名"""

    def test_update_record_includes_category_fields(self, monkeypatch):
        record_row = SimpleNamespace(
            id=9, user_id=1, category_id=3, type=0, amount=Decimal("13.00"),
            date=date(2026, 6, 1), remark="午饭",
            created_at=None, updated_at=None,
        )
        category_row = SimpleNamespace(id=3, name="餐饮", type=0)

        async def _fake_update(db, record_id, user_id, **fields):
            assert (record_id, user_id) == (9, 1)
            assert fields == {"amount": Decimal("13.00")}, "部分更新语义不得被改"
            return record_row

        async def _fake_get_category(db, category_id):
            assert category_id == 3
            return category_row

        monkeypatch.setattr(record_crud, "update_record", _fake_update)
        monkeypatch.setattr(category_crud, "get_category_by_id", _fake_get_category)

        res = _client(FakeDB()).put("/api/records/9", json={"amount": "13.00"})

        assert res.status_code == 200
        data = res.json()["data"]
        assert data["categoryId"] == 3
        assert data["categoryName"] == "餐饮", "P1-06：更新出参必须带 categoryName"
        assert data["categoryType"] == 0
        assert data["amount"] == "13.00"

    def test_update_record_tolerates_missing_category(self, monkeypatch):
        """分类被物理删除（历史数据）时 categoryName 为 null，但更新仍成功"""
        record_row = SimpleNamespace(
            id=9, user_id=1, category_id=404, type=0, amount=Decimal("13.00"),
            date=date(2026, 6, 1), remark=None,
            created_at=None, updated_at=None,
        )

        async def _fake_update(db, record_id, user_id, **fields):
            return record_row

        async def _fake_get_category(db, category_id):
            return None

        monkeypatch.setattr(record_crud, "update_record", _fake_update)
        monkeypatch.setattr(category_crud, "get_category_by_id", _fake_get_category)

        res = _client(FakeDB()).put("/api/records/9", json={"amount": "13.00"})

        assert res.status_code == 200
        assert res.json()["data"]["categoryName"] is None


# ── P1-07：创建分类返回对象 ────────────────────────────────────────────────


class TestCreateCategoryReturnsObject:
    """data 从 null 变为创建后的对象（向后兼容：前端只判 code）"""

    def test_create_returns_created_category(self, monkeypatch):
        created_row = SimpleNamespace(
            id=11, user_id=1, name="宠物", type=0, icon=None, sort_order=0,
            created_at=None, updated_at=None,
        )
        captured = {}

        async def _fake_create(db, data, user_id):
            captured["args"] = (data.name, data.type, user_id)
            return created_row

        monkeypatch.setattr(category_crud, "create_category", _fake_create)

        res = _client(FakeDB()).post("/api/categories", json={"name": "宠物", "type": 0})

        assert res.status_code == 200
        assert captured["args"] == ("宠物", 0, 1)
        data = res.json()["data"]
        assert data is not None, "P1-07：新建分类必须回传对象（此前 data=null）"
        assert data["id"] == 11 and data["name"] == "宠物"
        assert data["userId"] == 1 and data["type"] == 0
