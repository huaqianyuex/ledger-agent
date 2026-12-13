"""自然语言记账编排 — 九步流程，与 HTTP 协议解耦

原实现在 routers/ai.py::bookkeeping（415 行单函数，9 个步骤 + 2 个闭包）。
这里做且只做两件事，**对外行为零改动**：

1. 按步骤拆成九个方法，``run()`` 一眼能看完；
2. 原来捕获 ``log`` / ``draft_log`` / ``parsed`` 的闭包（``_bk_fail`` /
   ``_preview_items``）改成实例方法，状态收进构造函数。

⚠️ 契约不变：返回裸 dict（preview/created/clarify/ignored/duplicate 五种
action + ``{"error"}``），HTTP 状态码由路由决定。

⚠️ 步骤顺序不可调整。两条被回归测试锁住的语义：
- 「成本闸门必须在日志占位之前」——占位 commit 后才发现超额会留下
  ``action='created'`` 的假成功脏日志；
- 「幂等短路不能计费」——duplicate 在触达 LLM 之前 return，不应扣配额。
"""

import hashlib
import logging
from datetime import date
from decimal import Decimal
from typing import Any, NamedTuple

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ai import category_alias as bk_alias
from ai import normalizers as bk_norm
from ai import retry as ai_retry
from ai import security as ai_security
from ai.bookkeeping_chain import parse_bookkeeping
from config.settings import (
    BK_LOW_CONFIDENCE,
    BK_PREVIEW_CACHE_MAX_ENTRIES,
    BK_PREVIEW_CACHE_TTL_SECONDS,
    BK_PREVIEW_RATE_LIMIT_PER_MIN,
)
from crud import ai as ai_crud
from crud import user as user_crud
from models.category import Category
from models.record import Record
from schemas.ai import (
    BkClarifyOut,
    BkCreatedOut,
    BkDuplicateOut,
    BkIgnoredOut,
    BkPreviewItem,
    BkRecordItem,
    BookkeepingIn,
)
from services.common import FlowAbort as _Abort
from services.common import error_body as _error
from services.quota import quota_gate
from utils.throttle import SlidingWindowRateLimiter, TtlCache

logger = logging.getLogger(__name__)

# 确认框（前端「金额确认卡」）的预览限流：dryRun=true 不写库、不计 daily_bookkeeping
# 配额，故必须另有成本闸门——预览仍会真实跑一次 LLM 解析。口径同 FAQ / 语音限流：
# 进程内滑动窗口，单 worker 语义。测试按模块路径 monkeypatch 本名字，勿改名。
bookkeeping_preview_rate_limiter = SlidingWindowRateLimiter(
    max_calls=BK_PREVIEW_RATE_LIMIT_PER_MIN, window=60
)

# 预览结果缓存：dryRun 预览已经真实跑过一次 LLM 解析，确认时按 previewId 读回同一份
# Parsed，**省掉第二次模型调用**——「确认」从「1 次 LLM + 若干 DB」降到「若干 DB」，
# 耗时由秒级降到毫秒级。
#
# 未命中一律回退重新解析（只影响速度、不影响正确性）：进程重启、多 worker、TTL 过期、
# 换用户/换消息、客户端未回传 previewId —— 这些情况都必须走回退分支。
bookkeeping_preview_cache = TtlCache(
    ttl=BK_PREVIEW_CACHE_TTL_SECONDS, max_entries=BK_PREVIEW_CACHE_MAX_ENTRIES
)


class NormalizedItem(NamedTuple):
    """归一化后的一条待入账记录

    保留原始下标 index —— 确认卡的 overrides 按 LLM 输出顺序定位，
    缺金额而被跳过的条目也在 parsed.items 里占一个下标，不能用数组位置代替。
    """

    index: int
    item: Any
    amount: Decimal
    date: date
    category: Any


def _cached_preview_parsed(
    preview_id: str | None,
    user_id: int,
    message: str,
    ledger_id: int | None = None,
):
    """按 previewId 取回预览时的解析结果；任一校验不过返回 None（调用方回退重新解析）。

    三重校验缺一不可：
    - ``user_id`` —— 防串号（A 的 previewId 被 B 拿来复用会读到 A 的解析结果）；
    - ``message``  —— 防「同一 previewId 换了另一条消息」，否则会把旧消息的解析结果
      套到新消息上，比慢更糟；
    - TTL（由缓存自身保证）—— 防陈旧结果被无限期复用。
    """
    if not preview_id:
        return None
    entry = bookkeeping_preview_cache.get(preview_id)
    if not entry:
        return None
    if (
        entry.get("user_id") != user_id
        or entry.get("message") != message
        or entry.get("ledger_id") != ledger_id
    ):
        return None
    parsed = entry.get("parsed")
    # 返回深拷贝：第 8 步会就地改写 item.type，直接交出缓存对象会让缓存被污染，
    # 同一 previewId 被复用第二次时读到已被改过的结果。
    return parsed.model_copy(deep=True) if parsed is not None else None


def _pack_record_item(
    *,
    record_id: int,
    amount: Any,
    type_: Any,
    category: Any,
    record_date: date,
    remark: str | None,
) -> BkRecordItem:
    """明细组包的**唯一入口**：created.records 与 duplicate.records 必须同口径。

    两处此前各写各的 ``BkRecordItem(...)``，duplicate 那份漏了 ``type``，
    于是 ``BkRecordItem.type`` 的默认值 1（收入）顶上来——重复提交一笔支出时，
    响应把它回显成收入。把字段口径收进一个函数后，新增字段只需改这里，
    不会再出现两条路径各漏一个字段的情况。

    ``category`` 缺失（分类被软删/未关联）时与 created 口径一致，回落展示「其他」。
    """
    return BkRecordItem(
        id=record_id,
        amount=float(amount),
        type=int(type_),
        category_id=category.id if category else None,
        category_name=category.name if category else "其他",
        record_date=record_date.isoformat(),
        remark=remark,
    )


class BookkeepingFlow:
    """一次自然语言记账请求的完整编排。

    用法::

        return await BookkeepingFlow(db, user_id, body).run()

    九步顺序有语义，不能重排：
      1 校验入参   2 装草稿    3 幂等短路
      4 计费      5 日志占位   6 解析
      7 意图过滤   8 归一化    9 出参
    """

    def __init__(
        self,
        db: AsyncSession,
        user_id: int,
        body: BookkeepingIn,
        ledger_id: int | None = None,
    ):
        self.db = db
        self.user_id = user_id
        self.body = body
        self.ledger_id = ledger_id

        self.message = ""
        self.draft_log = None
        self.log = None
        self.request_id = ""
        self.dedup_hash = ""
        self.parsed = None
        self.today = date.today()
        self.cat_rows: list = []
        self.user_cats: list = []
        self.sys_cats: list = []
        self.ok_items: list[NormalizedItem] = []
        self.skipped_idx: list[int] = []
        self.warnings: list[str] = []
        self.parse_payload: dict = {}

    async def run(self) -> dict:
        try:
            self._validate()
            await self._load_draft()
            await self._short_circuit_duplicate()
            await self._charge()
            await self._reserve_log()
            await self._parse()
            await self._reject_non_expense()
            await self._normalize_items()
            return await self._emit()
        except _Abort as abort:
            return abort.response

    # ── 第 1 步：入参校验 ──────────────────────────────────────────────

    def _validate(self) -> None:
        message = (self.body.message or "").strip()
        if not message:
            raise _Abort(_error("缺少参数: message"))
        if len(message) > 500:
            raise _Abort(_error("消息过长，最多 500 字"))
        self.message = message

    # ── 第 2 步：会话归属 + 草稿续写 ───────────────────────────────────

    async def _load_draft(self) -> None:
        """会话可空（不传则不落会话消息）；draftId 命中时把草稿原文拼进本次消息。

        历史版本 draft_id 收而不使用，导致「缺金额 → 追问 → 回复金额 → 入账」
        链路断裂（P1-4）。
        """
        if self.body.session_id:
            session = await ai_crud.get_user_session(
                self.db, self.body.session_id, self.user_id
            )
            if session is None:
                raise _Abort(_error("会话不存在"))

        if self.body.draft_id is None:
            return

        draft = await ai_crud.get_bookkeeping_log(self.db, self.body.draft_id)
        if (
            draft is None
            or draft.user_id != self.user_id
            or draft.ledger_id != self.ledger_id
            or draft.status != 0
            or draft.action != "clarify"
        ):
            raise _Abort(_error("草稿不存在或已过期"))
        self.draft_log = draft
        # 拼接为一条完整描述（限 500 字，与 BookkeepingIn.message 上限一致）
        self.message = f"{draft.raw_text} {self.message}".strip()[:500]

    # ── 第 3 步：幂等检查（force=true 跳过弱幂等窗口，强幂等仍生效）──────

    async def _short_circuit_duplicate(self) -> None:
        normalized = " ".join(self.message.split())
        self.dedup_hash = hashlib.sha256(
            f"{self.user_id}|{self.ledger_id or 0}|{normalized}".encode()
        ).hexdigest()

        hit = None
        if self.body.client_msg_id:
            hit = await ai_crud.find_log_by_client_msg(
                self.db, self.user_id, self.body.client_msg_id
            )
        if hit is None and not self.body.force:
            hit = await ai_crud.find_recent_by_dedup(
                self.db, self.user_id, self.dedup_hash, 300
            )

        if hit is not None and hit.record_ids:
            raise _Abort(await self._duplicate_response(hit))

    async def _duplicate_response(self, hit) -> dict:
        """按命中的首次日志组包 duplicate 响应（预检查与撞键兜底共用）

        传入 user_id 后 get_records_by_ids 会附加归属过滤，避免日志中 record_ids
        被拼入他人 ID 后回显（P2-4.5）。

        ⚠️ 明细必须与 created 走**同一个组包函数**：此前这里漏传 ``type``，
        而 ``BkRecordItem.type`` 默认 1（收入），导致重复提交一笔**支出**时
        回显成收入——前端确认卡按该字段渲染「支出/收入」标签，用户会看到
        记账类型被悄悄改掉。字段同口径由 :func:`_pack_record_item` 统一保证。
        """
        dup_rows = await ai_crud.get_records_by_ids(
            self.db, hit.record_ids or [], user_id=self.user_id
        )
        first = dup_rows[0][0] if dup_rows else None
        return BkDuplicateOut(
            request_id=ai_crud.new_id("bk"),
            origin_request_id=hit.request_id,
            records=[
                _pack_record_item(
                    record_id=record.id,
                    amount=record.amount,
                    type_=record.type,
                    category=category,
                    record_date=record.date,
                    remark=record.remark,
                )
                for record, category in dup_rows
            ],
            echo=(
                f"这条我已经记过啦（#{first.id} · ¥{float(first.amount):.2f}），没有重复记账。"
                if first else "这条我已经记过啦，没有重复记账。"
            ),
            hint="如果确实要再记一笔，请重新发送并带上 force=true。",
        ).model_dump(by_alias=True)

    # ── 第 4 步：成本闸门（dryRun 预览 / 真正落库 两种口径，勿混用）──────

    async def _charge(self) -> None:
        """幂等/duplicate 短路的请求在第 3 步已返回，走不到这里，不计费。

        配额只在**真正落库**的那一次计：dryRun=true 只解析不入账，若它也扣一次
        daily_bookkeeping，则「预览 → 确认」确认框流程会让一次记账扣掉 2 次额度
        （免费档 daily_bookkeeping=5 → 实际只剩 2.5 次）。预览仍要真实调用一次
        LLM 解析，不是免费操作，因此改用独立滑动窗口限流防刷。

        bookkeeping 前端只消费裸 {"error"}，故用 HTTP 200 + error 文案
        （与 chat 的 429 二选一，勿混用）。
        """
        if self.body.dry_run:
            ok, retry_after = bookkeeping_preview_rate_limiter.allow(
                f"bk-preview:{self.user_id}"
            )
            if not ok:
                raise _Abort(_error(
                    f"预览太频繁，请 {retry_after} 秒后再试", code="RATE_LIMIT"
                ))
            return

        quota_error = await quota_gate(self.db, self.user_id, "bookkeeping")
        if quota_error:
            raise _Abort(_error(quota_error["error"], code=quota_error["code"]))

    # ── 第 5 步：先 INSERT 日志占位（唯一键 uk_abk_client_msg 兜底并发）──

    async def _reserve_log(self) -> None:
        """dry_run 不写日志、不参与去重。占位必须先 commit，撞键才有意义。"""
        self.request_id = ai_crud.new_id("bk")
        if self.body.dry_run:
            return

        try:
            self.log = await ai_crud.create_bookkeeping_log(
                self.db,
                request_id=self.request_id,
                user_id=self.user_id,
                ledger_id=self.ledger_id,
                session_id=self.body.session_id,
                client_msg_id=self.body.client_msg_id,
                dedup_hash=self.dedup_hash,
                raw_text=self.message,
                source=self.body.source if self.body.source in ("text", "voice") else "text",
                intent="bookkeeping",   # 占位，第 6/9 步按解析结果回写
                action="created",       # 占位，第 9 步回写为准
                status=1,
                parent_id=self.draft_log.id if self.draft_log else None,
            )
            # 新日志已建立，同事务将旧草稿标记为已消费（status=2），避免下一次重复续写
            if self.draft_log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.draft_log.id, status=2
                )
            await self.db.commit()
        except IntegrityError:
            await self._recover_from_conflict()

    async def _recover_from_conflict(self) -> None:
        """撞 uk_abk_client_msg。分两种情况，必须区分，否则用户会被永久卡死：

        a) 首次请求真的还在处理中/已完成 -> 回显 duplicate
        b) 首次请求已经死了（进程被 kill、OOM、断电），日志占着键但没产出 record
           —— find_log_by_client_msg 刻意只认 status=1 且 record_ids 非空，所以
           查不到。此时必须释放该键并让用户重试，否则同一 clientMsgId 永远返回
           「请求处理中」。
        """
        first = await ai_crud.find_log_by_client_msg(
            self.db, self.user_id, self.body.client_msg_id
        )
        if first and first.record_ids:
            raise _Abort(await self._duplicate_response(first))

        dead = await ai_crud.find_any_by_client_msg(
            self.db, self.user_id, self.body.client_msg_id
        )
        if dead is not None and not dead.record_ids:
            # 死日志：无 record 说明从未成功入账，释放幂等键
            await ai_crud.release_client_msg_id(self.db, dead.id)
            await self.db.commit()
            logger.warning(
                "released stale idempotency key: log_id=%s user_id=%s action=%s",
                dead.id, self.user_id, dead.action,
            )
            raise _Abort(_error("上一次请求未完成，请重新发送"))

        raise _Abort(_error("请求处理中，请稍后重试"))

    async def _fail(self, msg: str, *, stage: str = "unknown",
                    code: str | None = None) -> None:
        """解析/校验失败善后：占位日志回写 error（status=0），被消费的草稿恢复为 0，
        避免留下 action='created' 的脏日志或断掉追问续写链。配额不回退（防刷惯例）。

        error_msg 记录「阶段:中文原因」，用于事后分析失败率与失败类型分布。
        落库前截断到 200 字，防止上游报错把内部路径/连接串带进库。

        ⚠️ 必须释放幂等键：本条没产出 record，却占着 uk_abk_client_msg。
        两个去重查询都要求 status=1 且 record_ids 非空，查不到它；用户若用
        **同一个 clientMsgId** 重试（这正是客户端幂等键的用途——弱网重发），
        会直接撞唯一键，走到 IntegrityError 分支后又查不到成功日志，于是永远
        返回「请求处理中」，再也记不进去。
        """
        detail = f"{stage}: {msg}"[:200]
        try:
            if self.log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.log.id, action="error", status=0,
                    error_msg=detail, client_msg_id=None,
                )
            if self.draft_log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.draft_log.id, status=0
                )
            if self.log is not None or self.draft_log is not None:
                await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.exception(
                "bookkeeping fail-log cleanup error, user_id=%s", self.user_id
            )
        raise _Abort(_error(msg, code=code))

    # ── 第 6 步：查可用分类 + LLM 解析（命中预览缓存则跳过）────────────

    async def _parse(self) -> None:
        """分类查询与解析共用一个 try：分类表都查不出来时同样只能走解析失败文案。"""
        self.today = date.today()
        # 预览请求自己就是缓存产出方，不走缓存；只有确认请求才尝试复用。
        cached = None if self.body.dry_run else _cached_preview_parsed(
            self.body.preview_id, self.user_id, self.message, self.ledger_id
        )
        try:
            if self.ledger_id is None:
                visibility = or_(
                    Category.user_id == self.user_id,
                    Category.user_id.is_(None),
                )
            else:
                visibility = (Category.ledger_id == self.ledger_id) | (
                    Category.ledger_id.is_(None) & Category.user_id.is_(None)
                )
            rows = (await self.db.execute(
                select(Category).where(
                    Category.status == 1,   # 禁用分类不可被 AI 选中入账（与创建账单口径一致）
                    visibility,
                )
            )).scalars().all()
            self.cat_rows = list(rows)
            # 用户自定义分类放前面，resolve_category 的精确匹配优先命中自定义
            self.user_cats = [c for c in rows if getattr(c, "ledger_id", None) == self.ledger_id and c.user_id == self.user_id]
            self.sys_cats = [c for c in rows if getattr(c, "ledger_id", None) is None and c.user_id is None]

            if cached is not None:
                # 命中预览缓存：直接复用解析结果。分类仍走上面的实时分类表，
                # 因此用户在预览与确认之间新增/禁用的分类同样生效。
                self.parsed = cached
            else:
                self.parsed = await parse_bookkeeping(
                    ai_security.sanitize_for_prompt(self.message),
                    self.today.isoformat(),
                    [c.name for c in rows],
                    user_id=self.user_id,
                )
        except Exception as e:
            logger.exception("bookkeeping parse failed, user_id=%s", self.user_id)
            # 上游过载 ≠ 用户说法有问题：过载时让用户「换个说法」纯属误导
            # （改了也一样失败），且会在审计日志里把上游故障记成用户的解析失败（P1-6）。
            if ai_retry.is_upstream_busy(e):
                await self._fail(
                    "AI 助手当前繁忙，请稍后重试",
                    stage="upstream_busy", code="UPSTREAM_BUSY",
                )
            await self._fail("记账解析失败，请换个说法再试", stage="parse")

        # 审计载荷：parse_json 全项目只写不读，用保留键追加 overrides 记录是安全的
        self.parse_payload = self.parsed.model_dump()
        if self.body.overrides:
            self.parse_payload["_applied_overrides"] = [
                o.model_dump(by_alias=True) for o in self.body.overrides
            ]

    # ── 第 7 步：意图过滤 -> ignored ────────────────────────────────────

    async def _reject_non_expense(self) -> None:
        parsed = self.parsed
        if parsed.intent in ("query", "chitchat") or (
            parsed.intent == "bookkeeping"
            and not any(i.is_expense_related for i in parsed.items)
        ):
            if self.log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.log.id, action="ignored",
                    intent=parsed.intent, parse_json=self.parse_payload,
                )
                await self.db.commit()
            raise _Abort(BkIgnoredOut(
                request_id=self.request_id,
                reason="not_expense",
                echo="这不像一笔消费记录，我没有记账。想记账可以说「今天打车花了18块」。",
            ).model_dump(by_alias=True))

    # ── 第 8 步：条目数校验 + 逐条归一化（保留 parsed.items 原始下标）───

    async def _normalize_items(self) -> None:
        """原实现用 continue 跳过缺金额条目时把下标丢了，确认卡（overrides）
        无法定位第 N 笔，故 NormalizedItem 显式携带 index。"""
        parsed = self.parsed
        if len(parsed.items) > 10:
            await self._fail("一次最多识别 10 笔消费，请分开发送", stage="too_many_items")

        ov_map = {o.index: o for o in (self.body.overrides or [])}
        fallback_count = 0     # 归入「其他」的条目数
        low_conf_count = 0     # 低于 BK_LOW_CONFIDENCE 的条目数

        for idx, item in enumerate(parsed.items):
            ov = ov_map.get(idx)
            override_type = ov is not None and ov.type is not None

            # 金额：override 优先，走同一套范围校验（超限会被归 None，进 clarify 不猜测）
            amount = bk_norm.normalize_amount(item.amount_raw, item.amount)
            if ov is not None and ov.amount is not None:
                amount = bk_norm.normalize_amount(None, ov.amount)
            if amount is None:
                self.skipped_idx.append(idx)
                continue

            # 日期
            if ov is not None and ov.date:
                try:
                    rec_date = date.fromisoformat(ov.date)
                except ValueError:
                    await self._fail("日期格式应为 yyyy-MM-dd", stage="bad_date")
            else:
                rec_date = bk_norm.normalize_date(item.date_expr, item.date, self.today)

            # 收支类型：用户显式 override 优先；LLM 漏传时不再默认「收入」，改由分类推导
            if override_type:
                item.type = ov.type

            # 分类：override 指定时做归属 + 类型一致性校验（对齐 amend 的口径）
            if ov is not None and ov.category_id is not None:
                cat = next((c for c in self.cat_rows if c.id == ov.category_id), None)
                if cat is None:
                    await self._fail("分类不存在或不可用", stage="bad_category_override")
                if override_type and cat.type != item.type:
                    await self._fail("分类类型与收支类型不一致", stage="category_type_mismatch")
                fallback = False
            else:
                cat, fallback = bk_alias.resolve_category(
                    item.category_name, self.user_cats + self.sys_cats
                )

            if ov is not None and ov.remark is not None:
                item.remark = ov.remark[:200] or None

            if fallback:
                cat = next((c for c in self.cat_rows if c.name == "其他"), None)
                if cat is None:
                    # 归类失败且系统没有「其他」分类：中止本单。
                    # 继续走会在 NOT NULL 列 records.category_id 插 NULL 触发 IntegrityError（P0）
                    await self._fail(
                        "未识别到明确分类，且系统缺少「其他」分类，请先创建后重试",
                        stage="no_fallback_category",
                    )
                fallback_count += 1

            # 无显式 override 类型时，以最终入账分类为准（分类是强数据约束，
            # 比 LLM 的收支猜测可信；两者都缺信息才回落支出）
            if not override_type:
                item.type = cat.type if cat is not None else 0

            # confidence 只做统计，不阻断入账：用户已明确发了记账语句，
            # 「说了不记」比「记错了可改」更糟。confidence == 0 视为模型没给
            # （schema 默认值就是 0.0），否则不返回该字段的模型会让每笔都挂假警告。
            if 0 < item.confidence < BK_LOW_CONFIDENCE:
                low_conf_count += 1

            self.ok_items.append(NormalizedItem(idx, item, amount, rec_date, cat))

        # warnings 汇总：原先每条 fallback 都 append 一句相同的话，
        # 一单 10 笔全落「其他」就是 10 条重复文案。改为按类别聚合成一条。
        if fallback_count:
            self.warnings.append(
                f"{fallback_count} 笔未识别到明确分类，已归入「其他」"
                if fallback_count > 1 else "未识别到明确分类，已归入「其他」"
            )
        if low_conf_count:
            self.warnings.append(
                f"{low_conf_count} 笔识别把握不大，请核对金额与分类"
                if low_conf_count > 1 else "识别把握不大，请核对金额与分类"
            )

    def _preview_items(self) -> list[dict]:
        """确认卡条目：已归一化的在前，缺金额的补在列表里但 amount=None。

        顺序按原始下标排序，与 LLM 输出顺序一致（overrides 靠 index 定位）。
        """
        rows = [
            (it.index, BkPreviewItem(
                index=it.index,
                amount=it.amount,
                amount_raw=it.item.amount_raw,
                type=it.item.type,
                category_name=it.category.name if it.category else None,
                category_id=it.category.id if it.category else None,
                date=it.date.isoformat(),
                date_expr=it.item.date_expr,
                remark=it.item.remark,
                confidence=it.item.confidence,
            ).model_dump(by_alias=True))
            for it in self.ok_items
        ] + [
            (idx, BkPreviewItem(
                index=idx,
                amount=None,
                amount_raw=it.amount_raw,
                type=it.type,
                category_name=it.category_name,
                date_expr=it.date_expr,
                remark=it.remark,
                confidence=it.confidence,
            ).model_dump(by_alias=True))
            for idx in self.skipped_idx
            for it in [self.parsed.items[idx]]
        ]
        rows.sort(key=lambda x: x[0])   # 卡片顺序与 LLM 输出顺序一致
        return [r for _, r in rows]

    # ── 第 9 步：dry_run / clarify / created 三分支 ─────────────────────

    async def _emit(self) -> dict:
        if self.body.dry_run:
            # 把解析结果连同「属于谁 / 解析的是哪条消息」暂存，确认时按 requestId
            # 读回，省掉第二次 LLM 调用。deep copy 是必须的：第 8 步会就地改写
            # item.type，不复制会让缓存与本次返回值共享同一批可变对象。
            bookkeeping_preview_cache.set(self.request_id, {
                "user_id": self.user_id,
                "ledger_id": self.ledger_id,
                "message": self.message,
                "parsed": self.parsed.model_copy(deep=True),
            })
            return {"action": "preview", "requestId": self.request_id,
                    "preview": {"items": self._preview_items()},
                    "warnings": self.warnings, "records": []}

        if not self.ok_items:    # 全部缺金额 -> clarify + 草稿（status=0）
            if self.log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.log.id, action="clarify", status=0,
                    intent=self.parsed.intent, parse_json=self.parse_payload,
                )
                await self.db.commit()
            return BkClarifyOut(
                request_id=self.request_id,
                draft_id=self.log.id if self.log is not None else None,
                question="这笔消费的金额是多少？比如「35元」。",
                missing=["amount"],
                preview={"items": self._preview_items()},
            ).model_dump(by_alias=True)

        return await self._create_records()

    async def _create_records(self) -> dict:
        """正常入账：同一事务逐条 INSERT records + 回写日志。"""
        records = []
        creator_snapshot = None
        if self.ledger_id is not None:
            user = await user_crud.get_user_by_id(self.db, self.user_id)
            creator_snapshot = (user.nickname or user.username) if user else None
        for it in self.ok_items:
            rec = Record(
                user_id=self.user_id,
                ledger_id=self.ledger_id,
                creator_name_snapshot=creator_snapshot,
                category_id=it.category.id if it.category else None,
                type=it.item.type,
                amount=it.amount,
                date=it.date,
                remark=(it.item.remark or "")[:200] or None,
                status=1,
            )
            self.db.add(rec)
            records.append(rec)
        await self.db.flush()
        record_ids = [r.id for r in records]

        echo = "已记下：" + "；".join(
            f"{(it.category.name if it.category else '其他')} ¥{it.amount:.2f} · {it.date.isoformat()}"
            + (f" · 备注「{it.item.remark}」" if it.item.remark else "")
            + f" · 记录 #{rid}"
            for it, rid in zip(self.ok_items, record_ids)
        ) + "\n回复「改成45块」可修改，回复「删掉」可撤销。"

        if self.log is not None:
            await ai_crud.update_bookkeeping_log(
                self.db, self.log.id, record_ids=record_ids,
                parse_json=self.parse_payload, action="created",
                intent=self.parsed.intent, status=1,
            )

        # P2-14：审计链补全——ai_bookkeeping_logs.message_id 列（FK 指向 messages.id）
        # 此前从未赋值，日志↔消息无法追溯，已建 FK 形同虚设。created 路径把助手
        # 消息 ID 回写到日志，并在出参 BkCreatedOut.messageId 透出。
        ai_msg = None
        if self.body.session_id:
            await ai_crud.add_message(self.db, self.body.session_id, "user", self.message)
            ai_msg = await ai_crud.add_message(
                self.db, self.body.session_id, "assistant", echo
            )
            if self.log is not None:
                await ai_crud.update_bookkeeping_log(
                    self.db, self.log.id, message_id=ai_msg.id
                )
        await self.db.commit()

        return BkCreatedOut(
            request_id=self.request_id,
            records=[
                _pack_record_item(
                    record_id=rid,
                    amount=it.amount,
                    type_=it.item.type,
                    category=it.category,
                    record_date=it.date,
                    remark=it.item.remark,
                )
                for it, rid in zip(self.ok_items, record_ids)
            ],
            total_amount=round(sum(it.amount for it in self.ok_items), 2),
            echo=echo,
            warnings=self.warnings,
            session_id=self.body.session_id,
            message_id=ai_msg.id if ai_msg else None,
        ).model_dump(by_alias=True)
