"""用户财务画像服务 — 资格判定、统计快照、称号规则引擎、生成编排与缓存

设计要点（docs/AI对话模块重构方案_画像与知识RAG.md §5.1）：

- **数字全部系统计算**（crud/statistics.get_range_*，caliber_version=1）；
  LLM 只写一段叙述（ai/profile_chain.py，永不抛异常），画像永不因 LLM 故障缺席；
- **称号纯规则**（TITLE_RULE_VERSION 版本化、顺序取首个命中）：同输入恒同输出，
  LLM 不参与选称号——满足「明确生成规则、不随机、不夸张」的要求；
- 生成编排：占单飞锁（status=0 行，uk(user_id,version) 兜底）→ 统计 → 规则 →
  LLM 描述 → 回写 status=1 + 归档旧行；失败置 status=2 按退避重试；
- 对话注入走进程内 TTL 缓存：命中时聊天路径零 DB 查询，未命中一次索引点查；
  生成成功即失效缓存。
"""

import logging
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from ai import profile_chain
from config import settings
from crud import profile as profile_crud
from crud.statistics import get_range_category_stats, get_range_summary
from models.profile import UserFinancialProfile
from services.common import error_body as _error
from services.guard import concurrency_body

logger = logging.getLogger(__name__)


# ── 领域异常：code 与方案 §3.4 错误码表一一对应 ─────────────────────────


class ProfileError(Exception):
    """画像业务失败的基类：HTTP 200 裸 error + code（AI 模块契约）"""

    code = "PROFILE_FAILED"
    message = "画像生成失败"

    def __init__(self, message: str | None = None):
        super().__init__(message or self.message)
        if message:
            self.message = message

    def body(self) -> dict:
        return _error(self.message, code=self.code)


class ProfileNotEligible(ProfileError):
    code = "PROFILE_NOT_ELIGIBLE"
    message = "连续记账满 30 天后可生成财务画像，再坚持一下"


class ProfileGenerating(ProfileError):
    code = "PROFILE_GENERATING"
    message = "画像正在生成中，请稍后查看"


class ProfileRateLimited(ProfileError):
    code = "PROFILE_RATE_LIMITED"
    message = "今天已经刷新过画像了，明天再来吧"


class ProfileFailed(ProfileError):
    code = "PROFILE_FAILED"
    message = "画像生成暂时失败，请稍后再试"


# ── 纯函数：资格判定（C2 默认口径）──────────────────────────────────────


def longest_consecutive_run(dates: list[date]) -> int:
    """最长连续记账天数：dates 需升序去重；相邻日期差 1 天即连续。

    资格口径（C2 严格）：只要历史上**存在**一个 ≥PROFILE_REQUIRED_DAYS 的连续
    窗口即达标——画像反映的是已发生的记账行为，不因后续断记消失。
    """
    best = 0
    run = 0
    prev: date | None = None
    for d in dates:
        run = run + 1 if (prev is not None and (d - prev).days == 1) else 1
        if run > best:
            best = run
        prev = d
    return best


def trailing_consecutive_days(dates: list[date]) -> int:
    """尾随连续记账天数：从最近一次记账日往前数，断一天即清零。

    用于前端展示「已连续记账 N 天」的进度语义（与资格判定无关）。"""
    if not dates:
        return 0
    run = 1
    for i in range(len(dates) - 1, 0, -1):
        if (dates[i] - dates[i - 1]).days == 1:
            run += 1
        else:
            break
    return run


def streak_ending_at(dates: list[date], today: date) -> int:
    """以 today 结尾的连续记账天数（today 当天必须有记录，否则为 0）。

    用于 earliestEligibleDate 预估：假设用户从今天起每天记账，还需
    (REQUIRED - streak) 天达标。"""
    if not dates or dates[-1] != today:
        return 0
    run = 1
    for i in range(len(dates) - 1, 0, -1):
        if (dates[i] - dates[i - 1]).days == 1:
            run += 1
        else:
            break
    return run


async def get_eligibility(
    db: AsyncSession, user_id: int, today: date | None = None,
) -> dict:
    """资格判定结果（GET /profile 的 eligibility 字段）"""
    today = today or date.today()
    dates = await profile_crud.get_distinct_record_dates(db, user_id)
    best = longest_consecutive_run(dates)
    trail = trailing_consecutive_days(dates)
    eligible = best >= settings.PROFILE_REQUIRED_DAYS
    earliest = None
    if not eligible:
        # 假设从今天起每天记账：今天有记录则连击继续，否则从今天重新起算
        need = settings.PROFILE_REQUIRED_DAYS - streak_ending_at(dates, today)
        earliest = (today + timedelta(days=max(need, 0))).isoformat()
    return {
        "eligible": eligible,
        "requiredDays": settings.PROFILE_REQUIRED_DAYS,
        "consecutiveDays": trail,
        "longestStreak": best,
        "earliestEligibleDate": earliest,
    }


# ── 纯函数：统计快照组包（金额一律字符串 Decimal）───────────────────────

def _fmt_decimal(value) -> str:
    """Decimal → 定长两位小数字符串（JSON 快照禁 float 存钱的口径落点）"""
    from decimal import Decimal
    return str(Decimal(value).quantize(Decimal("0.01")))


def build_snapshot_from_rows(
    *,
    today: date,
    window_start: date,
    income,
    expense,
    category_rows: list,
    recorded_days: int,
    record_count: int,
) -> dict:
    """由聚合结果组 stats_snapshot（caliber_version=1，纯函数可单测）。

    派生指标口径：savings_rate=(income-expense)/income（income≤0 为 null）；
    share=分类金额/总支出；expenseConcentration=Top3 份额和；
    avgDailyExpense=总支出/记账天数。百分比四舍五入 1 位小数，
    规则引擎（decide_title/decide_risk）基于同一份舍入值判定——
    **所见即所判**，避免「显示 44.9%、规则按 45% 命中」的口径分裂。"""
    expense_f = float(expense)
    income_f = float(income)
    top = []
    for category_id, name, amount in category_rows[:5]:
        amt = float(amount)
        share = round(amt / expense_f * 100, 1) if expense_f > 0 else 0.0
        top.append({
            "categoryId": category_id,
            "name": name,
            "amount": _fmt_decimal(amount),
            "share": share,
        })
    savings_rate = (
        round((income_f - expense_f) / income_f * 100, 1) if income_f > 0 else None
    )
    return {
        "periodStart": window_start.isoformat(),
        "periodEnd": today.isoformat(),
        "recordedDays": recorded_days,
        "recordCount": record_count,
        "totalIncome": _fmt_decimal(income),
        "totalExpense": _fmt_decimal(expense),
        "savingsRate": savings_rate,
        "avgDailyExpense": (
            _fmt_decimal(expense / recorded_days) if recorded_days > 0 else "0.00"
        ),
        "topCategories": top,
        "expenseConcentration": round(sum(t["share"] for t in top[:3]), 1),
    }


async def build_stats_snapshot(
    db: AsyncSession, user_id: int, today: date | None = None,
) -> dict | None:
    """统计窗口聚合。无任何记账记录时返回 None（调用方按生成失败处理）。

    窗口 = [max(生成日-(WINDOW-1), 首记日), 生成日]，闭区间；查询用半开区间
    [start, today+1)。三条查询**顺序 await**——同一 AsyncSession 禁止并发
    execute（口径同 ai/context.py 的说明）。"""
    today = today or date.today()
    first_date = await profile_crud.get_first_record_date(db, user_id)
    if first_date is None:
        return None
    window_start = max(
        today - timedelta(days=settings.PROFILE_WINDOW_DAYS - 1), first_date
    )
    end_exclusive = today + timedelta(days=1)

    income, expense = await get_range_summary(db, user_id, window_start, end_exclusive)
    category_rows = await get_range_category_stats(
        db, user_id, window_start, end_exclusive, stat_type=0
    )
    recorded_days, record_count = await profile_crud.get_window_day_stats(
        db, user_id, window_start, end_exclusive
    )
    return build_snapshot_from_rows(
        today=today, window_start=window_start, income=income, expense=expense,
        category_rows=category_rows, recorded_days=recorded_days,
        record_count=record_count,
    )


# ── 纯函数：称号 / 风险 / 亮点规则引擎（TITLE_RULE_VERSION=1）───────────
# 顺序取首个命中；同一 stats 恒产出同一称号（金集单测锁死）。
# 措辞原则：称号只表达正向/中性事实，负面判断一律放 risk_level，
# 不出现「月光」「剁手」等夸张或贬义文案。

TITLE_RULE_VERSION = 1

# top1 份额 ≥45% 时的分类称号映射；未映射分类回落「{分类名}达人」
CATEGORY_TITLE_MAP: dict[str, tuple[str, str]] = {
    "餐饮": ("foodie", "吃喝大户"),
    "交通": ("commuter", "通勤达人"),
    "居住": ("homie", "居家当家"),
    "娱乐": ("funseeker", "快乐体验官"),
    "教育": ("learner", "充电达人"),
    "医疗": ("wellness", "健康管家"),
    "宠物": ("petlover", "铲屎官大户"),
}

# 结余率参考线（50/30/20 法则的储蓄侧）；top1 份额参考线为支出的 50%
SAVINGS_RATE_GOOD_LINE = 30.0
SAVINGS_RATE_REF_LINE = 20.0
TOP_SHARE_DOMINANT_LINE = 50.0


def decide_title(snapshot: dict) -> tuple[str, str]:
    """规则引擎：返回 (title_code, title_label)。规则序见各分支注释。"""
    recorded_days = snapshot["recordedDays"]
    savings_rate = snapshot["savingsRate"]
    expense_f = float(snapshot["totalExpense"])
    top = snapshot["topCategories"]
    top_name = top[0]["name"] if top else None
    top_share = top[0]["share"] if top else 0.0

    # 序 0：窗口内没有任何支出 → 数据尚少，不给消费倾向称号
    if expense_f <= 0:
        code, label = "rookie", "记账新人"
    # 序 1：储蓄率 ≥30%（50/30/20 法则的储蓄线之上）
    elif savings_rate is not None and savings_rate >= SAVINGS_RATE_GOOD_LINE:
        code, label = "saver", "储蓄小能手"
    # 序 2：top1 份额 ≥45% 且命中分类映射；未映射回落「{分类名}达人」
    elif top_name is not None and top_share >= 45:
        code, label = CATEGORY_TITLE_MAP.get(top_name, ("focused", f"{top_name}达人"))
    # 序 3：top1 份额 ≥35%
    elif top_name is not None and top_share >= 35:
        code, label = f"keen_{top_name}", f"{top_name}爱好者"
    # 序 4：Top3 集中度 ≥75%（支出方向高度集中但未到单类主导）
    elif top_name is not None and snapshot["expenseConcentration"] >= 75:
        code, label = "focused", f"{top_name}主导型"
    # 序 5：收不抵支（income>0 且支出>收入）——中性称号，风险信息放 risk_level
    elif savings_rate is not None and savings_rate < 0:
        code, label = "rebalancer", "收支平衡练习生"
    # 序 6：兜底
    else:
        code, label = "balanced", "均衡记账人"

    # 修饰：记账 ≤60 天加「新晋」前缀（rookie 本身已是新人语义，不加）
    if recorded_days <= 60 and code != "rookie":
        label = f"新晋{label}"
    return code, label


def decide_risk(snapshot: dict) -> str:
    """风险等级（低/一般/高，复用 ExpenseAnalysis 枚举）。确定性规则：

    - 高：收不抵支（结余率 <0），或单类支出占比 ≥60%（过度集中）；
    - 低：结余率 ≥20% 且 top1 占比 <35%（均衡且有结余）；
    - 其余为一般（含数据不足——不因「没数据」报高风险）。"""
    savings_rate = snapshot["savingsRate"]
    top = snapshot["topCategories"]
    top_share = top[0]["share"] if top else 0.0

    if (savings_rate is not None and savings_rate < 0) or top_share >= 60:
        return "高"
    if (savings_rate is not None and savings_rate >= SAVINGS_RATE_REF_LINE
            and top_share < 35):
        return "低"
    return "一般"


def build_highlights(snapshot: dict) -> list[str]:
    """亮点/风险事实条目（2~4 条，全部规则产出、数字来自快照）"""
    out: list[str] = []
    savings_rate = snapshot["savingsRate"]
    top = snapshot["topCategories"]

    if snapshot["recordedDays"] > 0:
        coverage = round(snapshot["recordedDays"] / settings.PROFILE_WINDOW_DAYS * 100)
        out.append(f"近 {settings.PROFILE_WINDOW_DAYS} 天里有 "
                   f"{snapshot['recordedDays']} 天在记账（覆盖约 {coverage}%）")
    if savings_rate is None:
        out.append("窗口内没有收入记录，暂无法计算结余率")
    elif savings_rate >= SAVINGS_RATE_GOOD_LINE:
        out.append(f"结余率 {savings_rate}%，高于 {SAVINGS_RATE_GOOD_LINE:.0f}% 的参考线，储蓄习惯很好")
    elif savings_rate >= SAVINGS_RATE_REF_LINE:
        out.append(f"结余率 {savings_rate}%，达到 {SAVINGS_RATE_REF_LINE:.0f}% 参考线")
    elif savings_rate >= 0:
        out.append(f"结余率 {savings_rate}%，低于 {SAVINGS_RATE_REF_LINE:.0f}% 参考线，支出有收紧空间")
    else:
        out.append(f"结余率 {savings_rate}%，本期支出超过收入，建议关注收支平衡")
    if top:
        t = top[0]
        flag = "支出高度集中在" if t["share"] >= TOP_SHARE_DOMINANT_LINE else "支出最多的方向是"
        out.append(f"{flag}{t['name']}，占 {t['share']}%")
    if snapshot["expenseConcentration"] >= 75 and len(top) >= 3:
        out.append(f"前三大类合计占 {snapshot['expenseConcentration']}%，消费方向比较固定")
    return out[:4]


# ── 生成编排 ────────────────────────────────────────────────────────────

async def reclaim_stale_generations(
    db: AsyncSession, user_id: int | None = None,
) -> int:
    """回收超过租约的画像生成锁；手动、定时和管理员重建共用。"""
    cutoff = datetime.now() - timedelta(seconds=settings.PROFILE_GENERATION_LEASE_SECONDS)
    return await profile_crud.reclaim_stale_generating_profiles(
        db, cutoff=cutoff, user_id=user_id,
        max_retry=settings.PROFILE_MAX_RETRY,
        backoff_minutes=settings.PROFILE_RETRY_BACKOFF_MINUTES,
    )


async def generate_profile(
    db: AsyncSession, user_id: int, *, generated_by: int = 0,
) -> UserFinancialProfile:
    """生成/刷新画像，返回生效行。业务失败抛 ProfileError 子类。

    流程：冷却（仅手动）→ 资格 → 占单飞锁（复用可重试失败行 / 插新行）→
    统计 → 规则 → LLM 描述 → 回写生效 + 归档旧行。任何一步失败都把行置
    status=2 并安排退避重试，再以 ProfileFailed 向调用方报告。

    generated_by：0=定时任务 1=用户手动 2=管理员（审计字段）。"""
    # 先回收可能已崩溃的旧生成锁，避免 status=0 永久阻断后续刷新。
    await reclaim_stale_generations(db, user_id)

    # 1) 手动刷新冷却（按 generated_by=1 的当日记录判重，DB 时钟口径）
    if generated_by == 1 and await profile_crud.has_manual_generation_today(db, user_id):
        raise ProfileRateLimited()

    # 2) 资格（连续记账满 30 个自然日，C2 严格口径）
    elig = await get_eligibility(db, user_id)
    if not elig["eligible"]:
        raise ProfileNotEligible()

    # 3) 占单飞锁
    if await profile_crud.get_generating_profile(db, user_id) is not None:
        raise ProfileGenerating()

    failed = await profile_crud.get_failed_profile(db, user_id)
    if failed is not None:
        if (failed.retry_count or 0) >= settings.PROFILE_MAX_RETRY:
            # 置死行：不再自动/手动重试（P2 管理员端点可强制重建）
            raise ProfileFailed("画像生成多次失败，请联系管理员或稍后再试")
        row = await profile_crud.mark_running(db, failed.id)
        if row is None:
            raise ProfileGenerating()
    else:
        version = await profile_crud.next_version(db, user_id)
        row = await profile_crud.create_generation_row(db, user_id, version)
        if row is None:   # 撞 uk(user_id, version)：并发刷新
            raise ProfileGenerating()

    # 4) 统计 → 规则 → LLM 描述（LLM 链永不抛异常，这里只防统计/DB 故障）
    try:
        snapshot = await build_stats_snapshot(db, user_id)
        if snapshot is None:
            raise RuntimeError("窗口内没有任何记账记录")
        title_code, title_label = decide_title(snapshot)
        risk = decide_risk(snapshot)
        highlights = build_highlights(snapshot)
        description, desc_source, model_name = await profile_chain.generate_description(
            snapshot, title_label, risk_level=risk, user_id=user_id,
        )
    except Exception as e:
        logger.exception("profile generation failed, user_id=%s", user_id)
        await profile_crud.mark_failed(
            db, row.id, str(e),
            max_retry=settings.PROFILE_MAX_RETRY,
            backoff_minutes=settings.PROFILE_RETRY_BACKOFF_MINUTES,
        )
        raise ProfileFailed() from e

    # 5) 回写生效 + 归档旧行（同一事务）
    row = await profile_crud.finalize_profile(
        db, row.id, user_id,
        period_start=date.fromisoformat(snapshot["periodStart"]),
        period_end=date.fromisoformat(snapshot["periodEnd"]),
        recorded_days=snapshot["recordedDays"],
        record_count=snapshot["recordCount"],
        stats_snapshot=snapshot,
        title_code=title_code,
        title_label=title_label,
        title_rule_version=TITLE_RULE_VERSION,
        risk_level=risk,
        highlights=highlights,
        description=description,
        description_source=desc_source,
        model=model_name,
        generated_by=generated_by,
        caliber_version=1,
        prompt_version=profile_chain.PROMPT_VERSION,
        next_retry_at=None,
        last_error=None,
    )
    _invalidate_cache(user_id)
    logger.info("profile generated user_id=%s version=%s title=%s source=%s",
                user_id, row.version, title_label, desc_source)
    return row


# ── 查询视图（GET /profile）─────────────────────────────────────────────


def row_to_dict(row: UserFinancialProfile) -> dict:
    """生效画像的对外视图（字段名与方案 §3.1 出参一致）"""
    return {
        "titleCode": row.title_code,
        "title": row.title_label,
        "titleRuleVersion": row.title_rule_version,
        "riskLevel": row.risk_level,
        "description": row.description,
        "descriptionSource": row.description_source,
        "highlights": row.highlights or [],
        "stats": row.stats_snapshot,
        "generatedBy": row.generated_by,
        "version": row.version,
        "model": row.model,
        "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
    }


async def get_profile_view(db: AsyncSession, user_id: int) -> dict:
    """GET /api/ai/profile：{profile: {...}|null, eligibility: {...}}"""
    row = await profile_crud.get_active_profile(db, user_id)
    return {
        "profile": row_to_dict(row) if row else None,
        "eligibility": await get_eligibility(db, user_id),
    }


async def get_history_view(db: AsyncSession, user_id: int, limit: int = 10) -> dict:
    """GET /api/ai/profile/history：版本历史（含失败/归档行，新→旧）。

    只透出摘要字段（不重复全量 stats），前端按需展开。"""
    rows = await profile_crud.list_history(db, user_id, limit)
    return {
        "items": [
            {
                "version": r.version,
                "title": r.title_label,
                "riskLevel": r.risk_level,
                "status": r.status,
                "periodEnd": r.period_end.isoformat() if r.period_end else None,
                "generatedBy": r.generated_by,
                "updatedAt": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ],
    }


# ── 管理端（P2，方案 §3.1）──────────────────────────────────────────────


async def admin_list_profiles(
    db: AsyncSession, *, user_id: int | None = None,
    status: int | None = None, page: int = 1, size: int = 20,
) -> dict:
    """管理端画像列表：含失败原因/重试状态，供运维排查与置死行处置"""
    rows, total = await profile_crud.list_admin_profiles(
        db, user_id=user_id, status=status, page=page, size=size,
    )
    return {
        "records": [
            {
                "userId": r.user_id,
                "version": r.version,
                "title": r.title_label,
                "riskLevel": r.risk_level,
                "status": r.status,
                "generatedBy": r.generated_by,
                "retryCount": r.retry_count,
                "lastError": r.last_error,
                "periodEnd": r.period_end.isoformat() if r.period_end else None,
                "updatedAt": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "size": size,
    }


async def admin_regenerate(db: AsyncSession, user_id: int):
    """管理员强制重建画像（P2）：先归档置死失败行解锁，再按正常流程生成。

    业务失败抛 ProfileError（路由映射为管理端信封的 400）。"""
    await profile_crud.archive_failed_rows(db, user_id)
    row = await generate_profile(db, user_id, generated_by=2)
    return {"success": True, "profile": row_to_dict(row)}


async def manual_refresh(db: AsyncSession, user_id: int):
    """POST /api/ai/profile/refresh：手动刷新（成功 {"success,profile"}，业务失败裸 error+code）。

    并发护栏：占用户会员档的并发槽（与对话/分析同池，不扣 daily_analyze——
    画像是 30 天一次的低频操作，扣会员额度会显得「没花钱先扣量」，见方案 C11）；
    并发满返回 429 CONCURRENCY_LIMIT。"""
    from config.settings import MEMBERSHIP_PLANS
    from crud import membership as membership_crud
    from utils import ai_concurrency

    tier = await membership_crud.get_tier(db, user_id)
    plan = MEMBERSHIP_PLANS[tier]
    release = await ai_concurrency.try_acquire(user_id, plan["concurrency"])
    if release is None:
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=429,
            content=concurrency_body("操作太频繁，请稍后再试"),
        )
    try:
        row = await generate_profile(db, user_id, generated_by=1)
        return {"success": True, "profile": row_to_dict(row)}
    except ProfileError as e:
        return e.body()
    finally:
        release()


# ── 对话注入块 + 进程内 TTL 缓存 ────────────────────────────────────────

# user_id -> (过期时刻 monotonic, 注入块文本)；OrderedDict 兼作 LRU
_cache: "OrderedDict[int, tuple[float, str]]" = OrderedDict()


def _invalidate_cache(user_id: int) -> None:
    _cache.pop(user_id, None)


def clear_cache() -> None:
    """测试与运维用：清空全部缓存"""
    _cache.clear()


def render_profile_block(row: UserFinancialProfile) -> str:
    """生效画像 → 注入 system prompt 的块（≤7 行，数字全部来自已落库快照）"""
    stats = row.stats_snapshot or {}
    sr = stats.get("savingsRate")
    sr_line = f"{sr}%" if sr is not None else "暂无收入数据"
    top = stats.get("topCategories") or []
    top_line = "、".join(f"{t['name']} {t['share']}%" for t in top[:3]) or "（无）"
    return (
        f"\n\n[用户财务画像（系统 {row.period_end.isoformat()} 生成，称号规则 v{row.title_rule_version}）]\n"
        f"称号: {row.title_label}；风险等级: {row.risk_level}\n"
        f"统计窗口: {stats.get('periodStart')} ~ {stats.get('periodEnd')}"
        f"（记账 {stats.get('recordedDays', 0)} 天 / {stats.get('recordCount', 0)} 笔）\n"
        f"总收入: ¥{stats.get('totalIncome', '0.00')}"
        f"；总支出: ¥{stats.get('totalExpense', '0.00')}；结余率: {sr_line}\n"
        f"Top分类: {top_line}\n"
        "使用约束: 本块描述长期消费习惯，回答消费习惯、预算类问题时可引用；"
        "涉及具体金额、比例、排名时以 [财务数据块] 的实时数据为准，两者不一致以财务数据块为准。\n"
    )


async def get_cached_profile_block(db: AsyncSession, user_id: int) -> str:
    """带 TTL 缓存的注入块。命中：零 DB 查询；未命中：一次 (user_id,status) 索引点查。
    生成成功会失效缓存（generate_profile → _invalidate_cache），多 worker 下
    最多容忍一个 TTL 的陈旧窗口。"""
    now = time.monotonic()
    hit = _cache.get(user_id)
    if hit is not None and hit[0] > now:
        _cache.move_to_end(user_id)
        return hit[1]
    block = ""
    row = await profile_crud.get_active_profile(db, user_id)
    if row is not None:
        block = render_profile_block(row)
    _cache[user_id] = (now + settings.PROFILE_CACHE_TTL_SECONDS, block)
    while len(_cache) > settings.PROFILE_CACHE_MAX_ENTRIES:
        _cache.popitem(last=False)
    return block
