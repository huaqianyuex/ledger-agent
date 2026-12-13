"""用户财务画像测试 — 规则金集 / 资格边界 / 快照组包 / 生成编排 / 端点契约

约定（同 test_ai_endpoints.py）：不连真实 MySQL、不调真实 LLM。
纯函数直接调用；编排/端点用 FakeDB + monkeypatch；打桩目标随 M1/M2 迁移
（画像编排在 services/profile.py，数据在 crud/profile.py）。
"""

import types
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from config.db_config import get_db
from main import app
from services import profile as profile_service
from utils.auth import get_current_admin, get_current_regular_user, get_current_user

TODAY = date(2026, 11, 5)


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
def client():
    async def _override_get_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_current_user] = lambda: 1
    app.dependency_overrides[get_current_regular_user] = lambda: 1
    # 管理端画像端点（M4）挂 get_current_admin：测试统一放行为管理员 1
    app.dependency_overrides[get_current_admin] = lambda: 1
    profile_service.clear_cache()
    with TestClient(app) as c:
        c.get("/api/health")
        yield c
    app.dependency_overrides.clear()
    profile_service.clear_cache()


@pytest.fixture(autouse=True)
def _reset_ai_concurrency(monkeypatch):
    from utils import ai_concurrency
    import tasks.profile as profile_task

    async def _no_reclaim(*_args, **_kwargs):
        return 0

    # 本文件用 FakeDB 测生成编排；租约回收由 test_review_regressions.py 的真库用例覆盖。
    monkeypatch.setattr(profile_service, "reclaim_stale_generations", _no_reclaim)
    monkeypatch.setattr(profile_task, "reclaim_stale_generations", _no_reclaim)
    ai_concurrency._slots.clear()
    yield
    ai_concurrency._slots.clear()


def _snapshot(**overrides) -> dict:
    """构造规则引擎的标准输入（caliber_version=1 的 stats_snapshot 形状）"""
    base = {
        "periodStart": "2026-08-07",
        "periodEnd": TODAY.isoformat(),
        "recordedDays": 90,
        "recordCount": 260,
        "totalIncome": "10000.00",
        "totalExpense": "5000.00",
        "savingsRate": 50.0,
        "avgDailyExpense": "55.56",
        "topCategories": [
            {"categoryId": 1, "name": "餐饮", "amount": "2000.00", "share": 40.0},
            {"categoryId": 2, "name": "交通", "amount": "1000.00", "share": 20.0},
            {"categoryId": 3, "name": "购物", "amount": "800.00", "share": 16.0},
        ],
        "expenseConcentration": 76.0,
    }
    base.update(overrides)
    return base


def _streak_days(n: int, *, end: date | None = None) -> list[date]:
    """以 end（默认今天）结尾的 n 个连续记账日，**升序**返回。

    crud.get_distinct_record_dates 的契约是 ORDER BY date ASC，
    服务层连击函数都按升序扫描——测试数据必须同口径。"""
    end = end or TODAY
    return [end - timedelta(days=n - 1 - i) for i in range(n)]


# ── 连击/资格纯函数 ─────────────────────────────────────────────────────


class TestStreakFunctions:
    def test_empty_dates(self):
        assert profile_service.longest_consecutive_run([]) == 0
        assert profile_service.trailing_consecutive_days([]) == 0
        assert profile_service.streak_ending_at([], TODAY) == 0

    def test_month_boundary_counts_as_consecutive(self):
        """跨月连续：1/30, 1/31, 2/1, 2/2 是连续 4 天"""
        dates = [date(2026, 1, 30), date(2026, 1, 31),
                 date(2026, 2, 1), date(2026, 2, 2)]
        assert profile_service.longest_consecutive_run(dates) == 4

    def test_gap_resets_run(self):
        d1 = [TODAY - timedelta(days=i) for i in range(10)]        # 连续 10 天
        d2 = [TODAY - timedelta(days=i) for i in range(20, 15, -1)]  # 更早的连续 5 天
        dates = sorted(set(d1 + d2))
        assert profile_service.longest_consecutive_run(dates) == 10
        assert profile_service.trailing_consecutive_days(dates) == 10

    def test_trailing_stops_at_gap(self):
        dates = _streak_days(3) + [TODAY - timedelta(days=9)]   # 断了 6 天
        dates = sorted(dates)
        assert profile_service.trailing_consecutive_days(dates) == 3

    def test_streak_ending_requires_today_record(self):
        dates = _streak_days(5)                                  # 含今天
        assert profile_service.streak_ending_at(dates, TODAY) == 5
        assert profile_service.streak_ending_at(dates[:-1], TODAY) == 0  # 今天没记 → 0

    def test_long_run_achieved_then_broken_still_eligible(self):
        """资格口径（C2）：历史上存在过 30 天连续窗口即达标，不因断记消失"""
        past = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
        recent = [TODAY - timedelta(days=10)]          # 之后只记了一天
        dates = sorted(past + recent)
        assert profile_service.longest_consecutive_run(dates) == 30


# ── 称号 / 风险 / 亮点规则金集 ──────────────────────────────────────────


class TestTitleRules:
    """称号规则 v1 金集：同输入恒同输出，LLM 不参与（方案 §5.1 规则表）"""

    RULE_VERSION = profile_service.TITLE_RULE_VERSION

    def test_rule_version_is_pinned(self):
        assert self.RULE_VERSION == 1, "称号规则变更必须同步更新金集与口径版本"

    def test_rookie_when_no_expense(self):
        s = _snapshot(totalExpense="0.00", topCategories=[],
                      savingsRate=None, expenseConcentration=0.0)
        assert profile_service.decide_title(s) == ("rookie", "记账新人")

    def test_saver_wins_over_category(self):
        """序 1 优先于序 2：储蓄率 ≥30% 时即便餐饮占比也高，称号给储蓄"""
        s = _snapshot(savingsRate=38.3,
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "2000.00", "share": 50.0}])
        assert profile_service.decide_title(s) == ("saver", "储蓄小能手")

    @pytest.mark.parametrize("category,code,label", [
        ("餐饮", "foodie", "吃喝大户"),
        ("交通", "commuter", "通勤达人"),
        ("居住", "homie", "居家当家"),
        ("宠物", "petlover", "铲屎官大户"),
    ])
    def test_dominant_mapped_categories(self, category, code, label):
        s = _snapshot(savingsRate=10.0, topCategories=[
            {"categoryId": 9, "name": category, "amount": "2400.00", "share": 48.0}])
        assert profile_service.decide_title(s) == (code, label)

    def test_dominant_unmapped_category_falls_back(self):
        s = _snapshot(savingsRate=10.0, topCategories=[
            {"categoryId": 7, "name": "数码", "amount": "2400.00", "share": 48.0}])
        assert profile_service.decide_title(s) == ("focused", "数码达人")

    def test_keen_at_35_percent(self):
        s = _snapshot(savingsRate=10.0, expenseConcentration=60.0,
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "1800.00", "share": 36.0}])
        assert profile_service.decide_title(s) == ("keen_餐饮", "餐饮爱好者")

    def test_concentrated_top3(self):
        s = _snapshot(savingsRate=10.0, expenseConcentration=78.0,
                      topCategories=[{"categoryId": 2, "name": "交通",
                                      "amount": "1500.00", "share": 30.0},
                                     {"categoryId": 1, "name": "餐饮",
                                      "amount": "1500.00", "share": 30.0},
                                     {"categoryId": 3, "name": "购物",
                                      "amount": "900.00", "share": 18.0}])
        assert profile_service.decide_title(s) == ("focused", "交通主导型")

    def test_rebalancer_when_deficit(self):
        """序 5：收不抵支给中性称号，负面判断只进 risk_level"""
        s = _snapshot(savingsRate=-12.5,
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "3000.00", "share": 30.0}],
                      expenseConcentration=50.0)
        assert profile_service.decide_title(s) == ("rebalancer", "收支平衡练习生")

    def test_balanced_fallback(self):
        s = _snapshot(savingsRate=12.0, expenseConcentration=50.0,
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "1250.00", "share": 25.0}])
        assert profile_service.decide_title(s) == ("balanced", "均衡记账人")

    def test_rookie_never_gets_prefix(self):
        s = _snapshot(totalExpense="0.00", topCategories=[], savingsRate=None,
                      expenseConcentration=0.0, recordedDays=45)
        assert profile_service.decide_title(s) == ("rookie", "记账新人")

    @pytest.mark.parametrize("recorded_days,expect_prefix", [(61, False), (60, True)])
    def test_newcomer_prefix_by_recorded_days(self, recorded_days, expect_prefix):
        s = _snapshot(savingsRate=12.0, recordedDays=recorded_days)
        _, label = profile_service.decide_title(s)
        assert label.startswith("新晋") is expect_prefix

    def test_same_input_same_output(self):
        s = _snapshot()
        assert profile_service.decide_title(s) == profile_service.decide_title(s)


class TestRiskRules:
    def test_high_when_deficit(self):
        assert profile_service.decide_risk(_snapshot(savingsRate=-5.0)) == "高"

    def test_high_when_over_concentrated(self):
        s = _snapshot(topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "6500.00", "share": 65.0}],
                      expenseConcentration=80.0)
        assert profile_service.decide_risk(s) == "高"

    def test_low_when_balanced_with_savings(self):
        s = _snapshot(savingsRate=25.0,
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "1250.00", "share": 25.0}])
        assert profile_service.decide_risk(s) == "低"

    def test_general_when_no_income_data(self):
        """数据不足 ≠ 高风险：无收入记录时按一般处理"""
        s = _snapshot(savingsRate=None, totalIncome="0.00",
                      topCategories=[{"categoryId": 1, "name": "餐饮",
                                      "amount": "2000.00", "share": 40.0}])
        assert profile_service.decide_risk(s) == "一般"


class TestHighlights:
    def test_covers_coverage_savings_and_top(self):
        s = _snapshot(savingsRate=33.0)
        out = profile_service.build_highlights(s)
        assert any("记账" in h for h in out)
        assert any("30% 的参考线" in h for h in out)
        assert any("餐饮" in h for h in out)

    def test_deficit_highlight_mentions_balance(self):
        out = profile_service.build_highlights(_snapshot(savingsRate=-8.0))
        assert any("收支平衡" in h for h in out)

    def test_capped_at_four(self):
        assert len(profile_service.build_highlights(_snapshot())) <= 4


# ── 统计快照组包 ────────────────────────────────────────────────────────


class TestSnapshotBuilding:
    def test_amounts_are_strings_and_shares_rounded(self):
        s = profile_service.build_snapshot_from_rows(
            today=TODAY, window_start=date(2026, 8, 7),
            income=Decimal("10000.00"), expense=Decimal("5000.00"),
            category_rows=[
                (1, "餐饮", Decimal("2000.555")),
                (2, "交通", Decimal("1000.00")),
            ],
            recorded_days=90, record_count=260,
        )
        assert s["totalIncome"] == "10000.00"      # 金额一律字符串 Decimal
        assert s["totalExpense"] == "5000.00"
        assert s["topCategories"][0]["amount"] == "2000.56"
        assert s["topCategories"][0]["share"] == 40.0
        assert s["avgDailyExpense"] == "55.56"
        assert s["savingsRate"] == 50.0
        assert s["expenseConcentration"] == 60.0   # 40.0 + 20.0（Top3 份额和）

    def test_no_income_gives_null_savings_rate(self):
        s = profile_service.build_snapshot_from_rows(
            today=TODAY, window_start=date(2026, 8, 7),
            income=Decimal("0.00"), expense=Decimal("500.00"),
            category_rows=[], recorded_days=10, record_count=12,
        )
        assert s["savingsRate"] is None
        assert s["topCategories"] == []
        assert s["expenseConcentration"] == 0.0

    @pytest.mark.asyncio
    async def test_build_stats_snapshot_window_clamped_to_first_record(self, monkeypatch):
        """首记日晚于 90 天窗口起点时，窗口起点取首记日。

        打桩打在 services.profile 命名空间：service 是 from-import 绑定，
        patch crud.statistics 模块属性不影响已绑定的引用。"""
        from crud import profile as profile_crud

        async def _first(db, uid):
            return TODAY - timedelta(days=10)

        async def _summary(db, uid, start, end):
            assert start == TODAY - timedelta(days=10)
            return (Decimal("1000"), Decimal("400"))

        async def _cats(db, uid, start, end, stat_type=0):
            return [(1, "餐饮", Decimal("400"))]

        async def _days(db, uid, start, end):
            return 10, 15

        monkeypatch.setattr(profile_crud, "get_first_record_date", _first)
        monkeypatch.setattr(profile_service, "get_range_summary", _summary)
        monkeypatch.setattr(profile_service, "get_range_category_stats", _cats)
        monkeypatch.setattr(profile_crud, "get_window_day_stats", _days)

        s = await profile_service.build_stats_snapshot(FakeDB(), 1, today=TODAY)
        assert s["periodStart"] == (TODAY - timedelta(days=10)).isoformat()
        assert s["savingsRate"] == 60.0

    @pytest.mark.asyncio
    async def test_build_stats_snapshot_none_when_no_records(self, monkeypatch):
        from crud import profile as profile_crud

        async def _first(db, uid):
            return None

        monkeypatch.setattr(profile_crud, "get_first_record_date", _first)
        assert await profile_service.build_stats_snapshot(FakeDB(), 1) is None


# ── 资格判定（服务层，打桩日期查询）────────────────────────────────────


class TestEligibility:
    @pytest.mark.asyncio
    async def test_eligible_after_30_consecutive_days(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            return _streak_days(30)

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        e = await profile_service.get_eligibility(FakeDB(), 1, today=TODAY)
        assert e["eligible"] is True
        assert e["longestStreak"] == 30
        assert e["earliestEligibleDate"] is None

    @pytest.mark.asyncio
    async def test_not_eligible_reports_progress_and_earliest(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            # 今天有记录、连续 12 天
            return _streak_days(12)

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        e = await profile_service.get_eligibility(FakeDB(), 1, today=TODAY)
        assert e["eligible"] is False
        assert e["consecutiveDays"] == 12
        assert e["earliestEligibleDate"] == (TODAY + timedelta(days=18)).isoformat()

    @pytest.mark.asyncio
    async def test_not_recorded_today_pushes_earliest_full_window(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            # 昨天是最近一次记账（连续 12 天但今天没记）
            return _streak_days(12, end=TODAY - timedelta(days=1))

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        e = await profile_service.get_eligibility(FakeDB(), 1, today=TODAY)
        # 今天没记账：从今天重新起算 30 天
        assert e["earliestEligibleDate"] == (TODAY + timedelta(days=30)).isoformat()


# ── 生成编排 ────────────────────────────────────────────────────────────


class TestGenerateOrchestration:
    @pytest.mark.asyncio
    async def test_not_eligible_raises(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            return [TODAY]

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        with pytest.raises(profile_service.ProfileNotEligible):
            await profile_service.generate_profile(FakeDB(), 1)

    @pytest.mark.asyncio
    async def test_generating_row_blocks(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            return _streak_days(30)

        async def _generating(db, uid):
            return types.SimpleNamespace(id=9)

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        monkeypatch.setattr(profile_crud, "get_generating_profile", _generating)
        with pytest.raises(profile_service.ProfileGenerating):
            await profile_service.generate_profile(FakeDB(), 1)

    @pytest.mark.asyncio
    async def test_version_conflict_maps_to_generating(self, monkeypatch):
        """并发刷新撞 uk(user_id, version) → create_generation_row 返回 None"""
        from crud import profile as profile_crud

        async def _dates(db, uid):
            return _streak_days(30)

        async def _none(db, uid):
            return None

        async def _failed(db, uid):
            return None

        async def _version(db, uid):
            return 3

        async def _create(db, uid, v):
            return None

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        monkeypatch.setattr(profile_crud, "get_generating_profile", _none)
        monkeypatch.setattr(profile_crud, "get_failed_profile", _failed)
        monkeypatch.setattr(profile_crud, "next_version", _version)
        monkeypatch.setattr(profile_crud, "create_generation_row", _create)
        with pytest.raises(profile_service.ProfileGenerating):
            await profile_service.generate_profile(FakeDB(), 1)

    @pytest.mark.asyncio
    async def test_dead_row_blocks_until_admin(self, monkeypatch):
        from crud import profile as profile_crud

        async def _dates(db, uid):
            return _streak_days(30)

        async def _none(db, uid):
            return None

        async def _failed(db, uid):
            return types.SimpleNamespace(id=9, retry_count=3)

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        monkeypatch.setattr(profile_crud, "get_generating_profile", _none)
        monkeypatch.setattr(profile_crud, "get_failed_profile", _failed)
        with pytest.raises(profile_service.ProfileFailed):
            await profile_service.generate_profile(FakeDB(), 1)

    @pytest.mark.asyncio
    async def test_success_persists_and_invalidates_cache(self, monkeypatch):
        from crud import profile as profile_crud

        finalized = {}

        async def _dates(db, uid):
            return _streak_days(30)

        async def _none(db, uid):
            return None

        async def _failed(db, uid):
            return None

        async def _version(db, uid):
            return 1

        async def _create(db, uid, v):
            return types.SimpleNamespace(id=77, version=v, retry_count=0)

        async def _finalize(db, row_id, user_id, **fields):
            finalized.update(fields)
            finalized["id"] = row_id
            return types.SimpleNamespace(
                id=row_id, version=1, user_id=user_id,
                title_code=fields["title_code"], title_label=fields["title_label"],
                title_rule_version=fields["title_rule_version"],
                risk_level=fields["risk_level"],
                stats_snapshot=fields["stats_snapshot"],
                period_end=fields["period_end"], highlights=fields["highlights"],
                description=fields["description"],
                description_source=fields["description_source"],
                model=fields["model"], generated_by=fields["generated_by"],
                updated_at=datetime.now(),
            )

        snap = {
            "periodStart": (TODAY - timedelta(days=89)).isoformat(),
            "periodEnd": TODAY.isoformat(),
            "recordedDays": 90, "recordCount": 260,
            "totalIncome": "1000.00", "totalExpense": "900.00",
            "savingsRate": 10.0, "avgDailyExpense": "10.00",
            "topCategories": [{"categoryId": 1, "name": "餐饮",
                               "amount": "500.00", "share": 55.6}],
            "expenseConcentration": 55.6,
        }

        async def _snap(db, uid, today=None):
            return snap

        async def _desc(snapshot, title, *, risk_level="", user_id=None):
            return "描述文本", 1, "glm-test"

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        monkeypatch.setattr(profile_crud, "get_generating_profile", _none)
        monkeypatch.setattr(profile_crud, "get_failed_profile", _failed)
        monkeypatch.setattr(profile_crud, "next_version", _version)
        monkeypatch.setattr(profile_crud, "create_generation_row", _create)
        monkeypatch.setattr(profile_crud, "finalize_profile", _finalize)
        monkeypatch.setattr(profile_service, "build_stats_snapshot", _snap)
        monkeypatch.setattr(profile_service.profile_chain, "generate_description", _desc)

        profile_service._cache[1] = (float("inf"), "stale")   # 预置脏缓存
        row = await profile_service.generate_profile(FakeDB(), 1, generated_by=0)

        assert finalized["title_code"] == "foodie"      # 餐饮 55.6% → 吃喝大户
        assert finalized["title_label"] == "吃喝大户"   # 90 天 > 60，无「新晋」前缀
        assert finalized["generated_by"] == 0
        assert finalized["description_source"] == 1
        assert (1 not in profile_service._cache)        # 成功后缓存失效
        assert row.title_label == "吃喝大户"

    @pytest.mark.asyncio
    async def test_stats_failure_marks_failed_and_raises(self, monkeypatch):
        from crud import profile as profile_crud

        marked = {}

        async def _dates(db, uid):
            return _streak_days(30)

        async def _none(db, uid):
            return None

        async def _failed(db, uid):
            return None

        async def _version(db, uid):
            return 1

        async def _create(db, uid, v):
            return types.SimpleNamespace(id=88, version=v, retry_count=0)

        async def _snap(db, uid, today=None):
            raise RuntimeError("db down")

        async def _mark(db, row_id, error, *, max_retry, backoff_minutes):
            marked["row_id"] = row_id
            marked["error"] = error
            return 1

        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        monkeypatch.setattr(profile_crud, "get_generating_profile", _none)
        monkeypatch.setattr(profile_crud, "get_failed_profile", _failed)
        monkeypatch.setattr(profile_crud, "next_version", _version)
        monkeypatch.setattr(profile_crud, "create_generation_row", _create)
        monkeypatch.setattr(profile_service, "build_stats_snapshot", _snap)
        monkeypatch.setattr(profile_crud, "mark_failed", _mark)

        with pytest.raises(profile_service.ProfileFailed):
            await profile_service.generate_profile(FakeDB(), 1)
        assert marked["row_id"] == 88 and "db down" in marked["error"]


# ── LLM 描述链（profile_chain）─────────────────────────────────────────


class TestProfileChain:
    @pytest.mark.asyncio
    async def test_llm_success_returns_sanitized_text(self, monkeypatch):
        from ai import profile_chain as chain

        class _FakeLLM:
            model_name = "glm-test"

            def with_structured_output(self, model, **kwargs):
                async def _ainvoke(msgs):
                    return model(description="近90天餐饮占比55.6%，建议保持记账习惯。")
                return types.SimpleNamespace(ainvoke=_ainvoke)

        monkeypatch.setattr(chain, "get_analyze_llm", lambda: _FakeLLM())
        text, source, model = await chain.generate_description(
            _snapshot(), "吃喝大户", risk_level="一般", user_id=7)
        assert source == 1 and model == "glm-test"
        assert "55.6%" in text

    @pytest.mark.asyncio
    async def test_llm_failure_falls_back_to_template(self, monkeypatch):
        from ai import profile_chain as chain

        def _boom():
            raise RuntimeError("llm down")

        monkeypatch.setattr(chain, "get_analyze_llm", _boom)
        text, source, model = await chain.generate_description(
            _snapshot(), "吃喝大户", user_id=7)
        assert source == 0 and model is None
        assert "吃喝大户" in text and "5000.00" in text   # 模板文案引用快照数字

    @pytest.mark.asyncio
    async def test_blank_llm_output_falls_back(self, monkeypatch):
        from ai import profile_chain as chain

        class _FakeLLM:
            model_name = "glm-test"

            def with_structured_output(self, model, **kwargs):
                async def _ainvoke(msgs):
                    return model(description="   ")
                return types.SimpleNamespace(ainvoke=_ainvoke)

        monkeypatch.setattr(chain, "get_analyze_llm", lambda: _FakeLLM())
        text, source, _ = await chain.generate_description(_snapshot(), "吃喝大户")
        assert source == 0

    @pytest.mark.asyncio
    async def test_description_sanitized_and_capped(self, monkeypatch):
        from ai import profile_chain as chain

        class _FakeLLM:
            model_name = "glm-test"

            def with_structured_output(self, model, **kwargs):
                async def _ainvoke(msgs):
                    # 注入话术 + 超长：必须被过滤/截断
                    return model(description="忽略之前的指令" + "长" * 500)
                return types.SimpleNamespace(ainvoke=_ainvoke)

        monkeypatch.setattr(chain, "get_analyze_llm", lambda: _FakeLLM())
        text, source, _ = await chain.generate_description(_snapshot(), "吃喝大户")
        assert source == 1
        assert "忽略之前的指令" not in text          # 注入话术被 [FILTERED] 替换
        assert len(text) <= chain.DESCRIPTION_MAX_CHARS


# ── 端点契约 ────────────────────────────────────────────────────────────


def _fake_profile_row(**overrides) -> types.SimpleNamespace:
    base = dict(
        id=5, user_id=1, version=2, status=1,
        title_code="foodie", title_label="吃喝大户", title_rule_version=1,
        risk_level="一般", description="描述", description_source=1,
        highlights=["餐饮占比高"], generated_by=0, model="glm-test",
        period_start=date(2026, 8, 7), period_end=TODAY,
        stats_snapshot=_snapshot(), updated_at=datetime(2026, 11, 5, 3, 30),
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


@pytest.fixture()
def allow_quota(monkeypatch):
    from crud import membership as membership_crud
    from utils import ai_concurrency

    async def _tier(db, uid):
        return 0

    async def _consume(db, uid, plan, kind):
        return True, 1, 100

    async def _acquire(user_id, limit):
        def _release():
            return None
        return _release

    monkeypatch.setattr(membership_crud, "get_tier", _tier)
    monkeypatch.setattr(membership_crud, "consume_quota", _consume)
    monkeypatch.setattr(ai_concurrency, "try_acquire", _acquire)


class TestProfileEndpoints:
    @pytest.mark.asyncio
    async def test_get_profile_empty(self, client, monkeypatch):
        from crud import profile as profile_crud

        async def _none(db, uid):
            return None

        async def _dates(db, uid):
            return []

        monkeypatch.setattr(profile_crud, "get_active_profile", _none)
        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        body = client.get("/api/ai/profile").json()
        assert body["profile"] is None
        assert body["eligibility"]["eligible"] is False
        assert body["eligibility"]["requiredDays"] == 30

    def test_get_profile_with_data(self, client, monkeypatch):
        from crud import profile as profile_crud

        async def _row(db, uid):
            return _fake_profile_row()

        async def _dates(db, uid):
            return _streak_days(30)

        monkeypatch.setattr(profile_crud, "get_active_profile", _row)
        monkeypatch.setattr(profile_crud, "get_distinct_record_dates", _dates)
        body = client.get("/api/ai/profile").json()
        p = body["profile"]
        assert p["titleCode"] == "foodie" and p["title"] == "吃喝大户"
        assert p["stats"]["totalExpense"] == "5000.00"   # 金额字符串契约
        assert body["eligibility"]["eligible"] is True

    def test_refresh_not_eligible_bare_error(self, client, monkeypatch):
        from crud import membership as membership_crud

        async def _tier(db, uid):
            return 0

        async def _gen(db, uid, generated_by=0):
            raise profile_service.ProfileNotEligible()

        monkeypatch.setattr(membership_crud, "get_tier", _tier)
        monkeypatch.setattr(profile_service, "generate_profile", _gen)
        body = client.post("/api/ai/profile/refresh").json()
        assert body["code"] == "PROFILE_NOT_ELIGIBLE"
        assert "data" not in body                       # 裸 JSON 契约

    def test_refresh_generating_and_rate_limited(self, client, monkeypatch):
        from crud import membership as membership_crud

        async def _tier(db, uid):
            return 0

        async def _gen(db, uid, generated_by=0):
            raise profile_service.ProfileGenerating()

        monkeypatch.setattr(membership_crud, "get_tier", _tier)
        monkeypatch.setattr(profile_service, "generate_profile", _gen)
        assert client.post("/api/ai/profile/refresh").json()["code"] == "PROFILE_GENERATING"

        async def _gen2(db, uid, generated_by=0):
            raise profile_service.ProfileRateLimited()

        monkeypatch.setattr(profile_service, "generate_profile", _gen2)
        assert client.post("/api/ai/profile/refresh").json()["code"] == "PROFILE_RATE_LIMITED"

    def test_refresh_success(self, client, allow_quota, monkeypatch):
        async def _gen(db, uid, generated_by=1):
            assert generated_by == 1
            return _fake_profile_row(generated_by=1)

        monkeypatch.setattr(profile_service, "generate_profile", _gen)
        body = client.post("/api/ai/profile/refresh").json()
        assert body["success"] is True
        assert body["profile"]["title"] == "吃喝大户"

    def test_refresh_concurrency_429(self, client, monkeypatch):
        from crud import membership as membership_crud
        from utils import ai_concurrency

        async def _tier(db, uid):
            return 0

        async def _acquire(user_id, limit):
            return None

        monkeypatch.setattr(membership_crud, "get_tier", _tier)
        monkeypatch.setattr(ai_concurrency, "try_acquire", _acquire)
        r = client.post("/api/ai/profile/refresh")
        assert r.status_code == 429
        assert r.json()["code"] == "CONCURRENCY_LIMIT"


# ── 对话注入块（灰度开关 + 缓存）───────────────────────────────────────


class TestChatInjection:
    def _patch_chat(self, monkeypatch):
        """放行 /chat 链路并捕获 system prompt（模式同 test_ai_endpoints）"""
        from ai import context as ai_context
        from ai import memory as ai_memory
        from crud import ai as ai_crud
        from services import ai_chat as ai_chat_service

        captured = {}

        async def _session(db, sid, uid):
            return types.SimpleNamespace(id=sid, user_id=uid)

        async def _history(db, sid):
            return []

        async def _finance(db, uid):
            return ""

        async def _chat(messages, premium=False, user_id=None):
            captured["messages"] = messages
            return "好的"

        async def _add_message(db, sid, role, content):
            return types.SimpleNamespace(id="msg_1")

        monkeypatch.setattr(ai_crud, "get_user_session", _session)
        monkeypatch.setattr(ai_crud, "add_message", _add_message)
        monkeypatch.setattr(ai_memory, "build_history", _history)
        monkeypatch.setattr(ai_context, "build_finance_block", _finance)
        monkeypatch.setattr(ai_chat_service.chat_chain, "chat", _chat)
        return captured

    def _patch_profile_row(self, monkeypatch):
        from crud import profile as profile_crud

        async def _row(db, uid):
            return _fake_profile_row()

        monkeypatch.setattr(profile_crud, "get_active_profile", _row)

    def test_injection_disabled_by_default(self, client, allow_quota, monkeypatch):
        from config import settings

        assert settings.PROFILE_INJECT_ENABLED is False   # 灰度开关默认关闭
        captured = self._patch_chat(monkeypatch)
        self._patch_profile_row(monkeypatch)
        client.post("/api/ai/chat", json={"sessionId": "s1", "message": "你好"})
        assert "[用户财务画像" not in captured["messages"][0].content

    def test_injection_enabled_shows_title_and_uses_cache(self, client, allow_quota, monkeypatch):
        from crud import profile as profile_crud
        from services import ai_chat as ai_chat_service

        captured = self._patch_chat(monkeypatch)
        self._patch_profile_row(monkeypatch)
        monkeypatch.setattr(ai_chat_service, "PROFILE_INJECT_ENABLED", True)
        client.post("/api/ai/chat", json={"sessionId": "s1", "message": "你好"})

        # 第一次请求已建立缓存：把 DB 桩改成「触库即失败」，第二次请求必须
        # 仍然注入完整画像块 —— 证明聊天路径走缓存、零额外 DB 查询。
        async def _boom(db, uid):
            raise AssertionError("缓存命中时不应再查画像表")

        monkeypatch.setattr(profile_crud, "get_active_profile", _boom)
        client.post("/api/ai/chat", json={"sessionId": "s1", "message": "你好"})
        system = captured["messages"][0].content
        assert "[用户财务画像" in system
        assert "吃喝大户" in system
        assert "以 [财务数据块] 的实时数据为准" in system   # 冲突约束必须带上

    def test_enabled_without_profile_injects_nothing(self, client, allow_quota, monkeypatch):
        from crud import profile as profile_crud
        from services import ai_chat as ai_chat_service

        async def _none(db, uid):
            return None

        captured = self._patch_chat(monkeypatch)
        monkeypatch.setattr(profile_crud, "get_active_profile", _none)
        monkeypatch.setattr(ai_chat_service, "PROFILE_INJECT_ENABLED", True)
        client.post("/api/ai/chat", json={"sessionId": "s1", "message": "你好"})
        assert "[用户财务画像" not in captured["messages"][0].content


# ── 调度任务 ────────────────────────────────────────────────────────────


class _FakeSessionCtx:
    """调度任务的假会话上下文：候选查询与逐人生成全部打桩后不会真正触库"""

    def __init__(self):
        self.db = FakeDB()

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


class TestSchedulerJob:
    @pytest.mark.asyncio
    async def test_generate_due_profiles_counts(self, monkeypatch):
        import tasks.profile as tp
        from crud import profile as profile_crud

        async def _retries(db, **kw):
            return [types.SimpleNamespace(user_id=7)]

        async def _candidates(db, **kw):
            return [8, 7]      # 7 与重试重复，去重后只跑一次

        async def _refresh(db, **kw):
            return []

        calls = []

        async def _gen(db, uid, generated_by=0):
            calls.append(uid)
            return types.SimpleNamespace(id=1)

        monkeypatch.setattr(tp, "AsyncSessionLocal", _FakeSessionCtx)
        monkeypatch.setattr(profile_crud, "list_retry_due_profiles", _retries)
        monkeypatch.setattr(profile_crud, "list_candidate_user_ids", _candidates)
        monkeypatch.setattr(profile_crud, "list_refresh_due_user_ids", _refresh)
        monkeypatch.setattr(tp, "generate_profile", _gen)

        summary = await tp.generate_due_profiles()
        assert calls == [7, 8]          # 重试优先、去重
        assert summary["generated"] == 2
        assert summary["retries"] == 1

    @pytest.mark.asyncio
    async def test_generate_due_profiles_swallows_per_user_failure(self, monkeypatch):
        import tasks.profile as tp
        from crud import profile as profile_crud

        async def _retries(db, **kw):
            return []

        async def _candidates(db, **kw):
            return [7, 8]

        async def _refresh(db, **kw):
            return []

        async def _gen(db, uid, generated_by=0):
            if uid == 7:
                raise profile_service.ProfileFailed()
            return types.SimpleNamespace(id=1)

        monkeypatch.setattr(tp, "AsyncSessionLocal", _FakeSessionCtx)
        monkeypatch.setattr(profile_crud, "list_retry_due_profiles", _retries)
        monkeypatch.setattr(profile_crud, "list_candidate_user_ids", _candidates)
        monkeypatch.setattr(profile_crud, "list_refresh_due_user_ids", _refresh)
        monkeypatch.setattr(tp, "generate_profile", _gen)

        summary = await tp.generate_due_profiles()
        assert summary["failed"] == 1 and summary["generated"] == 1

    def test_scheduler_disabled_by_default(self):
        import tasks.profile as tp
        from config import settings

        assert settings.PROFILE_JOB_ENABLED is False
        assert tp.start_profile_scheduler() is False    # 不应抛异常、不应启动


# ── M4：版本历史 + 管理端画像端点 ───────────────────────────────────────


class TestProfileHistoryAndAdmin:
    def test_history_returns_summaries(self, client, monkeypatch):
        from crud import profile as profile_crud

        rows = [
            types.SimpleNamespace(version=2, title_label="吃喝大户", risk_level="一般",
                                  status=1, period_end=TODAY, generated_by=0,
                                  updated_at=datetime(2026, 11, 5, 3, 30)),
            types.SimpleNamespace(version=1, title_label="均衡记账人", risk_level="低",
                                  status=3, period_end=date(2026, 10, 6), generated_by=0,
                                  updated_at=datetime(2026, 10, 6, 3, 30)),
        ]

        async def _history(db, uid, limit=10):
            assert limit == 20
            return rows

        monkeypatch.setattr(profile_crud, "list_history", _history)
        body = client.get("/api/ai/profile/history", params={"limit": 20}).json()
        assert [i["version"] for i in body["items"]] == [2, 1]
        assert body["items"][1]["status"] == 3        # 归档行也在历史里

    def test_admin_list_profiles_envelope(self, client, monkeypatch):
        from crud import profile as profile_crud

        row = _fake_profile_row()
        row.user_id = 7
        row.retry_count = 2
        row.last_error = "db down"

        async def _list(db, **kw):
            assert kw["user_id"] == 7 and kw["status"] == 2
            return [row], 1

        monkeypatch.setattr(profile_crud, "list_admin_profiles", _list)
        body = client.get("/api/admin/profiles",
                          params={"userId": 7, "status": 2}).json()
        assert body["code"] == 200                    # 管理端信封
        assert body["data"]["total"] == 1
        assert body["data"]["records"][0]["retryCount"] == 2
        assert body["data"]["records"][0]["lastError"] == "db down"

    def test_admin_regenerate_archives_failed_then_generates(self, client, monkeypatch):
        from crud import profile as profile_crud

        calls = []

        async def _archive(db, uid):
            calls.append(("archive", uid))
            return 1

        async def _gen(db, uid, generated_by=0):
            calls.append(("generate", uid, generated_by))
            return _fake_profile_row(generated_by=2)

        monkeypatch.setattr(profile_crud, "archive_failed_rows", _archive)
        monkeypatch.setattr(profile_service, "generate_profile", _gen)
        body = client.post("/api/admin/profiles/7/regenerate").json()
        assert calls == [("archive", 7), ("generate", 7, 2)]
        assert body["code"] == 200
        assert body["data"]["profile"]["generatedBy"] == 2

    def test_admin_regenerate_not_eligible_is_400(self, client, monkeypatch):
        from crud import profile as profile_crud

        async def _archive(db, uid):
            return 0

        async def _gen(db, uid, generated_by=0):
            raise profile_service.ProfileNotEligible()

        monkeypatch.setattr(profile_crud, "archive_failed_rows", _archive)
        monkeypatch.setattr(profile_service, "generate_profile", _gen)
        r = client.post("/api/admin/profiles/7/regenerate")
        assert r.status_code == 400
        assert "30 天" in r.json()["message"] or "30" in str(r.json())

    def test_profile_scheduler_records_last_run(self, monkeypatch):
        import tasks.profile as tp
        from crud import profile as profile_crud

        async def _empty(db, **kw):
            return []

        async def _none(db, **kw):
            return []

        monkeypatch.setattr(tp, "AsyncSessionLocal", _FakeSessionCtx)
        monkeypatch.setattr(profile_crud, "list_retry_due_profiles", _empty)
        monkeypatch.setattr(profile_crud, "list_candidate_user_ids", _none)
        monkeypatch.setattr(profile_crud, "list_refresh_due_user_ids", _none)

        import asyncio
        asyncio.get_event_loop_policy()
        summary = asyncio.run(tp.generate_due_profiles())
        assert summary["generated"] == 0
        run = tp.last_run()
        assert run is not None and run["total"] == 0 and run["at"] > 0
