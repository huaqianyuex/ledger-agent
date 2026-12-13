"""AI 助手路由 — /api/ai（17 个端点骨架，契约见 10-实现骨架.md §六）

⚠️ **本模块返回裸 JSON，不套 `{code,message,data}` 信封**（05 §0 铁律）。

原因（已核对前端）：`src/api/request.js` 的响应拦截器是 `return response.data`，
拿到的就是**整个响应体**；而 `pages/AiChat.jsx` 直接按裸结构消费：
    - `const res  = await listSessions(...)   → res.items / res.total`
    - `const data = await createSession(...)  → data.id`
    - `const msgs = await getSessionMessages(...) → msgs || []`
若用 success_response 包一层，前端拿到的是 `{code,message,data}`，
`res.items` / `data.id` 全是 undefined —— 会话列表空白、创建会话拿不到 id。

三条铁律（违反即前端崩）：
1. 一律裸返回；业务失败统一 `return ai_error("中文")`（HTTP 200），**勿抛 HTTPException**
   （会被全局异常处理器包成 Result 信封，破坏裸契约）；
2. 会话/消息时间戳是 **int 毫秒**，不是 ISO 字符串（前端 Date.now() 直接比对）；
3. SSE 事件行 `data: {"type":"content"|"done"|"error",...}\n\n`（6.8）。

⚠️ 路由注册顺序：`/sessions/batch-delete` 必须在 `/sessions/{session_id}` **之前**，
Starlette 按注册顺序匹配，否则 "batch-delete" 会被当成 session_id 吃掉。

⚠️ **权限边界（管理员不参与 AI 对话与记账）**：
本模块绝大多数端点是「用户侧业务功能」，统一挂 `get_current_regular_user` ——
**管理员账号（role=1）调用一律 403**（矩阵见 utils/auth.py 模块 docstring）。
仅两个端点是管理员专用，挂 `get_current_admin`，**不要改成普通用户依赖**：
- `POST /faq/rebuild`（全量 Embedding 有真金白银成本，需管理员触发）；
- `GET  /admin/stats`（全站跨用户聚合统计，不适用普通用户）。
"""
import logging
import struct
from typing import Any

from fastapi import APIRouter, Depends, Query, File, UploadFile, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

# memory / chat_chain 在本文件已无调用点（对话编排迁入 services/ai_chat.py），
# 但既有测试以 `ai_router.memory` / `ai_router.chat_chain` 作为模块对象句柄打桩
# （monkeypatch.setattr(ai_router.chat_chain, "chat", ...)），导入必须保留。
from ai import memory, chat_chain, analyze_chain, faq_retriever  # noqa: F401
from ai import context as ai_context
from ai import security as ai_security
from ai import stt as ai_stt
from ai.stt import ProviderNotConfigured
from config.db_config import get_db
from config.settings import (
    STT_ENABLED, STT_MAX_SECONDS, STT_MAX_SIZE_MB,
    VOICE_RATE_LIMIT_PER_MIN,
)
from crud import ai as ai_crud  # noqa: F401 —— 测试以 `ai_router.ai_crud` 为句柄打桩
from crud import membership as membership_crud
from schemas.ai import (
    SessionCreateIn,
    SessionIdsIn,
    SessionRenameIn, ChatIn,
    FeedbackIn, BookkeepingIn, BookkeepingAmendIn,
    ExpenseAnalyzeIn, BudgetPlanIn,
)
from services import ai_chat as ai_chat_service
from services import ai_session as ai_session_service
from services import ai_support as ai_support_service
from services import profile as profile_service
from services.bookkeeping import BookkeepingFlow
from services.bookkeeping_amend import amend_record, delete_record
from services.ledger_scope import resolve_ledger_scope
from services.guard import (
    ConcurrencyLimited,
    QuotaExceeded,
    concurrency_body,
    llm_guard,
)
# ai_concurrency 本文件已无调用点，但既有测试以 `ai_router.ai_concurrency`
# 为模块对象句柄打桩（同上），导入必须保留。
from utils import ai_concurrency  # noqa: F401 —— 测试以 `ai_router.ai_concurrency` 为句柄打桩
from utils.auth import get_current_admin, get_current_regular_user
from utils.throttle import voice_rate_limiter, SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

def ai_error(msg: str, *, code: str | None = None) -> dict[str, Any]:
    """AI 业务失败统一返回：HTTP 200 + 裸 {"error": "中文"}

    ``code`` 可选：裸 error 契约下前端只依赖 ``error`` 即可，故默认不带；
    但「配额超限」这类前端需要分支处理的场景带上机器可读 code 更省事。
    纯增量字段——旧前端不读也不受影响。
    """
    body: dict[str, Any] = {"error": msg}
    if code is not None:
        body["code"] = code
    return body


def _naked_validation_message(exc: RequestValidationError) -> str:
    """422 → 「参数错误：page、sessionId」

    只取 loc 的最末一段（字段名），不拼 Pydantic 的英文 msg：这一层的结果会
    原样显示给用户，英文技术细节没有帮助。字段名足够前端/用户定位。
    """
    fields: list[str] = []
    for err in exc.errors():
        loc = err.get("loc") or ()
        name = str(loc[-1]) if loc else "请求参数"
        if name not in fields:
            fields.append(name)
    return f"参数错误：{'、'.join(fields)}" if fields else "参数错误"


class _NakedJSONRoute(APIRoute):
    """把 /api/ai 路由内冒出的异常统一转成裸 JSON（整改 D6）

    **为什么不是 router 级 exception handler**：计划里写的
    ``APIRouter.add_exception_handler`` 是 fastapi 0.122 才有的 API，本环境实测
    0.109.0（``hasattr`` 为 False），直接写会 AttributeError。子类化 ``APIRoute``
    并覆写 ``get_route_handler`` 是不依赖版本的官方做法。

    **为什么必须接管**：铁律 1 要求业务失败返回裸 error，但服务层仍有
    ``raise HTTPException(400)``（services/ai_chat.py:169），鉴权依赖也会抛
    401/403 —— 它们会被 utils/exception.py 的全局 handler 包成
    ``{code,message,data}``，而前端 ``AiChat.jsx`` 在非 200 时只读 ``j.error``，
    真实原因因此丢失（用户只看到「对话失败」）。

    **状态码一律保留**：``src/api/request.js`` 靠 ``status === 401`` 清 token 跳
    登录，兜底只允许改 body 结构。因此 401/403/400/422/500 全部原样透传。

    注意 ``HTTPException`` 继承 ``Exception``，必须放在 ``except Exception``
    **之前**，否则 401 会被误判成 500；``StarletteHTTPException`` 是 FastAPI 版本
    的父类，一并覆盖 Starlette 原生的那部分。
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content=ai_error(
                        _naked_validation_message(exc), code="VALIDATION_ERROR"
                    ),
                )
            except StarletteHTTPException as exc:
                return JSONResponse(
                    status_code=exc.status_code,
                    content=ai_error(str(exc.detail)),
                    headers=getattr(exc, "headers", None),
                )
            except Exception:
                # 不能静默吞：500 必须留下堆栈，否则线上只能看到一句「内部错误」
                logger.exception(
                    "ai route unhandled error: %s %s",
                    request.method, request.url.path,
                )
                return JSONResponse(
                    status_code=500,
                    content=ai_error("服务器内部错误，请稍后重试", code="INTERNAL_ERROR"),
                )

        return handler


router = APIRouter(
    prefix="/api/ai", tags=["ai"], route_class=_NakedJSONRoute
)


# ── 会话（编排见 services/ai_session.py）────────────────────────────────

@router.post("/sessions", summary="创建会话")
async def create_session(
    body: SessionCreateIn,
    user: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """新建会话：空标题回落「新对话」，标题截 50 字"""
    return await ai_session_service.create_session(db, user, body.title)


@router.get("/sessions", summary="会话列表")
async def list_sessions(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
    keyword: str = Query("", max_length=100),
    sort: str = Query("updated", pattern="^(updated|created)$"),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
):
    """6.2 会话列表：返回裸 {items, total}（**不是** PageResult 的 records/total/pages）"""
    return await ai_session_service.list_sessions(
        db, user_id, keyword=keyword, sort=sort, order=order, page=page, size=size,
    )


# ⚠️ 必须注册在 `/sessions/{session_id}` 之前（见模块头说明）
@router.post("/sessions/batch-delete", summary="批量删除会话")
async def batch_delete_sessions(
    body: SessionIdsIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """批量软删（去重后最多 50 条）"""
    return await ai_session_service.batch_delete_sessions(db, user_id, body.ids)


@router.patch("/sessions/{session_id}", summary="重命名会话")
async def rename_session(
    session_id: str,
    body: SessionRenameIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.3 重命名：返回 {success: true, session: {...}}；改名后 autoTitle 置 0（锁定标题）"""
    return await ai_session_service.rename_session(db, user_id, session_id, body.title)


@router.delete("/sessions/{session_id}", summary="删除会话")
async def delete_session(
    session_id: str,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.4 软删单个会话（deleted_at=毫秒）：返回 {success: bool}"""
    return await ai_session_service.delete_session(db, user_id, session_id)


@router.get("/sessions/{session_id}/messages", summary="会话消息")
async def session_messages(
    session_id: str,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.6 会话消息：返回**裸数组**（MessageOut 列表，按 timestamp 升序）；
    会话不存在/非本人/已删返回 []"""
    return await ai_session_service.list_session_messages(db, user_id, session_id)


# ── 对话（编排统一在 services/ai_chat.py：流式/非流式同一管线）──────────
# M1 重构：配额/并发、组包顺序（先组包后落库）、脱敏、错误分类、SSE 事件
# 全部收敛到 service 只写一次，路由只做依赖注入与转发。
# SSE 事件契约与错误码见 services/ai_chat.py 模块 docstring。


def _safe_user_text(text: str) -> str:
    """用户输入送入 Prompt 前的统一清洗（实现见 ai/security.sanitize_for_prompt）。

    手机号 / 银行卡 / 身份证 / 邮箱本地脱敏为占位符，同时过滤提示词注入话术。
    落库仍保留原文（用户要看到自己发过什么），**只有上云的那一份是脱敏的**。
    """
    return ai_security.sanitize_for_prompt(text)


@router.post("/chat", summary="非流式对话")
async def chat(
    body: ChatIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.7 非流式对话：一次返回完整回复 + 知识库来源。

    配额/并发超限 429（code 区分 QUOTA_EXCEEDED 与 CONCURRENCY_LIMIT）；
    会话不存在、上游繁忙等业务失败走 HTTP 200 裸 error。
    """
    scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
    return await ai_chat_service.chat_once(db, user_id, body) if scope.ledger_id is None else await ai_chat_service.chat_once(
        db, user_id, body, ledger_id=scope.ledger_id
    )


@router.post("/chat/stream", summary="流式对话（SSE）")
async def chat_stream(
    body: ChatIn,
    request: Request,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.8 流式对话：text/event-stream

    SSE 事件行固定 `data: {"type":"content"|"done"|"error"|"heartbeat",...}\\n\\n`；
    前端手写 ReadableStream 解析（需忽略未知 type）。缺 sessionId/message 是本模块
    唯一 HTTP 400 的场景。并发槽生命周期、组包/落库顺序、错误分类与断连检测见
    services/ai_chat.py::chat_stream。

    `request` 必须在这里显式声明并透传（整改 D3）：断连检测的唯一来源就是它，
    少这一层，service 侧的 is_disconnected / 心跳全是死代码。
    """
    scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
    return await ai_chat_service.chat_stream(db, user_id, body, request) if scope.ledger_id is None else await ai_chat_service.chat_stream(
        db, user_id, body, request, ledger_id=scope.ledger_id
    )


# ── 分析 / 预算 ────────────────────────────────────────────────────────

@router.post("/analyze/expenses", summary="消费分析")
async def analyze_expenses(
    body: ExpenseAnalyzeIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.9 消费分析：返回 {success: true, data: ExpenseAnalysis}

    财务数据由服务端查库组包（ai/context.py），前端不传金额；data 内字段是 snake_case。
    """
    try:
        async with llm_guard(db, user_id, "analyze"):
            scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
            ctx = await ai_context.build_user_context(db, user_id) if scope.ledger_id is None else await ai_context.build_user_context(
                db, user_id, ledger_id=scope.ledger_id
            )
            # body.query 此前收而不传，用户诉求被丢弃（analyze_chain 内硬编码默认文案）
            # P0-3：诉求原文含手机号/卡号等 PII，上云前统一走 _safe_user_text 脱敏
            data = await analyze_chain.analyze_expense(
                ctx, query=_safe_user_text(body.query), user_id=user_id
            )
            return {"success": True, "data": data.model_dump()}
    except ConcurrencyLimited as e:
        return JSONResponse(status_code=429, content=concurrency_body(e.message))
    except QuotaExceeded as e:
        return JSONResponse(status_code=429, content=e.error)
    except Exception:
        # 不用回显原始异常：DB/LLM 报错可能含 SQL 语句、内部路径、API key 提示
        logger.exception("analyze expenses failed, user_id=%s", user_id)
        return ai_error("分析失败，请稍后重试")


@router.post("/analyze/budget", summary="预算规划")
async def analyze_budget(
    body: BudgetPlanIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.10 预算规划：返回 {success: true, data: BudgetPlan}"""
    try:
        async with llm_guard(db, user_id, "analyze"):
            scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
            ctx = await ai_context.build_user_context(db, user_id) if scope.ledger_id is None else await ai_context.build_user_context(
                db, user_id, ledger_id=scope.ledger_id
            )
            data = await analyze_chain.plan_budget(
                body.monthly_income, body.savings_goal, ctx, user_id=user_id
            )
            return {"success": True, "data": data.model_dump()}
    except ConcurrencyLimited as e:
        return JSONResponse(status_code=429, content=concurrency_body(e.message))
    except QuotaExceeded as e:
        return JSONResponse(status_code=429, content=e.error)
    except Exception:
        logger.exception("budget plan failed, user_id=%s income=%s goal=%s",
                         user_id, body.monthly_income, body.savings_goal)
        return ai_error("预算规划失败")


# ── 用户画像（编排见 services/profile.py，M2）───────────────────────────

@router.get("/profile", summary="我的财务画像")
async def get_my_profile(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """M2：返回 {profile: {...}|null, eligibility: {...}}。

    无画像**不是错误**（profile=null，eligibility 里给出进度与预计达标日期）；
    画像内容由系统统计 + 规则引擎生成，description 可能为模板兜底文案
    （descriptionSource=0 时前端可提示「AI 描述生成中/失败」）。"""
    return await profile_service.get_profile_view(db, user_id)


@router.get("/profile/history", summary="画像版本历史")
async def get_profile_history(
    limit: int = Query(10, ge=1, le=50),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """M4：画像版本历史（含失败/归档行，新→旧，摘要字段）。"""
    return await profile_service.get_history_view(db, user_id, limit)


@router.post("/profile/refresh", summary="手动刷新财务画像")
async def refresh_my_profile(
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """M2：手动生成/刷新画像（冷却 1 次/天，见 PROFILE_MANUAL_COOLDOWN_HOURS）。

    成功 {"success": true, "profile": {...}}；业务失败 HTTP 200 裸 error + code：
    PROFILE_NOT_ELIGIBLE / PROFILE_GENERATING / PROFILE_RATE_LIMITED / PROFILE_FAILED；
    并发满 429 CONCURRENCY_LIMIT（占会员档并发槽，不扣 daily_analyze，见方案 C11）。"""
    return await profile_service.manual_refresh(db, user_id)


# ── FAQ ────────────────────────────────────────────────────────────────

@router.get("/faq/search", summary="FAQ 语义检索")
async def faq_search(
    query: str,
    user: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.11 FAQ 检索：正常 {"results":[...], "mode": ...}

    mode 口径：
    - "vector"  向量检索命中（score 为归一化余弦，0~1）
    - "keyword" 降级为字符重合度检索（Embedding 不可用或向量索引未构建）
    - "empty"   空 query / 索引为空，无从检索
    - "stale"   知识库已变更但索引未重建，结果不可信，故不返回结果

    无命中**没有** fallback 键；只有整体抛异常才有。
    """
    return await ai_support_service.search_faq(user, query)


@router.post("/faq/rebuild", summary="重建 FAQ 向量索引")
async def faq_rebuild(
    scope: str = Query("faq", pattern="^(faq|all)$",
                       description="faq=只重建 FAQ（默认）；all=含全部生效知识条目"),
    user_id: int = Depends(get_current_admin),   # 仅管理员可触发：embedding 成本/频率防护
    db: AsyncSession = Depends(get_db),
):
    """6.12 重建索引：成功 {success, count, scope[, kbQueued]}；失败 {error}；忙碌 {error, retryAfter}

    M4：新增可选 ``scope=all``（换 Embedding 模型/换向量后端后的全量重建入口），
    默认 ``faq`` 时行为与重构前逐字段一致。"""
    return await ai_support_service.rebuild_index(db, user_id, scope=scope)


# ── 语音 ────────────────────────────────────────────────────────────────

_ALLOWED_AUDIO_EXT = {"mp3", "m4a", "wav", "aac", "webm", "ogg"}


def _looks_like_audio(data: bytes, ext: str) -> bool:
    """按扩展名核对魔数：Content-Type/文件名均可伪造，防止任意字节消耗外部 ASR 计费"""
    if len(data) < 12:
        return False
    if ext == "wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == "mp3":
        return data[:3] == b"ID3" or (data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
    if ext in ("m4a", "aac"):
        return data[4:8] == b"ftyp" or (data[0] == 0xFF and (data[1] & 0xF6) == 0xF0)
    if ext == "webm":
        return data[:4] == b"\x1a\x45\xdf\xa3"
    if ext == "ogg":
        return data[:4] == b"OggS"
    return False


def _wav_duration_seconds(data: bytes) -> float | None:
    """从 WAV 容器解析时长（秒）；无法可靠解析时返回 None。

    为什么需要（审查报告 P1-7）：STT_MAX_SECONDS 此前只是下发给前端的录音上限，
    服务端不校验，客户端可以绕过直接上传长音频，外部 ASR 按音频时长计费。

    实现要点：
    - 只认 RIFF/WAVE 容器，从 offset 12 起逐个子块扫描——不假设 fmt 块一定是 16 字节、
      也不假设 data 紧跟在 fmt 之后（扩展 fmt / LIST 块都常见）；
    - 用 fmt 块的 byte_rate 与 data 块的**实际字节数**推算时长，**不采信客户端可控的
      data 块声明长度**——伪造 RIFF 头（声明 1 秒、实传 10 分钟）不能绕过时长守卫；
    - **返回 None 表示「未校验」**（非 WAV、头损坏、缺 fmt/byte_rate），
      绝不因解析失败而阻断转写——其余格式（mp3/m4a/webm/ogg）无统一时长头，
      由 provider 侧超时兜底。
    """
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    byte_rate = 0
    pos = 12
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
        body = pos + 8
        if chunk_id == b"fmt ":
            # PCM WAV 的 byte_rate 在 fmt 块偏移 8 处（4 字节）
            if chunk_size < 16 or body + 16 > len(data):
                return None
            byte_rate = struct.unpack_from("<I", data, body + 8)[0]
        elif chunk_id == b"data":
            if byte_rate <= 0:
                return None
            # 时长只按**实际字节数**算，不采信 data 块的声明长度。
            # 声明长度是客户端可控的 RIFF 头字段：伪造「声明 1 秒、实际传 10 分钟」
            # 即可绕过 STT_MAX_SECONDS；而真实音频长度本就等于容器中 data 块的
            # 字节数，声明值没有任何可信度。截断上传同样按实际长度算（偏短，安全方向）。
            return max(len(data) - body, 0) / byte_rate
        # 子块按声明长度前进；奇数长度需 1 字节对齐 padding
        pos = body + chunk_size + (chunk_size & 1)
    return None


# 语音是按次计费的外部调用：免费/会员两档滑动窗口限流（内存态，口径同 ai_concurrency）。
# 注意：端点里必须直接引用模块全局（而非装进 dict），否则测试对
# ai_router.voice_rate_limiter 的 monkeypatch 不生效。
voice_rate_limiter_member = SlidingWindowRateLimiter(
    max_calls=VOICE_RATE_LIMIT_PER_MIN * 4, window=60
)


@router.get("/voice/config", summary="语音功能开关")
async def voice_config(user_id: int = Depends(get_current_regular_user)):
    """6.18 前端据此决定是否渲染话筒按钮（实施指南 §2.4 的开关下发）"""
    return {"enabled": STT_ENABLED, "maxSeconds": STT_MAX_SECONDS}


@router.post("/voice/transcribe", summary="语音转写")
async def voice_transcribe(
    file: UploadFile = File(...),
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.19 语音转写：裸 {text, language, confidence}；失败 ai_error

    音频只在内存流转，不落盘、不写库。转写空文本返回 {"text": ""}（不是故障），
    由前端提示「没听清」。

    审查报告 P1-7 的两处修正：
    - 限流口径：转写失败不产生 ASR 计费，不该白占用户每分钟的名额。但「成功才记」
      的 check+record 写法两次加锁、中间隔着 await，N 个并发请求可全部通过 check
      再依次执行，把放行量放大 N 倍——而并发刷量正是限流要防的攻击形态。
      故改为 allow（原子查+记，占位置于本地校验之后、转写之前）+ 失败 refund 退还，
      既守住并发额度，又保住「失败不占槽」。
    - STT_MAX_SECONDS 此前只下发给前端、服务端不校验，客户端可绕过上传长音频。
      对可解析的 WAV 补一道服务端时长校验（其余格式无统一时长头，不校验）。
    """
    if not STT_ENABLED:
        return ai_error("语音识别未启用")

    # 1) 会员分档决定限流额度（ASR 是按次计费的外部调用，需独立成本防护）。
    #    占位动作推迟到步骤 4 转写**之前**原子完成（allow = 查+记一次锁内完成），
    #    失败由 refund 退还；上面的本地校验全部先于占位，不会白烧用户名额。
    tier = await membership_crud.get_tier(db, user_id)
    limiter = voice_rate_limiter_member if tier == 1 else voice_rate_limiter

    # 2) 扩展名白名单（含 webm：H5 MediaRecorder 产出 webm/opus）
    filename = (file.filename or "audio.m4a").strip()
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in _ALLOWED_AUDIO_EXT:
        return ai_error("不支持的音频格式，请使用 mp3 / m4a / wav / aac / webm")

    # 分块读取：超过上限立即断开，不把超大文件整体读进内存（防打爆进程）
    limit = STT_MAX_SIZE_MB * 1024 * 1024
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            return ai_error(f"音频过大，请控制在 {STT_MAX_SIZE_MB}MB 以内")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        return ai_error("音频内容为空")

    # 3) 魔数核对：拒绝改了后缀的任意字节
    if not _looks_like_audio(data, ext):
        return ai_error("音频内容与格式不符，请重新录音后再试")

    # 3.5) 服务端时长校验（P1-7）：仅 WAV 能可靠解析时长；解析不出（None）
    # 视为「未校验」放行，由 provider 的 timeout 兜底，避免误伤正常录音。
    if ext == "wav":
        duration = _wav_duration_seconds(data)
        if duration is not None and duration > STT_MAX_SECONDS:
            return ai_error(f"录音过长，请控制在 {STT_MAX_SECONDS} 秒以内")

    # 4) 原子占位后转写（异常不回显底层报错：URL/key 提示可能泄露）。
    #    allow 与后续 await 之间无检查-记录窗口，并发刷量不会被放大 N 倍。
    ok, retry_after = limiter.allow(f"voice:{user_id}")
    if not ok:
        return ai_error(f"说话太频繁，请 {retry_after} 秒后再试")
    try:
        provider = ai_stt.get_stt_provider()
        result = await provider.transcribe(data, filename)
    except ProviderNotConfigured:
        limiter.refund(f"voice:{user_id}")
        return ai_error("语音识别未启用")
    except Exception:
        limiter.refund(f"voice:{user_id}")
        logger.exception("voice transcribe failed user_id=%s size=%s", user_id, len(data))
        return ai_error("语音识别暂不可用，请稍后重试")

    return {"text": result.text, "language": result.language, "confidence": result.confidence}


# ── 反馈 / 统计 ────────────────────────────────────────────────────────

@router.post("/feedback", summary="保存反馈")
async def submit_feedback(
    body: FeedbackIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.13 保存反馈：返回 {success: true}；写库失败 {"error": "保存失败"}"""
    return await ai_support_service.submit_feedback(db, user_id, body)


@router.get("/admin/stats", summary="AI 会话统计")
async def ai_admin_stats(
    user_id: int = Depends(get_current_admin),   # 6.14：仅管理员可见（路径带 admin 前缀，权限应一致）
    db: AsyncSession = Depends(get_db),
):
    """6.14 AI 使用统计（仅管理员）：会话/消息/反馈计数 + Token 与延迟报表

    返回全站总体统计（跨用户聚合），不适用普通用户。
    usage 为「本次进程启动后」的聚合，单 worker 内存态，进程重启即清零、不跨实例累加。
    """
    return await ai_support_service.admin_stats(db)


# ── 自然语言记账 ────────────────────────────────────────────────────────

@router.post("/bookkeeping", summary="自然语言记账")
async def bookkeeping(
    body: BookkeepingIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.15 自然语言记账：五种 action 形态 preview/created/clarify/ignored/duplicate + {"error"}

    解析链 BookkeepingChain 见 06 §11；幂等日志表 ai_bookkeeping_logs（models/bookkeeping.py 已有）。

    ── 「金额确认卡」两步契约（dryRun 预览 → overrides 确认）──
    前端在语音/文字输入后先发一次 ``dryRun=true`` 拿到 ``action="preview"``，把
    ``preview.items[]``（含 ``index / amount / amountRaw / categoryName / date /
    confidence``）渲染成可编辑的金额确认卡；用户改完金额后，再发一次
    ``dryRun=false`` 并携带 ``overrides=[{index, amount}]`` 落到对应条目上。

    四条必须遵守的约定：
    1. **``index`` 是覆盖键**：``overrides`` 按 ``preview.items[].index`` 定位，对应
       LLM 输出顺序（不是数组下标——缺金额的条目也在 items 里占一个 index）。改错
       index 会写到别的条目上。
    2. **两次请求必须复用同一个 ``clientMsgId``**：预览不写日志、不占幂等键，真正
       落库只发生在确认那次；确认连点两次会被 ``find_log_by_client_msg`` 拦成
       ``duplicate``，因此不会重复入账。若两次用了不同的 key，连点就会入账两笔。
    3. **配额只在确认那次扣一次**：``dryRun=true`` 不计 ``daily_bookkeeping``，
       改走 ``bookkeeping_preview_rate_limiter`` 防刷。
    4. **确认请求应回传 ``previewId``（= 预览响应的 ``requestId``）**：命中
       ``bookkeeping_preview_cache`` 时直接复用预览的解析结果，**跳过第二次 LLM 调用**
       （确认耗时由秒级降到毫秒级）。未命中（重启/多 worker/TTL 过期/换用户/换消息/
       未回传）一律回退到重新解析，因此**只是变慢、不会算错**，客户端可以不传。

    编排实现见 services/bookkeeping.py::BookkeepingFlow（九步流程 + 上面四条契约）。
    """
    scope = await resolve_ledger_scope(db, user_id, body.ledger_id)
    flow = BookkeepingFlow(db, user_id, body) if scope.ledger_id is None else BookkeepingFlow(
        db, user_id, body, ledger_id=scope.ledger_id
    )
    return await flow.run()


@router.patch("/bookkeeping/{record_id}", summary="修改 AI 记账记录")
async def amend_bookkeeping(
    record_id: int,
    body: BookkeepingAmendIn,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.16 修改 AI 记账：返回 {success, record, changes, echo}；changes 只列实际变动字段"""
    return await amend_record(db, user_id, record_id, body)


@router.delete("/bookkeeping/{record_id}", summary="删除 AI 记账记录")
async def delete_bookkeeping(
    record_id: int,
    user_id: int = Depends(get_current_regular_user),
    db: AsyncSession = Depends(get_db),
):
    """6.17 删除 AI 记账（软删 status=0）：返回 {success, echo}"""
    return await delete_record(db, user_id, record_id)
