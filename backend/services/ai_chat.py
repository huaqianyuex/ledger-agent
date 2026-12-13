"""AI 对话 service — 流式/非流式统一管线 + system prompt 组装（ContextAssembler）

M1 重构前，非流式用例在本模块、流式编排整体压在 ``routers/ai.py`` 的
``event_gen`` 里（配额、并发槽、组包顺序、落库、错误分类、SSE 事件全套），
同一套逻辑存在两份实现，每新增一个注入块都要改两处。现收敛到本模块：

- :func:`build_system_prompt` —— ContextAssembler：有序上下文块注册表
  （日期锚点 → 财务数据块 → 知识库块），任一块构造失败都不阻断对话；
- :func:`chat_once` —— 非流式用例：会话归属、配额与并发、消息组包、落库、
  上游错误分类；
- :func:`chat_stream` —— 流式用例（原 ``routers/ai.py::event_gen`` 整体迁入）。

两条路径共享的部分（输入校验 / 消息组包 / 上游错误分类 / 响应载荷）只写一次；
**唯一允许的不同是并发槽生命周期**：非流式由 ``llm_guard`` 的 ``async with``
覆盖整次调用；流式的槽必须活到 SSE 流结束，``async with`` 会在 return
``StreamingResponse`` 时立即退出（等于没限流），因此流式在进入生成器前占槽、
生成器 ``finally`` 中释放（详见 services/guard.py 模块 docstring）。
"""

import asyncio
import contextlib
import json
import logging
from datetime import date

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from sqlalchemy.ext.asyncio import AsyncSession

from ai import chat_chain, memory
from ai import context as ai_context
from ai import faq_retriever
from ai import retry as ai_retry
from ai import security as ai_security
from ai.context_budget import estimate_tokens, fit_context_blocks
from config.db_config import AsyncSessionLocal
from config.settings import (
    CONTEXT_TOTAL_TOKEN_BUDGET, FAQ_INJECT_ENABLED, KB_INJECT_ENABLED,
    MEMBERSHIP_PLANS, PROFILE_INJECT_ENABLED, SSE_HEARTBEAT_SECONDS,
)
from crud import ai as ai_crud
from crud import membership as membership_crud
from rag import retriever as rag_retriever
from schemas.ai import ChatIn
from services import profile as profile_service
from services.common import error_body as _error
from services.guard import (
    ConcurrencyLimited,
    QuotaExceeded,
    concurrency_body,
    llm_guard,
)
from services.quota import quota_gate as _quota_gate
from utils import ai_concurrency

logger = logging.getLogger(__name__)


def _sse(d: dict) -> str:
    """SSE 事件行（6.8 契约）：``data: {...}\\n\\n``

    json.dumps 保持默认分隔符（``, `` / ``: ``），前端与既有测试均按此解析。
    """
    return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"


# ── ContextAssembler：有序上下文块注册表 ────────────────────────────────
# 每个块是 (名称, async 构造器)，构造器签名统一为 (db, user_id, query) ->
# (文本, 来源列表)；日期/财务块不产生来源。新块（M2 画像块 / M3 文档知识块）
# 只需往 CONTEXT_BLOCKS 追加注册项，组装逻辑与本文件其余部分零改动。
#
# 顺序约定：越基础的块越靠前——日期是财务数据的换算基准，财务数据是画像/
# 知识的引用依据；且越靠后的块越容易被模型忽略，重要约束前置。
#
# 单块失败只记日志并跳过本块，不抛出：对话本身不依赖任何一个可选块
# （财务块内部另有「显式降级文本」，DB 抖动时注入的是查不到的口径块而非空串）。

async def _block_date_anchor(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """相对时间锚点：模型没有「今天是几号」的内部状态，不注入的话只能从财务数据块
    里的「统计月份」推断月份、推不出具体哪一天；而「昨天花了多少」「这周怎么样」
    是记账场景里最常见的问法，缺锚点只能答得含糊或转去说做不到。"""
    return (
        f"\n\n[当前日期] {date.today().isoformat()}"
        "（回答「今天 / 昨天 / 上周 / 这周」等相对时间时以此为准）\n"
    ), []


async def _block_finance(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """财务数据块（``ai/context.py``）：查库失败返回显式的「查不到」口径块。"""
    if ledger_id is None:
        return await ai_context.build_finance_block(db, user_id), []
    return await ai_context.build_finance_block(db, user_id, ledger_id=ledger_id), []


async def _block_knowledge(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """知识库块（``ai/faq_retriever.py``）：内部有规则闸门，只有知识库型问句才
    真的发起一次 Embedding 检索，其余消息零额外成本。"""
    if not FAQ_INJECT_ENABLED:
        return "", []
    return await faq_retriever.build_knowledge_block_with_sources(query)


async def _block_profile(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """画像块（M2，``services/profile.py``）：进程内 TTL 缓存命中时零 DB 查询，
    未命中一次 (user_id, status) 索引点查；``PROFILE_INJECT_ENABLED`` 关闭时
    零成本（灰度开关，默认关）。画像不产生 sources（非检索来源）。"""
    if not PROFILE_INJECT_ENABLED or ledger_id is not None:
        return "", []
    return await profile_service.get_cached_profile_block(db, user_id), []


async def _block_kb(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """财务知识 RAG 块（M3，``rag/retriever.py``）：闸门 → 向量/关键词降级 →
    回表校验 → [n] 引用块；闸门未命中零成本。``KB_INJECT_ENABLED`` 关闭时
    零成本（灰度开关，默认关）。检索不抛异常，sources 为 kb 命中条目。"""
    if not KB_INJECT_ENABLED:
        return "", []
    return await rag_retriever.build_kb_block_with_sources(db, query)


CONTEXT_BLOCKS: list[tuple[str, object]] = [
    ("date_anchor", _block_date_anchor),
    ("finance", _block_finance),
    ("profile", _block_profile),      # M2：画像在财务数据之后、知识库之前
    ("knowledge", _block_knowledge),  # FAQ 问答对（既有，产品问答源）
    ("kb", _block_kb),                # M3：财务知识文档条目（引用溯源）
]


async def build_system_prompt(
    db: AsyncSession, user_id: int, query: str, ledger_id: int | None = None
) -> tuple[str, list[dict]]:
    """组装对话用 system prompt = 基础约束 + 各上下文块（按注册顺序）。

    返回 ``(system prompt, 知识库命中来源)``；无命中/未启用/检索失败时 sources 为空。
    sources 结构 ``[{id, question, score}]``（不含 answer 全文，避免撑大响应帧），
    由 ``/chat`` 与 ``/chat/stream`` 透传给前端做「参考：xxx」溯源展示。

    注入块共享 ``CONTEXT_TOTAL_TOKEN_BUDGET``（整改 D5）：先扣掉基础约束与分隔标记
    的固定开销，剩余额度交给 ``ai.context_budget.fit_context_blocks`` 按注册序裁剪。
    被整块丢弃的块，其 sources 也不透传——否则前端会展示未注入的来源。

    ⚠️ 本函数同时是非流式与流式路径的组包入口，既有测试按
    ``services.ai_chat.build_system_prompt`` 打桩（M1 前打桩点是
    ``routers.ai._build_system_prompt`` 别名，编排迁入本模块后随之迁移）。
    """
    candidates: list[tuple[str, str]] = []
    block_sources: dict[str, list[dict]] = {}

    for name, build in CONTEXT_BLOCKS:
        try:
            text, sources = await build(db, user_id, query) if ledger_id is None else await build(
                db, user_id, query, ledger_id
            )
        except Exception:
            logger.exception("context block %s failed, user_id=%s", name, user_id)
            continue
        if text and text.strip():
            candidates.append((name, text))
            block_sources[name] = sources or []

    fixed_cost = estimate_tokens(chat_chain.SYSTEM_PROMPT) + estimate_tokens(
        chat_chain.BLOCK_SEPARATOR
    )
    kept = fit_context_blocks(candidates, CONTEXT_TOTAL_TOKEN_BUDGET - fixed_cost)

    sources: list[dict] = []
    for name, _ in kept:
        sources.extend(block_sources.get(name, []))

    return chat_chain.build_system_prompt(*[text for _, text in kept]), sources


# ── 两条路径共享的步骤 ──────────────────────────────────────────────────

def _ensure_chat_input(body: ChatIn) -> None:
    """空白 sessionId/message 的二道防线（整改 D7）

    对外入口已由 `ChatIn` 的 strip validator 挡在 Pydantic 层（→ 422），走路由
    永远到不了这里；保留是因为 service 可被直接调用（脚本/测试/其它调用方），
    此处仍按 HTTPException(400) 快速失败，不再作为对外的错误码契约。
    """
    if not (body.session_id or "").strip() or not (body.message or "").strip():
        raise HTTPException(400, "sessionId 和 message 不能为空")


async def _assemble_messages(
    db: AsyncSession,
    user_id: int,
    session_id: str,
    message: str,
    ledger_id: int | None = None,
) -> tuple[list[BaseMessage], list[dict]]:
    """组包 = system(含各上下文块) + 历史窗口 + 本次 human。

    ⚠️ 顺序契约（审查 P1-1）：调用方必须**先组包、后落库**用户消息——
    流式路径曾先 add_message 再 build_history，刚存的当前消息被读回历史、
    随后又显式追加一次 HumanMessage → 当前消息进 LLM 两次（重复计费 +
    上下文冗余）。本函数只负责组包，落库时机由调用方保证。

    落库保留原文（用户要看到自己发过什么），只有上云的这一份走
    ``sanitize_for_prompt`` 脱敏。
    """
    history = await memory.build_history(db, session_id)
    system_prompt, sources = await build_system_prompt(db, user_id, message) if ledger_id is None else await build_system_prompt(
        db, user_id, message, ledger_id=ledger_id
    )
    messages: list[BaseMessage] = [
        SystemMessage(content=system_prompt),
        *history,
        HumanMessage(content=ai_security.sanitize_for_prompt(message)),
    ]
    return messages, sources


def _llm_error_body(e: Exception) -> dict:
    """上游错误分类（两条路径同口径）：过载与「服务故障」分开报，前端可据此
    展示「稍后重试」而不是让用户怀疑自己的输入（P1-6）。code 为附加字段。"""
    if ai_retry.is_upstream_busy(e):
        return _error("AI 助手当前繁忙，请稍后重试", code="UPSTREAM_BUSY")
    return _error("AI 服务暂不可用，请稍后重试")


def _check_citations(answer: str, sources: list[dict]) -> None:
    """回答后引用校验（方案 §8 R3）：观测用，**不阻断**回答与落库。

    模型可能写出 sources 里不存在的编号；这里只记日志与计数（见
    ``/api/admin/kb/stats.citations``），不改写回答——改写会让「来源：[1]」
    这类真实引用也一起失效。
    """
    try:
        rag_retriever.validate_citations(answer, sources)
    except Exception:   # pragma: no cover - 观测不应影响主链路
        logger.debug("citation validation skipped", exc_info=True)


# ── 非流式（6.7）────────────────────────────────────────────────────────

async def chat_once(
    db: AsyncSession,
    user_id: int,
    body: ChatIn,
    ledger_id: int | None = None,
) -> dict | JSONResponse:
    """6.7 非流式对话：一次拿到完整回复 + 知识库来源。

    超额口径：配额与并发都是 429，但 ``code`` 不同——前端据此区分「等当前回复完成」
    与「升级会员」。顺序不可颠倒（先占槽后扣额度，否则并发满时会白扣一次）。
    """
    _ensure_chat_input(body)

    # 会话归属校验：非本人/已删 → 裸 error（HTTP 200，AI 模块契约）
    if await ai_crud.get_user_session(db, body.session_id, user_id) is None:
        return _error("会话不存在")

    try:
        async with llm_guard(
            db, user_id, "chat",
            concurrency_msg="您的对话并发已达上限，请等待当前回复完成",
        ) as plan:
            messages, sources = await _assemble_messages(
                db, user_id, body.session_id, body.message
            ) if ledger_id is None else await _assemble_messages(
                db, user_id, body.session_id, body.message, ledger_id=ledger_id
            )

            # 落库用户消息（先组包后落库，见 _assemble_messages 的顺序契约）
            await ai_crud.add_message(db, body.session_id, "user", body.message)

            try:
                content = await chat_chain.chat(
                    messages, premium=plan["premium_model"], user_id=user_id
                )
            except Exception as e:
                logger.exception("chat failed, user_id=%s", user_id)
                return _llm_error_body(e)

            _check_citations(content, sources)
            ai_msg = await ai_crud.add_message(
                db, body.session_id, "assistant", content
            )
            return {"content": content, "messageId": ai_msg.id, "sources": sources}
    except ConcurrencyLimited as e:
        return JSONResponse(status_code=429, content=concurrency_body(e.message))
    except QuotaExceeded as e:
        return JSONResponse(status_code=429, content=e.error)


# ── 流式（6.8）──────────────────────────────────────────────────────────

# 心跳哨兵：`_stream_chunks` 与 `_event_gen` 之间的内部信号。上游 chunk 一律是
# str，不可能与一个新 object() 相等，故不会误判。
_HEARTBEAT = object()


async def _client_gone(request) -> bool:
    """断连探测，失败即视为「还连着」。

    ``request`` 可为 None（既有直接调用 service 的路径）：不做探测，行为与 D3
    之前完全一致。探测自身也可能抛错（连接对象已被销毁），那种情况按未断连处理
    ——误判断开会让用户丢掉正常回复，误判连着的代价只是多跑一轮循环。
    """
    if request is None:
        return False
    try:
        return await request.is_disconnected()
    except Exception:
        logger.debug("is_disconnected failed, assume alive", exc_info=True)
        return False


async def _stream_chunks(agen, request, heartbeat_seconds: float):
    """轮转「等上游出字」与「发心跳 / 查断连」，产出 str 或 ``_HEARTBEAT``。

    为什么不用 ``asyncio.wait_for(anext(agen), timeout)``：wait_for 超时会**取消**
    传入的 awaitable，而 anext 被取消意味着底层 async generator 在 yield 点收到
    CancelledError —— 那是掐断上游流，用户只会拿到半截回答。所以这里自己持有
    task，用 ``asyncio.wait`` **只等不取消**：超时仅表示「这一轮没等到」，task 原样
    挂着等下一轮。

    ``heartbeat_seconds <= 0`` 退化为只等不超时（``timeout=None``），即关闭心跳。
    """
    # 用 __anext__() 而非内置 anext()：后者是 3.10 才有的名字，仓库没有
    # pyproject / ruff target 声明，静态检查会按更老的版本报未定义。
    pending = asyncio.ensure_future(agen.__anext__())
    timeout = heartbeat_seconds if heartbeat_seconds and heartbeat_seconds > 0 else None
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=timeout)
            if not done:
                # 上游沉默中：连接已死就立刻收手（别再为没人看的回复付费），
                # 否则发一帧心跳证明这条流还活着
                if await _client_gone(request):
                    logger.info("sse: client disconnected while waiting upstream")
                    return
                yield _HEARTBEAT
                continue

            if await _client_gone(request):
                logger.info("sse: client disconnected before delivering chunk")
                return

            try:
                chunk = pending.result()
            except StopAsyncIteration:
                return
            pending = asyncio.ensure_future(agen.__anext__())
            yield chunk
    finally:
        # 提前退出（断连 / 上游异常）必须把上游生成器关掉。未完成的 anext 要先
        # 取消再 await：直接 aclose() 会等它跑完，那正是「断连后白烧 token」那段。
        if not pending.done():
            pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pending
        await agen.aclose()


async def chat_stream(
    db: AsyncSession,
    user_id: int,
    body: ChatIn,
    request=None,
    ledger_id: int | None = None,
) -> StreamingResponse | JSONResponse | dict:
    """6.8 流式对话：text/event-stream（原 routers/ai.py 端点编排，M1 迁入）

    SSE 事件行固定 ``data: {"type":"content"|"done"|"error"|"heartbeat",...}\\n\\n``；
    前端手写 ReadableStream 解析，**必须忽略未知 type**（heartbeat 即为此增补）。

    会话不存在返回裸 error（HTTP 200，**不是** SSE——此刻响应头尚未发出）；
    并发满以单条 SSE error 事件返回（HTTP 200，保持流式契约）；
    配额超限在进入 SSE 之前以 HTTP 429 返回（进入流后状态码已发出，只能发
    error 事件）。

    ``request`` 为可选的请求对象（整改 D3）：传入即启用断连检测与心跳，
    前端关页面 / 网络中断后不再把整段回复跑完（真实计费）。为 None 时行为与
    改造前逐字节一致。

    会员配额与并发槽（同样在生成器之前判定）：
    - 先占并发槽、后扣额度：反序会在并发满时白扣一次配额（用户既没结果又被计费）；
    - ``_quota_gate`` 抛错（如 DB 故障）时必须释放槽位再上抛（P1-4）：否则该用户
      并发槽永久泄漏，重启前一直返回 CONCURRENCY_LIMIT。
    """
    _ensure_chat_input(body)

    # 会话归属校验（生成器启动前完成，否则错误只能以 SSE error 事件发出）
    session = await ai_crud.get_user_session(db, body.session_id, user_id)
    if session is None:
        return _error("会话不存在")

    tier = await membership_crud.get_tier(db, user_id)
    plan = MEMBERSHIP_PLANS[tier]

    # 先占并发槽、后扣额度（原因见上）。满额仍以 SSE error 事件返回。
    release = await ai_concurrency.try_acquire(user_id, plan["concurrency"])
    if release is None:
        return StreamingResponse(
            iter([_sse({
                "type": "error",
                "code": "CONCURRENCY_LIMIT",
                "error": "您的对话并发已达上限，请等待当前回复完成",
            })]),
            media_type="text/event-stream",
        )

    try:
        quota_error = await _quota_gate(db, user_id, "chat", plan=plan)
        if quota_error:
            # 此处手动释放（event_gen 未被创建，外层 except 不会触发，无双释放）
            release()
            return JSONResponse(status_code=429, content=quota_error)
        return StreamingResponse(
            _event_gen(user_id, body, plan, release, request, ledger_id),
            media_type="text/event-stream",
        )
    except Exception:
        # 并发槽泄漏修复（审查 P1-4）：_quota_gate 抛错（如 DB 故障）时此前
        # 没有任何保护，release() 永不执行 → 该用户并发槽永久泄漏。此处兜底
        # 释放后继续上抛（其余端点均有 finally 保护）。
        release()
        raise


async def _event_gen(
    user_id: int,
    body: ChatIn,
    plan: dict,
    release,
    request=None,
    ledger_id: int | None = None,
):
    """SSE 生成器：组包 → 落库用户消息 → 流式产出 → 落库助手回复 → done

    ⚠️ 刻意**不接收**请求级 ``db``：Depends(get_db) 的会话在响应头发出后即被关闭
    （FastAPI>=0.106 yield 依赖的生命周期只到 response start），流式期间复用会
    隐式重开事务并泄漏连接；这里为生成器单独建会话，随流结束关闭。
    add_message 内部自带 commit。

    组包本身必须自兜异常（审查 P0-2）：生成器启动时响应头（200 +
    text/event-stream）已经发给客户端，异常若从生成器里冒出，ASGI 只能掐断
    连接——前端拿到的是**断流**而不是 {"type":"error"}，只能干等到超时，还看
    不出原因。build_history 走 DB、build_system_prompt 内部还会查财务数据，
    两者都可能因 DB 抖动抛错，故此处单独兜住并降级为一条 error 事件。

    断连（整改 D3）：``request`` 非空时，组包前、每个 chunk 前、落库助手消息前
    各探一次。断连后**不落库半截回答**——历史里出现不完整回复会让下次对话被
    误导，而用户根本没看到那段文字。并发槽由 finally 归还，与断连路径无关。
    """
    async with AsyncSessionLocal() as gen_db:
        try:
            # 0) 响应头发出前客户端就走了：组包（DB 查询 + Embedding）也不必做
            if await _client_gone(request):
                logger.info("stream: client gone before assembling, user_id=%s", user_id)
                return

            # 1) 先组包、后落库用户消息（审查 P1-1，顺序契约见 _assemble_messages）
            try:
                messages, sources = await _assemble_messages(
                    gen_db, user_id, body.session_id, body.message
                ) if ledger_id is None else await _assemble_messages(
                    gen_db, user_id, body.session_id, body.message, ledger_id=ledger_id
                )
            except Exception:
                logger.exception("stream: build context failed, user_id=%s", user_id)
                yield _sse({"type": "error", "error": "AI 服务暂不可用，请稍后重试"})
                return

            # 2) 落库用户消息
            try:
                await ai_crud.add_message(gen_db, body.session_id, "user", body.message)
            except Exception:
                logger.exception("stream: save user message failed, user_id=%s", user_id)
                yield _sse({"type": "error", "error": "消息保存失败"})
                return

            # 3) 组装消息并流式产出（注入实时财务数据，模型才能分析当月账单）
            full: list[str] = []
            try:
                async for item in _stream_chunks(
                    chat_chain.chat_stream(
                        messages, premium=plan["premium_model"], user_id=user_id
                    ),
                    request,
                    SSE_HEARTBEAT_SECONDS,
                ):
                    if item is _HEARTBEAT:
                        yield _sse({"type": "heartbeat"})
                        continue
                    full.append(item)
                    yield _sse({"type": "content", "content": item})
            except Exception as e:
                logger.exception("stream: LLM failed, user_id=%s", user_id)
                # 上游过载与「服务故障」分开报（P1-6），code 为附加字段，
                # 旧前端只读 error 不受影响。键序保持与迁移前逐字节一致。
                if ai_retry.is_upstream_busy(e):
                    yield _sse({"type": "error", "code": "UPSTREAM_BUSY",
                                "error": "AI 助手当前繁忙，请稍后重试"})
                else:
                    yield _sse({"type": "error",
                                "error": "AI 服务暂不可用，请稍后重试"})
                return

            # 4) 全部产出后，落库助手完整回复，再发 done。
            #    助手消息落库失败不拦 done：内容已送达用户，落库失败只影响
            #    历史回看，messageId 传 None 让前端跳过本地确认。
            #
            #    断连时 full 可能是半截（_stream_chunks 探测到断连后提前返回），
            #    此时用户根本没看到这些内容，落库只会污染历史。
            if await _client_gone(request):
                logger.info("stream: client gone, skip persisting answer, user_id=%s",
                            user_id)
                return

            answer = "".join(full)
            _check_citations(answer, sources)
            try:
                ai_msg = await ai_crud.add_message(
                    gen_db, body.session_id, "assistant", answer
                )
            except Exception:
                logger.exception("stream: save assistant message failed, user_id=%s", user_id)
                ai_msg = None
            yield _sse({"type": "done", "messageId": ai_msg.id if ai_msg else None,
                        "sources": sources})
        finally:
            release()
