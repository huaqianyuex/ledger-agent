# RAG 向量数据库接入方案

> **状态（2026-11-19 核对）：方案主体已落地，本文由「提案」转为「已实施方案 + 未完成项」。**
> 已落地：`rag/` 包（`types` / `embedding` / `splitter` / `ingest` / `retriever` + `store/{base,memory_store,chroma_store}`）、`RAG_*` 配置（`config/settings.py`）、知识条目模型与 outbox（`models/kb.py` / `crud/kb.py`）、索引任务（`tasks/rag_sync.py`）、管理端 8 个端点（`routers/kb.py`）、FAQ 双写与切读开关（`RAG_FAQ_DUAL_WRITE_ENABLED` / `RAG_FAQ_READ_ENABLED`）、租约与超时回收（`reclaim_stale_claims`）。
> 未落地：`qdrant_store.py`、独立的 `prompt.py` 与向量库的容器编排（`rag/__init__.py` 已显式抛「P2 预留」）；`docker-compose.yml` 不在仓库内。
> 因此下文「现状没有任何向量库」等第 0 节表述是**编写时的快照**，不代表当前实现。
>
> 适用目录：`fast_backend -fwature-expansion-version/`
> 基于当前代码快照（2026-11-04）。文中涉及数据库版本、实际 FAQ 条数、Embedding 维度、部署 worker 数等无法从代码 100% 确认的内容，统一标注 **「需确认」**，不做臆测。

---

## 0. 结论摘要

1. **现状确认：当前 RAG 没有使用任何向量数据库。**
   检索实现在 `ai/faq_retriever.py`：模块级 `_index: list[dict]` 保存全部 FAQ 的 question/answer 向量，检索时用 Python 手写余弦遍历。向量不落库、进程重启即丢；启动时 `ensure_index()` 只装关键词索引（零 Embedding 成本），语义索引必须管理员手动调 `POST /api/ai/faq/rebuild`。

2. **当前知识源只有 `faq` 表（问答对），没有文档型 RAG。**
   没有文档上传、解析、切分、chunk 表，也没有 embedding 列。所谓 RAG 是「FAQ 语义检索 + 对话 system prompt 注入」，不是「文档切分 → 向量库 → 检索」那条链路。

3. **以当前 8 条 FAQ 的规模，直接上向量库是负收益。**
   项目自己的 `docs/AI模块优化实施方案_P0-P2.md` 已明确判断：「8 条数据，线性遍历 < 0.01ms，索引构建比查询还贵」。真正值得上的触发条件是：
   - 要接 PDF / Word / Markdown 文档并做切分；
   - 要多 worker / 多实例部署，进程内索引无法共享；
   - 要把索引持久化，避免每次重启手动重建。

4. **推荐路线：先抽象 `VectorStore` 接口，默认仍走 memory；第一版用 Chroma 持久化客户端落地；规模或多实例时切 Qdrant。**
   MySQL 向量表只作为「不允许新增组件」时的兜底，不算真正的向量数据库。

5. **兼容策略：`ai/faq_retriever.py` 的公开函数签名、`/faq/search` 的 `results` 字段、`mode` 四态保持不变。**
   新能力走顶层 `backend` 字段和新的 `/api/admin/kb/*` 端点。现有测试在 `RAG_BACKEND=memory` 下必须原样通过。

---

## 1. 已读文件与关键假设

### 1.1 关键文件

| 文件 | 读到的关键事实 |
|---|---|
| `ai/faq_retriever.py` | RAG 检索核心。`_index: list[dict]` 进程内索引；question 与 answer 分别向量化取较大分；阈值用**原始余弦** `_cosine_raw`，返回分用 `(cos+1)/2`；Embedding 失败降级 2-gram 关键词；`rebuild()` 有 single-flight + 60s 冷却；`mark_stale()` 由管理端 FAQ 变更时调用；`build_knowledge_block_with_sources()` 负责对话注入；`_needs_knowledge()` 是规则闸门 |
| `ai/llm.py` | `get_embeddings()` 返回 `OpenAIEmbeddings` 单例，`base_url` 指向智谱，`timeout` 显式设置、`max_retries=0`；模型来自 `EMBEDDING_MODEL` |
| `config/settings.py` | FAQ 相关配置：`FAQ_TOP_K=3`、`FAQ_SIMILARITY_THRESHOLD=0.45`（原始余弦）、`FAQ_KEYWORD_MIN_SCORE=0.3`、`FAQ_QUERY_CACHE_SIZE=256`、`FAQ_INJECT_ENABLED`、`FAQ_RATE_LIMIT_PER_MIN=30` |
| `.env`（仅读取非敏感项） | `EMBEDDING_MODEL=embedding-3`；`OPENAI_BASE_URL=https://open.bigmodel.cn/api/paas/v4`；`CHAT_MODEL/ANALYZE_MODEL=glm-4.5-flash`；`DEBUG_MODE=false` |
| `models/chat.py` | `Faq` 表字段只有 `id/question/answer/category`；**没有 embedding 列、没有 updated_at、没有 status**；类注释明确「向量在服务启动时内存构建」 |
| `crud/ai.py` | 只有 `list_faq()` 全量查询；FAQ 的增删改在 `crud/admin.py`，不在这个文件 |
| `crud/admin.py` | `list_faq/create_faq/update_faq/delete_faq`；FAQ 是**物理删除**；`update_faq` 只更新传入字段 |
| `services/admin.py` | FAQ 增删改后调用 `faq_retriever.mark_stale("faq_created/updated/deleted")`，这是当前唯一的「写侧通知读侧」机制 |
| `schemas/admin.py` | `FaqIn` 三字段可选；`FaqOut` 只有 `id/question/answer/category` |
| `routers/admin.py` | `GET/POST/PUT/DELETE /api/admin/faq`，全部 `get_current_admin` |
| `services/ai_support.py` | `/faq/search` 的限流（30 次/分，进程内滑动窗口）、异常退款、`rebuild_index()` 业务编排 |
| `services/ai_chat.py` | `build_system_prompt()` 组装「日期锚点 + 财务数据块 + 知识库块」；`sources` 透传给前端 |
| `ai/chat_chain.py` | system prompt 的四段结构与「禁止编造」约束；知识库块以「仅供参考」注入 |
| `routers/ai.py` | `GET /api/ai/faq/search`、`POST /api/ai/faq/rebuild`；AI 模块是**裸 JSON 契约**，不套 `{code,message,data}`；`mode` 四态：`vector/keyword/empty/stale` |
| `main.py` | `lifespan` 启动时 `list_faq()` + `ensure_index()` 只装关键词索引；单进程 uvicorn 启动方式 |
| `config/db_config.py` | MySQL + `aiomysql`，SQLAlchemy 2.0 异步引擎；连接池 `pool_size=5/max_overflow=15`；无只读库/双库配置 |
| `requirements.txt` | 只有 `langchain-core`、`langchain-openai`；**没有任何向量数据库依赖**；`httpx<0.28` 是硬约束 |
| `Dockerfile` | `python:3.11-slim`，`pip install -r requirements.txt`，`uvicorn main:app`，**没有 `--workers`** |
| `tasks/purge.py` | APScheduler 的现成用法：模块级 `_scheduler`、`start_scheduler()/stop_scheduler()`、`max_instances=1`、`coalesce=True`；可作为 RAG 同步 worker 的模板 |
| `ai/security.py` | `desensitize()` 在查询向量化前抹除手机号/银行卡/身份证/邮箱；RAG 查询侧已接入 |
| `tests/test_faq_retriever.py` | 覆盖余弦口径、阈值过滤、answer 召回、降级、缓存、闸门、维度守卫、stale、single-flight；**直接操作 `fr._index/_query_cache/_rebuild_locked_until/_stale_reason`** |
| `tests/test_ai_endpoints.py` | 断言 `results[]` 的字段集合**精确等于** `{id,question,answer,category,score}`；`mode` 四态；异常路径返回 `{"results": [], "fallback": true}` |
| `tests/eval/run_eval.py` | 离线评测 hit@1 / hit@3 / MRR + 负例；真实调用 Embedding，不进 pytest |
| `docs/AI模块优化实施方案_P0-P2.md` | 明确记录「不上向量库」的判断与升级触发线：FAQ 超过 1000 条、需要按用户隔离知识库、需要多步工具调用 |
| `docs/后端接口知识点讲解.md` | 明确写「无独立向量数据库」「向量库是进程内存实现」；「刻意不用 LangChain VectorStore」 |
| `docs/后端接口文档.md` §8.11/§8.12 | `/faq/search` 与 `/faq/rebuild` 的对外契约、`mode` 语义、`stale` 行为 |

### 1.2 关键假设（需确认）

| # | 假设 | 依据 | 若不成立的影响 |
|---|---|---|---|
| A1 | MySQL 为 8.0.x，且短期不升级到 9.x | 项目用 `aiomysql` + SQLAlchemy 2.0；仓库里没有建表 SQL / 迁移文件，无法从代码确认版本 | 若是 9.x，可评估原生 `VECTOR` 类型；若是 5.7，`SKIP LOCKED`、CTE 等写法要避开 |
| A2 | 当前 `faq` 表实际约 8 条 | `docs/AI模块优化实施方案_P0-P2.md` 的基线表；本次未连库核对 | 条数若已增长到数百/数千，选型与是否需要 HNSW 的结论会变 |
| A3 | `embedding-3` 默认维度为 2048，且支持 `dimensions` 参数 | 智谱 OpenAI 兼容接口的常见行为；项目代码未显式设置 `dimensions` | 维度必须实测一次 `len(aembed_query("x"))`；collection 的 `size` 必须与之严格一致 |
| A4 | 生产按单进程运行（`uvicorn` 无 `--workers`） | `Dockerfile` 的 `CMD` 没有 workers；项目所有限流/并发/索引都是进程内状态 | 若实际多 worker，当前的内存索引、stale 标记、LRU 缓存、限流全部各自为政；向量库能解决索引共享，但限流仍需 Redis |
| A5 | 知识库是**全局**的，不按用户隔离 | `faq` 表没有 `user_id/tenant_id`；检索没有用户过滤 | 若要做「每个用户自己的知识库」，payload 必须加 `tenant_id` 并在检索时强制过滤，否则越权 |
| A6 | 要接入的文档是中文 PDF/DOCX/MD/TXT，单文件 ≤ 20MB | 项目没有文档上传功能，这是新增能力；格式/大小需产品确认 | 若还有扫描版 PDF/图片，需要 OCR，成本和链路都会变 |
| A7 | 可以新增 Python 依赖；可以新增一个容器（Qdrant）或持久化目录（Chroma） | 当前 `Dockerfile` 只装 `requirements.txt`；无 `docker-compose.yml` | 若部署环境禁止新增服务，只能走 MySQL 兜底方案 |
| A8 | 前端只消费 `results[]` 与 `mode`，能忽略新增的顶层字段 | `docs/后端接口文档.md` 与 `tests/test_ai_endpoints.py` 的契约 | 若前端做了严格 schema 校验，新增 `backend` 字段也要先沟通 |
| A9 | 允许「秒级最终一致」，不要求 FAQ 写完立刻可检索 | 当前 `mark_stale` 机制本身就是「先标脏、人工重建」 | 若要求强一致，写路径必须同步 upsert 并在失败时回滚/报错，管理端体验会变差 |
| A10 | 仓库没有 Alembic 等迁移工具，DDL 由人工执行 | 全仓未发现 `alembic/`、`migrations/`、`.sql` 文件 | 若已有外部迁移流程，本文 DDL 要并入既有流程，不能直接手工改生产库 |

---

## 2. 现状分析

### 2.1 当前 RAG 链路（代码级）

```mermaid
flowchart LR
    U[用户问题] --> G{_needs_knowledge 规则闸门}
    G -- 否 --> Z[不检索，零成本]
    G -- 是 --> D[ai_security.desensitize 脱敏]
    D --> C{query 向量 LRU 缓存}
    C -- 命中 --> S[遍历 _index 逐条余弦]
    C -- 未命中 --> E[Embedding API]
    E --> S
    S --> T{原始余弦 >= 0.45}
    T -- 否 --> K[2-gram 关键词降级]
    T -- 是 --> R[按分排序取 top_k]
    K --> R
    R --> P[拼「知识库检索结果」块注入 system prompt]
    P --> L[LLM 生成回答]
```

关键调用点：

- 对话：`services/ai_chat.py::build_system_prompt()` → `ai/faq_retriever.build_knowledge_block_with_sources()`；
- 独立检索：`routers/ai.py::faq_search()` → `services/ai_support.py::search_faq()` → `faq_retriever.search_faq_detailed()`；
- 重建：`routers/ai.py::faq_rebuild()` → `services/ai_support.py::rebuild_index()` → `faq_retriever.rebuild(rows)`；
- 写入：`routers/admin.py` → `services/admin.py` → `crud/admin.py`，提交后 `mark_stale()`。

### 2.2 数据流

```
MySQL faq(id, question, answer, category)
  → crud.ai.list_faq() 全量读出
  → faq_retriever.ensure_index()   # 启动：只装关键词，vector=None
  → faq_retriever.rebuild()        # 管理员：全量 embed(question/answer) → _index
  → search_faq_detailed()          # 每请求：embed(query) → 遍历 _index → 阈值 → top_k
```

没有 chunk 表、没有向量表、没有文档表。`faq` 是唯一知识源，也是唯一真源。

### 2.3 依赖与部署

- 依赖：`langchain-core` + `langchain-openai`，没有 `chromadb/qdrant-client/faiss/milvus/pgvector`。
- 部署：单容器、单进程 `uvicorn main:app`；MySQL 是唯一外部存储。
- 迁移：没有 Alembic，没有 `.sql` 初始化脚本；改表只能手工执行。
- 观测：`ai/observability.py` 记录 LLM 调用；`/api/ai/admin/stats` 返回进程内聚合；没有 RAG 专项指标。

### 2.4 结论：确实未使用向量数据库

证据（均可复核）：

1. `ai/faq_retriever.py` 模块 docstring 写明「进程内向量索引」，`_index: list[dict]` 是普通 Python 列表。
2. `models/chat.py::Faq` 注释写明「默认不建 embedding 列，向量在服务启动时内存构建」。
3. `main.py::lifespan` 启动只调用 `ensure_index(rows)`，其实现把 `vector/vector_answer` 置为 `None`，不调用 Embedding。
4. `requirements.txt` 没有任何向量数据库客户端。
5. 全仓 grep `chroma|faiss|milvus|qdrant|pgvector|weaviate|pinecone`，业务代码零命中（仅文档讨论）。
6. `docs/后端接口知识点讲解.md` 明确写「无独立向量数据库」「向量库是进程内存实现」。
7. `docs/AI模块优化实施方案_P0-P2.md` 把「上向量库」列进「明确不做」，并给出升级触发线。

### 2.5 现有实现的优点与边界

**值得保留的优点：**

- 阈值口径踩过坑并修正：过滤用原始余弦、展示用 `(cos+1)/2`，且注释明确禁止改回；
- 维度守卫：换模型后长度不一致会显式拒绝，避免 `zip()` 静默截断；
- single-flight + 冷却：防止管理员连点「重建」重复计费；
- 降级是显式的：`mode=keyword` 让前端知道「不是没命中，是向量服务挂了」；
- 查询脱敏、LRU 缓存、规则闸门：成本和安全都考虑过；
- `stale` 标记：写侧变更能让读侧感知。

**边界：**

- 索引不持久化：重启后语义检索不可用，必须人工 rebuild；
- 单进程：多 worker 下每个进程各建一份索引，内存翻倍且状态不一致；
- 全量遍历：O(N) 每次请求；FAQ 上千条后延迟和 CPU 都会变差；
- 无 chunk 概念：只能存问答对，长文档无法切分；
- 无增量更新：任何 FAQ 变更都只能「标脏 + 全量重建」，不能只更新一条；
- 无多租户/权限过滤：全局知识库，不能按用户隔离；
- 无向量持久化/备份：进程挂了索引就没了。

### 2.6 需要改造的模块

| 模块 | 现状 | 改造 | 原因 |
|---|---|---|---|
| `ai/faq_retriever.py` | 检索 + 索引 + 缓存 + 闸门全在一个文件 | 保留公开 API，内部改为「后端开关 + 门面」；legacy memory 路径不动 | 不破坏现有测试与调用方 |
| `ai/llm.py` | `get_embeddings()` 单例 | 增加批量、维度校验、可选 `dimensions` 配置 | 入库批量向量化需要 |
| `models/chat.py` | `Faq` 无时间/哈希/状态列 | 加 `updated_at/content_hash/index_status/index_error` | 增量同步、失败可观测 |
| 新增 `models/kb.py` | 无 | `KbDocument/KbChunk/KbIndexTask` | 文档与 chunk 持久化、outbox |
| `crud/admin.py` | FAQ 增删改 | 写入时维护 `content_hash/updated_at`；提供按 id 查 | 同步 worker 需要读最新内容 |
| `services/admin.py` | 写库后 `mark_stale` | 写库后入队同步；失败才标脏/记错误 | 从「人工全量重建」变「自动增量同步」 |
| `services/ai_support.py` | 只返回 `results/mode` | 增加顶层 `backend` 字段（可选） | 让前端/运维知道当前走哪个后端 |
| `services/ai_chat.py` | 已调用知识库块 | 不改签名，只确认新后端返回同样的 block/sources | 对话链路零改动 |
| `routers/ai.py` | 两个 FAQ 端点 | `rebuild` 增加可选 `scope`（faq/all），默认 faq | 全量重建文档时需要入口 |
| 新增 `routers/kb.py` | 无 | `/api/admin/kb/*` 文档管理 | 文档入库入口 |
| `config/settings.py` | 只有 FAQ_* | 新增 `RAG_*`、`CHROMA_*`、`QDRANT_*` | 后端切换与参数 |
| `main.py` | 启动装关键词索引 | 增加「向量库健康检查/集合初始化」（失败不阻塞启动） | 启动可观测、避免首次请求才报错 |
| `tasks/purge.py` 或新增 `tasks/rag_sync.py` | 只有清理任务 | 新增 outbox 轮询任务 | 失败重试与最终一致 |
| `requirements.txt` / `Dockerfile` | 无向量库依赖 | 新增 `requirements-rag.txt`；Docker 可选安装 | 不污染核心镜像 |
| 文档/接口文档 | 无 RAG 运维说明 | 补 §8.11 的 `backend` 字段、§8.12 的 `scope`、新增 KB 接口章节 | 契约可查 |

---

## 3. 向量数据库选型

### 3.1 约束

- 运行环境：Windows 开发 + Linux 容器部署，Python 3.11；
- 现有架构：单 FastAPI 进程、MySQL 单库、无 Redis/消息队列；
- 数据规模：当前 8 条 FAQ；若接文档，预计 10^3–10^5 个 chunk；
- 团队规模：个人/小团队，运维成本必须低；
- 必须支持：cosine、metadata 过滤、按 doc 删除、持久化、Python 客户端；
- 最好支持：异步客户端、批量 upsert、快照/备份、按 payload 过滤。

### 3.2 候选对比

| 维度 | Chroma（PersistentClient） | Qdrant（服务端） | MySQL 向量表（应用层余弦） |
|---|---|---|---|
| 形态 | 嵌入式库，数据落本地目录/SQLite | 独立服务，REST/gRPC | 复用现有 MySQL |
| 新增组件 | 无（pip 依赖） | 一个容器 + 持久卷 | 无 |
| 运维成本 | 最低 | 中（部署、备份、升级、鉴权） | 低 |
| 多进程/多实例 | **不支持**，同一目录多进程写会锁冲突/损坏 | 支持 | 支持（但每次查询全表拉取） |
| 规模上限 | 10^4–10^5 chunk 较舒适 | 10^6+ 无压力 | 10^3 以内可接受，再大延迟/内存不可控 |
| 过滤 | `where` 支持等值/`$in`/`$and` | 强，payload index + 复杂 filter | SQL WHERE，灵活 |
| 删除 | 按 id / `where` | 按 id / filter | SQL DELETE |
| 异步 | 同步客户端，需 `asyncio.to_thread` | 原生 `AsyncQdrantClient` | SQLAlchemy 异步 |
| 持久化/备份 | 目录拷贝；需停写 | snapshot API | mysqldump |
| 依赖体积 | 较大（含 onnxruntime 等，数百 MB） | 客户端很轻，服务端单独镜像 | 无 |
| 适合场景 | 毕设/单机/快速落地 | 生产、多 worker、需要稳定运维 | 禁止新增组件、数据量很小 |
| 主要风险 | 多进程写、版本 API 变动 | 多一个服务要运维 | 自己实现 ANN，等于没上向量库 |

### 3.3 推荐

**第一版：Chroma（PersistentClient），`RAG_BACKEND=chroma`。**

理由：

- 不新增服务，`pip install chromadb` 即可，符合当前「单进程 + 单容器」的部署形态；
- 数据落 `./data/chroma`，重启不丢，解决当前「重启后语义索引消失」的最大痛点；
- 支持 metadata 过滤和按 doc 删除，够覆盖 FAQ + 文档 chunk 的场景；
- 代码量最小，答辩时能讲清楚「向量库到底做了什么」。

必须接受的限制：

- **只能单进程**。如果以后上 `--workers 2+`，必须切 Qdrant；这一点要写进部署说明，不能含糊；
- 依赖体积大，建议放在 `requirements-rag.txt`，不塞进核心 `requirements.txt`；
- 锁定具体版本（Chroma 近两年 API 有 breaking change），不要写 `>=` 裸版本。

**规模/多实例版：Qdrant。**

理由：

- 原生异步客户端，和 FastAPI 的 async 风格一致；
- payload index + filter 成熟，按 `doc_id/source_type/category/status` 过滤很干净；
- snapshot 备份、collection alias 蓝绿切换，适合「换 Embedding 模型要全量重建」的场景；
- 多 worker/多实例共享一份索引，解决当前进程内索引的根本问题。

代价：多一个容器、一套备份/升级/鉴权流程；对毕设来说，除非要演示「生产级部署」，否则第一版不必上。

**兜底：MySQL 向量表 + 应用层余弦。**

只适用于「部署环境绝对不允许新增组件」的情况。把向量存 `BLOB/JSON`，查询时把候选集拉进内存算余弦。数据量超过几千条就不建议，且这本质上不是向量数据库，答辩时容易被追问「这和原来的内存索引有什么区别」——区别只是持久化了。

### 3.4 不推荐

| 方案 | 不推荐理由 |
|---|---|
| FAISS | 是向量检索库，不是数据库；没有 metadata 过滤、按 doc 删除、持久化元数据；多进程/更新语义要自己补，反而更复杂 |
| pgvector | 需要引入 PostgreSQL，项目现在是 MySQL 单库；为了向量再养一个数据库，运维和事务边界都不划算 |
| Milvus | 依赖 etcd/MinIO 等一套组件，对当前规模严重过重 |
| Elasticsearch/OpenSearch | 能做向量，但资源占用和运维复杂度远高于收益；项目也没有全文检索需求 |
| Redis Stack | 需要 Redis；当前项目刻意不用 Redis，引入后限流/并发也可以顺带迁移，但属于另一个话题 |

---

## 4. 目标架构

### 4.1 总体数据流

```mermaid
flowchart TB
    subgraph 写侧
        A[Admin FAQ CRUD] --> B[(MySQL faq)]
        A --> T[(kb_index_task outbox)]
        D[文档上传] --> P[解析/清洗/切分]
        P --> C[(kb_chunk)]
        P --> T
        T --> W[Sync Worker]
        W --> E[Embedding API]
        E --> V[(Vector Store)]
    end

    subgraph 读侧
        Q[用户问题] --> G[闸门 + 脱敏]
        G --> QE[Query Embedding]
        QE --> VS[Vector Search top_k*4]
        VS --> RR[回表校验 + 去重 + 阈值]
        RR --> F[关键词补齐（可选）]
        F --> OUT[results + mode + backend]
    end

    B -. 回表校验 .-> RR
    C -. 回表校验 .-> RR
```

设计原则：

1. **MySQL 是唯一真源，向量库是派生数据。** 任何向量库都可以从 MySQL 全量重建；备份策略以 MySQL 为准。
2. **写库先提交，再同步向量。** 不在数据库事务里做网络调用；同步失败进 outbox，不回滚业务写入。
3. **读路径必须能降级。** 向量库超时/挂掉 → 关键词检索；不能让 `/faq/search` 或对话整体 500。
4. **检索结果必须回表校验。** 向量库可能残留已删除的向量（最终一致），返回前按 `faq`/`kb_document` 的当前状态过滤，避免「幽灵条目」。
5. **模型/维度变更必须换 collection。** 不允许在同一个 collection 里混不同维度的向量。

### 4.2 模块划分

```
rag/
  __init__.py
  config.py          # 读取 settings，集中校验（backend/dim/collection）
  types.py           # Chunk / Hit / SearchResult
  embedding.py       # 批量向量化、维度校验、归一化、重试
  splitter.py        # 文档切分（结构感知 + 递归 + 重叠）
  parsers.py         # PDF/DOCX/MD/TXT -> 纯文本（可选依赖）
  store/
    __init__.py      # get_store() 工厂 + 单例
    base.py          # VectorStore Protocol + 异常
    memory_store.py  # 兼容/兜底（可选，legacy 已够用）
    chroma_store.py  # Chroma 适配
    qdrant_store.py  # Qdrant 适配
  ingest.py          # upsert_faq / delete_faq / ingest_document / rebuild_all
  retriever.py       # 检索编排：向量 + 关键词 + 去重 + 回表
  sync.py            # outbox 入队/领取/重试/对账
```

业务层（`services/ai_support.py`、`services/ai_chat.py`）只依赖 `ai/faq_retriever.py` 的原有函数；`ai/faq_retriever.py` 作为门面，按 `RAG_BACKEND` 选择 legacy 或 `rag.retriever`。这样：

- 现有测试直接操作 `fr._index` 的用例不受影响；
- 新后端可以独立单测；
- 回滚只需改环境变量，不用回滚代码。

### 4.3 核心接口

```python
# rag/types.py
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Chunk:
    id: str                 # 向量 ID，确定性生成，如 faq:1:q / doc:12:0:v2
    doc_type: str           # faq | file
    doc_id: str             # faq:1 / doc:12
    chunk_index: int
    field: str              # question | answer | content
    content: str
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Hit:
    id: str
    doc_type: str
    doc_id: str
    content: str
    metadata: dict
    score: float            # 统一为原始余弦相似度，值域 [-1, 1]
```

```python
# rag/store/base.py
from typing import Protocol


class VectorStoreError(RuntimeError):
    """向量库不可用/超时/写入失败，调用方应降级或重试"""


class VectorStore(Protocol):
    name: str

    async def ensure(self, dim: int) -> None: ...
    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> None: ...
    async def delete(self, *, ids: list[str] | None = None, doc_id: str | None = None) -> None: ...
    async def search(
        self, vector: list[float], *, top_k: int, where: dict | None = None
    ) -> list[Hit]: ...
    async def count(self) -> int: ...
    async def health(self) -> bool: ...
```

约定：

- **`Hit.score` 一律是原始余弦**，不是距离、不是归一化展示分。适配器负责换算：
  - Chroma：`distance = 1 - cosine` → `score = 1 - distance`；
  - Qdrant：cosine 的 `score` 本身就是相似度，直接透传。
- 展示分仍由 `faq_retriever._to_display_score()` 统一换算，保持前端口径不变。
- `where` 使用统一的中性字典（如 `{"status": "active"}`），由适配器翻译成 Chroma `where` 或 Qdrant `Filter`；业务层不写后端方言。

### 4.4 数据结构（DDL）

> 项目没有 Alembic，以下 SQL 需要人工执行；建议放到 `scripts/migrate_rag.sql`，并在发布清单里勾选。

```sql
-- 1) faq 表补增量同步所需字段
ALTER TABLE faq
  ADD COLUMN updated_at   BIGINT      NOT NULL DEFAULT 0 COMMENT '毫秒时间戳',
  ADD COLUMN content_hash CHAR(64)    NULL     COMMENT 'sha256(question|answer|category)',
  ADD COLUMN index_status TINYINT     NOT NULL DEFAULT 0 COMMENT '0待索引 1已索引 2失败',
  ADD COLUMN index_error  VARCHAR(255) NULL    COMMENT '最近一次索引失败原因',
  ADD KEY idx_faq_index_status (index_status);

-- 2) 文档表（仅文件型知识源；FAQ 仍以 faq 表为准）
CREATE TABLE kb_document (
  id           BIGINT       NOT NULL AUTO_INCREMENT,
  title        VARCHAR(255) NOT NULL,
  source_type  VARCHAR(16)  NOT NULL DEFAULT 'file' COMMENT 'file/url',
  source_uri   VARCHAR(512) NULL,
  category     VARCHAR(50)  NULL,
  content_hash CHAR(64)     NOT NULL COMMENT '原文 sha256，用于去重',
  version      INT          NOT NULL DEFAULT 1,
  status       TINYINT      NOT NULL DEFAULT 1 COMMENT '1生效 0已删',
  chunk_count  INT          NOT NULL DEFAULT 0,
  created_at   BIGINT       NOT NULL,
  updated_at   BIGINT       NOT NULL,
  deleted_at   BIGINT       NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  UNIQUE KEY uk_kb_doc_hash (content_hash),
  KEY idx_kb_doc_status (status, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 3) chunk 表：FAQ 与文件共用；不建外键（doc_type 有两种来源）
CREATE TABLE kb_chunk (
  id              VARCHAR(160) NOT NULL COMMENT '即向量 ID',
  doc_type        VARCHAR(16)  NOT NULL COMMENT 'faq/file',
  doc_id          VARCHAR(64)  NOT NULL COMMENT 'faq:1 / doc:12',
  chunk_index     INT          NOT NULL DEFAULT 0,
  field           VARCHAR(16)  NOT NULL DEFAULT 'content' COMMENT 'question/answer/content',
  content         MEDIUMTEXT   NOT NULL,
  content_hash    CHAR(64)     NOT NULL,
  embedding_model VARCHAR(64)  NOT NULL,
  embedding_dim   INT          NOT NULL,
  status          TINYINT      NOT NULL DEFAULT 0 COMMENT '0待索引 1已索引 2失败',
  created_at      BIGINT       NOT NULL,
  updated_at      BIGINT       NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_kb_chunk_pos (doc_type, doc_id, chunk_index, field),
  KEY idx_kb_chunk_doc (doc_type, doc_id),
  KEY idx_kb_chunk_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 4) outbox：索引任务，失败重试与对账的依据
CREATE TABLE kb_index_task (
  id           BIGINT      NOT NULL AUTO_INCREMENT,
  op           VARCHAR(16) NOT NULL COMMENT 'upsert/delete/reindex',
  target_type  VARCHAR(16) NOT NULL COMMENT 'faq/doc',
  target_id    VARCHAR(64) NOT NULL,
  status       TINYINT     NOT NULL DEFAULT 0 COMMENT '0待处理 1处理中 2完成 3失败',
  retry_count  INT         NOT NULL DEFAULT 0,
  next_retry_at BIGINT     NOT NULL DEFAULT 0,
  last_error   VARCHAR(500) NULL,
  created_at   BIGINT      NOT NULL,
  updated_at   BIGINT      NOT NULL,
  PRIMARY KEY (id),
  KEY idx_kb_task_pick (status, next_retry_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

字段口径说明：

- `updated_at/created_at` 用 **BIGINT 毫秒**，与项目 `sessions/messages` 的口径一致；`faq` 原本没有时间列，补上后管理端可展示「最后更新时间」。
- `kb_chunk` 不建外键是刻意的：`doc_type=faq` 指向 `faq.id`，`doc_type=file` 指向 `kb_document.id`，MySQL 无法用一条外键表达多态。用应用层 + 对账脚本保证。
- `content_hash` 统一为 `sha256` 十六进制小写；计算前先做 NFKC、去首尾空白、把连续空白折叠为单空格，避免「只改了一个空格」触发重新向量化。
- FAQ 的一条记录通常产生 2 个 chunk：`field=question` 与 `field=answer`；answer 超过 `RAG_CHUNK_SIZE` 时按 `chunk_index=1..n` 继续切，`field` 仍为 `answer`。

### 4.5 向量 payload / metadata

```json
{
  "chunk_id": "faq:1:q",
  "doc_type": "faq",
  "doc_id": "faq:1",
  "source_id": "1",
  "field": "question",
  "category": "预算",
  "title": "预算怎么设置",
  "chunk_index": 0,
  "content_hash": "…",
  "embedding_model": "embedding-3",
  "embedding_dim": 2048,
  "version": 1,
  "status": "active",
  "updated_at": 1730000000000
}
```

注意：

- Chroma 的 metadata **不接受 `None`**，所有值必须是 `str/int/float/bool`；可选字段用空串或省略。
- Qdrant 的 payload 可以放 `text`，但建议正文仍以 MySQL 为准，payload 只放检索与展示必需字段；需要正文时回表。
- 不建议把用户隐私字段放进 payload；文档入库前做一次 PII 扫描（至少手机号/银行卡/身份证/邮箱），命中则告警并让管理员确认。

---

## 5. 完整流程

### 5.1 文档切分

#### 5.1.1 解析

| 格式 | 解析器 | 说明 |
|---|---|---|
| PDF | `pypdf`（纯文本）或 `pdfplumber`（版面） | 扫描版 PDF 无文本层，需要 OCR；本项目暂不支持，需确认是否有此类文档 |
| DOCX | `python-docx` | 读段落 + 表格文本；页眉页脚默认跳过 |
| Markdown | 直接读文本 | 保留标题层级，便于结构切分 |
| TXT | 直接读文本 | 需检测编码（utf-8/gbk） |

解析后统一做清洗：

1. Unicode NFKC；
2. 去掉零宽字符、重复空行；
3. PDF 去页眉页脚（按重复出现的短行启发式）；
4. 合并被硬换行拆断的句子（中文行尾不是标点且下一行不是标题时合并）；
5. 保留段落边界（`\n\n`）。

#### 5.1.2 切分策略

采用「结构优先 + 递归回退」：

1. **按标题切大节**：Markdown `#`、`第X章/第X节`、`一、二、`、全大写短行；记录 `heading_path`。
2. **按段落切**：`\n\n`。
3. **按句子切**：`。！？；`（中文）+ `.?!;`（英文），避免把一句话截断。
4. **按窗口切**：仍超长时按 `RAG_CHUNK_SIZE` 硬切，保留 `RAG_CHUNK_OVERLAP` 重叠。

参数建议：

| 参数 | 默认 | 说明 |
|---|---|---|
| `RAG_CHUNK_SIZE` | 500 字 | 中文按字符计；embedding 模型按 token 计，500 字通常安全 |
| `RAG_CHUNK_OVERLAP` | 80 字 | 约 15%，保证跨段语义连续 |
| `RAG_CHUNK_MAX` | 800 字 | 超过必须切，避免超模型输入上限 |
| `RAG_CHUNK_MIN` | 50 字 | 低于此值合并到相邻 chunk；纯标题且无正文的丢弃 |
| `RAG_MAX_CHUNKS_PER_DOC` | 2000 | 成本护栏；超过拒绝入库并提示拆分文件 |

FAQ 的切分规则不同：

- `question` 不切，整条一个 chunk；
- `answer` ≤ 800 字整条一个 chunk；超过则按句子切，`chunk_index` 递增；
- 检索命中任一 answer chunk，都归并到同一个 `faq_id`，取最高分返回。

#### 5.1.3 质量检查

入库前逐 chunk 检查：

- 去空白后长度 < `RAG_CHUNK_MIN` → 丢弃或合并；
- 纯符号/纯数字/重复字符 → 丢弃；
- 与同文档已有 chunk 的 `content_hash` 相同 → 去重；
- 包含大量乱码（替换字符比例 > 5%）→ 标记文档解析失败，提示换 PDF/OCR。

### 5.2 向量化

```python
# 伪代码，实际放 rag/embedding.py
async def embed_chunks(chunks: list[Chunk]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for batch in batched(chunks, RAG_EMBED_BATCH):
        texts = [c.content for c in batch]
        vecs = await with_retry(lambda: get_embeddings().aembed_documents(texts))
        if len(vecs) != len(texts):
            raise ValueError(f"embedding 返回条数不匹配：{len(texts)} -> {len(vecs)}")
        dims = {len(v) for v in vecs}
        if len(dims) != 1:
            raise ValueError(f"同批次维度不一致：{sorted(dims)}")
        if dims.pop() != RAG_EMBEDDING_DIM:
            raise ValueError("维度与 RAG_EMBEDDING_DIM 不一致，拒绝入库")
        vectors.extend(normalize(v) for v in vecs)
    return vectors
```

要点：

- **批量 32 条**起步；遇到 429/5xx 用 `ai/retry.with_retry` 指数退避；整批失败时二分拆批，定位坏输入。
- **维度守卫**：现有 `faq_retriever` 已有这条逻辑，入库侧必须同样做；不要假设 provider 永远返回同一维度。
- **归一化**：cosine 检索理论上不需要，但归一化后点积=余弦，换后端/换距离函数时行为一致；统一 L2 归一化。
- **幂等**：同一 `content_hash` 的 chunk 不重复 embed；更新时只 embed 变化的 chunk。
- **成本**：管理端入口 + 每文档 chunk 上限 + 批量 + 失败重试上限；重建接口保留 single-flight/冷却。
- **模型记录**：每个 chunk 存 `embedding_model/embedding_dim`；检索时如果 query 向量的模型与 chunk 不一致，直接跳过该 chunk（或拒绝服务），不能混算。

### 5.3 入库

写路径分两步，**先 MySQL 后向量库**：

```
1. 业务写 MySQL（faq 或 kb_document/kb_chunk），提交事务
2. 计算 content_hash，比较是否变化
3. 变化 → 写 kb_index_task(op=upsert)
4. 立即尝试同步（可选，RAG_SYNC_ON_WRITE=true）
   成功 → chunk.status=1, faq.index_status=1, task.status=2
   失败 → task.status=0/3 + next_retry_at，faq.index_status=2，接口仍返回成功
5. 未变化 → 跳过（metadata 变更只更新 payload，不重新 embed）
```

为什么不在事务里同步：

- Embedding 是外部网络调用，耗时几百毫秒到数秒；放在事务里会长时间持锁，MySQL 连接池只有 5+15，很容易打满；
- 向量库写入失败不应该让「新增 FAQ」失败——业务真源已经写成功，索引可以补偿。

确定性 ID：

| 来源 | 向量 ID |
|---|---|
| FAQ question | `faq:{faq_id}:q` |
| FAQ answer 第 0 段 | `faq:{faq_id}:a:0` |
| FAQ answer 第 n 段 | `faq:{faq_id}:a:{n}` |
| 文档第 n 个 chunk | `doc:{doc_id}:{n}:v{version}` |

同 ID upsert 天然幂等；更新时不需要先删。

### 5.4 索引

**Chroma：**

```python
import asyncio
import chromadb


class ChromaStore:
    name = "chroma"

    def __init__(self, path: str, collection: str):
        self._client = chromadb.PersistentClient(path=path)
        self._col = self._client.get_or_create_collection(
            name=collection,
            metadata={"hnsw:space": "cosine"},
            embedding_function=None,   # 向量由业务层传入，禁用默认 embedding
        )

    async def upsert(self, chunks, vectors):
        await asyncio.to_thread(
            self._col.upsert,
            ids=[c.id for c in chunks],
            embeddings=vectors,
            documents=[c.content for c in chunks],
            metadatas=[c.metadata for c in chunks],
        )

    async def search(self, vector, *, top_k, where=None):
        res = await asyncio.to_thread(
            self._col.query,
            query_embeddings=[vector],
            n_results=top_k,
            where=where or None,
            include=["documents", "metadatas", "distances"],
        )
        hits = []
        for i, cid in enumerate(res["ids"][0]):
            distance = res["distances"][0][i]
            hits.append(Hit(
                id=cid,
                doc_type=res["metadatas"][0][i]["doc_type"],
                doc_id=res["metadatas"][0][i]["doc_id"],
                content=res["documents"][0][i],
                metadata=res["metadatas"][0][i],
                score=1.0 - distance,   # Chroma cosine distance -> 原始余弦
            ))
        return hits
```

注意：

- `embedding_function=None` 的可用性随 Chroma 版本变化，锁版本后先写一个冒烟测试；若该版本不接受 `None`，传一个只抛错的假函数，确保不会偷偷下载/调用默认模型。
- `PersistentClient` 是同步的，所有调用走 `asyncio.to_thread`；同一进程内用一把 `asyncio.Lock` 串行化写，避免 SQLite 写冲突。
- 不要多个进程共享同一个 `CHROMA_PERSIST_DIR`；要么单 worker，要么换 Qdrant。

**Qdrant：**

```python
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, VectorParams


client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY or None)
await client.create_collection(
    collection_name=collection,
    vectors_config=VectorParams(size=RAG_EMBEDDING_DIM, distance=Distance.COSINE),
)
# 为常用过滤字段建 payload index
for field in ("doc_type", "doc_id", "category", "status"):
    await client.create_payload_index(collection, field, field_schema="keyword")
```

- Qdrant 的 `score` 就是 cosine 相似度，直接作为 `Hit.score`。
- 写入用 `upsert(points=[PointStruct(...)], wait=True)` 分批；`wait=True` 保证写完立即可查，管理端操作可以接受这点延迟。
- 版本差异：`qdrant-client` 1.10+ 用 `query_points`，旧版用 `search`；锁版本后按实际 API 写适配器，不要把两种写法混在一个函数里。

**MySQL 兜底（可选）：**

- `kb_chunk` 加 `embedding MEDIUMBLOB`（float32 小端拼接）或 `JSON`；
- 检索时 `SELECT id, doc_id, content, embedding FROM kb_chunk WHERE status=1`，在 Python 里算余弦；
- 只适合小数据量；要显式标注「非 ANN，全表扫描」。

### 5.5 检索

```
1. 规则闸门 _needs_knowledge()：保持现状，知识库型问句才检索
2. 查询脱敏 desensitize()：保持现状
3. query 向量：LRU 缓存；缓存 key 加入 embedding_model + collection
4. 向量检索：top_n = max(top_k * RAG_CANDIDATE_MULTIPLIER, 10)
   where = {"status": "active"}（FAQ 可加 doc_type=faq）
5. 阈值过滤：raw cosine >= FAQ_SIMILARITY_THRESHOLD（默认 0.45）
6. 回表校验：按 doc_id 批量查 faq / kb_document，剔除已删除/已下线
7. 去重：同一 faq_id / doc_id 取最高分；FAQ 的 q/a 两个向量合并
8. 关键词补齐（可选）：向量结果不足 top_k 时，用现有 2-gram 分数补足，
   仍用 FAQ_KEYWORD_MIN_SCORE 过滤；命中的条目标记来源为 keyword
9. 排序取 top_k，返回 results（字段不变）
10. mode 判定：
    - 向量后端可用且有命中 → vector
    - 向量后端不可用/超时 → keyword
    - 知识库为空 → empty
    - 需要全量重建（模型变更/索引损坏）→ stale
```

关于混合检索（hybrid）：

- 当前数据量下，向量召回已经够用；关键词补齐只作为「向量漏召回」的兜底，不建议一上来做复杂 RRF 融合。
- 如果以后文档量大、专有名词多，再引入 BM25（MySQL FULLTEXT + ngram parser，或 `jieba` + 内存倒排）。注意 MySQL 中文全文索引需要 `ngram_token_size` 配置，属于 DBA 变更，需确认。
- 不要直接把向量分和关键词分加权平均：两者量纲不同，容易调出一个「看起来有分、实际排序乱」的阈值。要么分组补齐，要么用 RRF（按排名而非分数融合）。

### 5.6 更新

| 场景 | 处理 |
|---|---|
| FAQ 改 question/answer | 重新计算 hash；变化则 upsert 对应向量；answer 变短导致 chunk 数减少时，删除多余的 `faq:{id}:a:{n}` |
| FAQ 只改 category | 不重新 embed；更新 `kb_chunk` 与向量 payload 的 `category`（Chroma `update` metadata / Qdrant `set_payload`） |
| 文档替换 | `version += 1`；新 chunk ID 带 `v{n}`；全部 upsert 成功后删除旧版本向量；失败则保留旧版本，读路径继续用旧版本 |
| 文档只改标题 | 更新 `kb_document.title` 与 payload 的 `title`，不重新 embed |
| 模型/维度变更 | 新建 collection（如 `kb_chunks_embedding3_2048_v2`）→ 全量重建 → 校验 → 切 `RAG_COLLECTION` → 保留旧 collection 7 天回滚 |

更新的一致性：

- 「先写新、再删旧」；不要先删后写，否则重建失败会导致知识真空。
- 读路径按 `doc_id` 去重取最高分，新旧版本短暂共存不会让用户看到重复条目。
- 旧版本清理用 outbox 任务，失败可重试；对账脚本能发现残留。

### 5.7 删除

**FAQ 删除（当前是物理删除）：**

1. 先删 MySQL（保持现有行为）；
2. 写 `kb_index_task(op=delete, target=faq:{id})`；
3. worker 调 `store.delete(doc_id="faq:{id}")`；
4. 删除 `kb_chunk` 中对应行；
5. 读路径回表校验：`faq` 查不到 → 丢弃该命中（即使向量还在）。

**文档删除（建议软删）：**

1. `kb_document.status=0, deleted_at=now_ms()`；
2. 读路径过滤 `status=0`，立即不可见；
3. 异步删除向量与 chunk；
4. `PURGE_DELAY_DAYS` 后物理删除文档与残留 chunk（复用 `tasks/purge.py` 的思路）。

**为什么必须回表校验：**

向量库删除是最终一致的：worker 挂了、网络超时、任务重试中，都会出现「MySQL 已删、向量还在」。如果只靠向量库过滤，用户会搜到已删除的 FAQ——这正是当前 `mark_stale` 想解决但解决不彻底的问题。回表校验是一次 `IN` 查询，成本可接受。

### 5.8 全量重建与模型切换

```
POST /api/ai/faq/rebuild?scope=faq|all
  1. single-flight + 60s 冷却（沿用现有逻辑）
  2. 读取全量 faq（scope=all 时再读 kb_document/kb_chunk）
  3. 计算目标 chunk 集合与 ID
  4. 分批 embed（32/批）
  5. 写入新 collection（蓝绿）或原地 upsert
  6. 删除不在目标集合的旧向量（按 doc_id/version filter）
  7. 校验 store.count() 与期望条数
  8. 切换 RAG_COLLECTION / Qdrant alias
  9. 旧 collection 保留 7 天，供回滚
```

蓝绿 vs 原地：

- 数据量 < 1 万 chunk、单进程：原地 upsert + 删除 stale 即可，简单；
- 数据量大、要求零停机、多实例：Qdrant 用 alias 切换（`kb_chunks_active` 指向新 collection），Chroma 用配置切换 + 重启/重读 collection 句柄。

重建的幂等性：

- 同样的输入重复重建，结果应一致（ID 确定性 + upsert）；
- 重建过程中读请求仍走旧 collection/旧向量，不阻塞；
- 重建失败不回滚旧数据，只记录错误，下一次重试。

### 5.9 一致性与对账

| 机制 | 作用 |
|---|---|
| outbox + 定时 worker | 写后同步失败的重试；默认 30s 一轮，指数退避，最多 5 次 |
| 回表校验 | 读路径兜底，避免幽灵条目 |
| 对账脚本 | 比对 MySQL chunk ID 集合与向量库 ID 集合，输出缺失/孤儿；可选自动修复 |
| 管理端状态 | `faq.index_status/index_error`、`kb_document.status`、`/api/admin/kb/stats` 暴露 pending/failed 数 |
| 告警 | `index_status=2` 超过 N 条、outbox 积压超过 M 条、向量库 health=false 时日志 error |

对账脚本建议：

```bash
python scripts/rag_reconcile.py --scope faq
python scripts/rag_reconcile.py --scope all --fix
```

输出：

```
mysql_chunks=120, store_points=118
missing_in_store: faq:3:a:0, faq:7:q
orphan_in_store: faq:9:q
```

---

## 6. 接口、模块与数据结构改动

### 6.1 新增 API（全部管理员）

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/admin/kb/documents` | 上传文档（multipart），解析/切分/入库，返回 `docId/chunkCount/status` |
| GET | `/api/admin/kb/documents` | 文档列表（分页、状态、chunk 数、失败原因） |
| GET | `/api/admin/kb/documents/{id}` | 文档详情 + chunk 列表 + 索引进度 |
| POST | `/api/admin/kb/documents/{id}/reindex` | 单文档重建 |
| DELETE | `/api/admin/kb/documents/{id}` | 软删文档 + 异步删向量 |
| GET | `/api/admin/kb/stats` | 向量库 health、count、pending/failed 任务数、维度/模型 |
| POST | `/api/admin/kb/search-test` | 管理员调试检索（可选，返回分数/来源/后端） |

请求/响应仍遵循管理端的 `{code,message,data}` 信封（与 `/api/admin/faq` 一致），不要套 AI 模块的裸 JSON 契约。

### 6.2 修改 API

| API | 改动 | 兼容性 |
|---|---|---|
| `GET /api/ai/faq/search` | 顶层新增 `backend`（`memory/chroma/qdrant`，可选）；`results[]` 字段不变 | 兼容；现有测试只断言 item 字段集合，新增顶层字段不影响 |
| `POST /api/ai/faq/rebuild` | 新增可选 query `scope=faq|all`，默认 `faq`；响应保持 `{success,count}` | 兼容 |
| `GET /api/admin/faq` | `FaqOut` 增加 `indexStatus/indexError/updatedAt`（可选字段） | 兼容；前端忽略即可 |
| `GET /api/health` | 增加 `rag: {backend, ok, count, dim}`（可选） | 兼容；不建议因 RAG 失败把整体 health 判 500，除非有明确 SLO |

**不要做的事：**

- 不要在 `results[]` 里加 `matchType/backend` 等字段——`tests/test_ai_endpoints.py::test_results_carry_contract_fields` 断言字段集合精确相等，加了就红；
- 不要把 `mode` 改成 `vector_db` 之类的新值——前端和文档只认四态；
- 不要把 `/api/ai/**` 的裸 JSON 改成信封；
- 不要改 `search_faq_detailed(query, top_k=...)` 的签名——测试用 `_fake(query, top_k=None)` 打桩。

### 6.3 模块改动清单

| 类型 | 文件 | 说明 |
|---|---|---|
| 新增 | `rag/__init__.py` | 包入口 |
| 新增 | `rag/types.py` | `Chunk/Hit` |
| 新增 | `rag/config.py` | 读取/校验 `RAG_*` |
| 新增 | `rag/embedding.py` | 批量向量化、维度守卫、归一化 |
| 新增 | `rag/splitter.py` | 结构感知切分 |
| 新增 | `rag/parsers.py` | PDF/DOCX/MD/TXT 解析（可选依赖） |
| 新增 | `rag/store/base.py` | `VectorStore` Protocol |
| 新增 | `rag/store/chroma_store.py` | Chroma 适配 |
| 新增 | `rag/store/qdrant_store.py` | Qdrant 适配 |
| 新增 | `rag/store/__init__.py` | 工厂 + 单例 + health |
| 新增 | `rag/ingest.py` | FAQ/文档入库、删除、重建 |
| 新增 | `rag/retriever.py` | 检索编排 |
| 新增 | `rag/sync.py` | outbox 入队/领取/重试 |
| 新增 | `models/kb.py` | `KbDocument/KbChunk/KbIndexTask` |
| 新增 | `schemas/kb.py` | 管理端出入参 |
| 新增 | `services/kb.py` | 文档管理用例 |
| 新增 | `routers/kb.py` | `/api/admin/kb/*` |
| 新增 | `tasks/rag_sync.py` | APScheduler 轮询 outbox |
| 新增 | `scripts/migrate_rag.sql` | DDL |
| 新增 | `scripts/rag_reindex.py` | 全量重建 CLI |
| 新增 | `scripts/rag_reconcile.py` | 对账 CLI |
| 修改 | `config/settings.py` | `RAG_*`、`CHROMA_*`、`QDRANT_*` |
| 修改 | `models/chat.py` | `Faq` 加四列 |
| 修改 | `crud/admin.py` | 写 FAQ 时维护 `content_hash/updated_at`；按 id 查 |
| 修改 | `services/admin.py` | 写后入队同步；失败记 `index_status`，不再无条件 `mark_stale` |
| 修改 | `schemas/admin.py` | `FaqOut` 加可选字段 |
| 修改 | `ai/faq_retriever.py` | 门面：按 `RAG_BACKEND` 分流；legacy 路径保留 |
| 修改 | `services/ai_support.py` | 成功响应加 `backend`；重建支持 `scope` |
| 修改 | `routers/ai.py` | `rebuild` 透传 `scope` |
| 修改 | `main.py` | 启动初始化向量库（失败不阻塞）+ 启动 sync worker |
| 修改 | `requirements-rag.txt`（新增） | Chroma/Qdrant/解析器 |
| 修改 | `Dockerfile` | 可选安装 RAG 依赖 + 持久化目录 |
| 修改 | `docs/后端接口文档.md` | 补新字段/新接口 |

---

## 7. 配置、依赖、部署与运维

### 7.1 依赖

核心 `requirements.txt` **不动**，新增 `requirements-rag.txt`：

```text
# Chroma 方案（第一版）
chromadb>=1.0,<2.0        # 实际请锁定到团队实测通过的补丁版本
pypdf>=4.0,<6.0           # PDF 纯文本解析
python-docx>=1.1,<2.0     # DOCX 解析

# Qdrant 方案（二选一）
# qdrant-client>=1.10,<2.0
```

为什么单独放：

- Chroma 依赖较重（含 onnxruntime 等），核心镜像不需要；
- 不装 RAG 依赖时，`RAG_BACKEND=memory` 仍可启动，符合「可选增强」的项目风格；
- 代码里对 Chroma/Qdrant 的 import 必须放在适配器内部（懒加载），不能在 `rag/__init__.py` 顶层 import，否则缺依赖会直接启动失败。

### 7.2 配置

```dotenv
# 后端选择：memory（默认，现有行为）| chroma | qdrant
RAG_BACKEND=memory

# 集合与维度
RAG_COLLECTION=kb_chunks_v1
# ⚠️ 必须与 EMBEDDING_MODEL 实际返回维度一致（2026-11-05 实测：OpenCSG
# text-embedding-3-small = 1536 维；原智谱 embedding-3 = 2048 维，已弃用）
RAG_EMBEDDING_DIM=1536

# 检索
RAG_TOP_K=3
RAG_CANDIDATE_MULTIPLIER=4
RAG_SCORE_THRESHOLD=0.45      # 文档 chunk 的阈值；FAQ 仍用 FAQ_SIMILARITY_THRESHOLD
RAG_KEYWORD_MIN_SCORE=0.3
RAG_ENABLE_HYBRID=true
RAG_SEARCH_TIMEOUT_SECONDS=2

# 切分
RAG_CHUNK_SIZE=500
RAG_CHUNK_OVERLAP=80
RAG_CHUNK_MAX=800
RAG_CHUNK_MIN=50
RAG_MAX_CHUNKS_PER_DOC=2000

# 写入/同步
RAG_SYNC_ON_WRITE=true
RAG_OUTBOX_INTERVAL_SECONDS=30
RAG_OUTBOX_MAX_RETRY=5

# 影子模式：双跑对比，不切读路径
RAG_SHADOW_ENABLED=false

# Chroma
CHROMA_PERSIST_DIR=./data/chroma

# Qdrant
QDRANT_URL=http://127.0.0.1:6333
QDRANT_API_KEY=
```

口径说明：

- `RAG_BACKEND=memory` 是默认值，保证「不配置也能跑」，也保证现有测试/本地开发零变化。
- `RAG_SCORE_THRESHOLD` 与 `FAQ_SIMILARITY_THRESHOLD` 分开：FAQ 的 0.45 是经过调参的，文档 chunk 的分布不同，不能直接复用同一个值。第一版可以先都取 0.45，再用评测集调。
- `RAG_EMBEDDING_DIM` 必须显式配置，不要从第一次返回的向量「猜」；启动时与 collection 的 `size` 比对，不一致直接禁用向量后端并回退 keyword，日志写清楚。

### 7.3 部署

**Chroma（第一版）：**

```yaml
# docker-compose.yml（当前仓库没有，需要新增；MySQL 可按现有方式外置）
services:
  api:
    build: .
    env_file: .env
    environment:
      RAG_BACKEND: chroma
      CHROMA_PERSIST_DIR: /app/data/chroma
    volumes:
      - ./data/chroma:/app/data/chroma
    ports:
      - "8080:8080"
    command: uvicorn main:app --host 0.0.0.0 --port 8080
    # ⚠️ 不要加 --workers；Chroma PersistentClient 不支持多进程共享同一目录
```

**Qdrant（规模版）：**

```yaml
services:
  qdrant:
    image: qdrant/qdrant:v1.12.4   # 锁定版本，按实际可用版本调整
    volumes:
      - ./data/qdrant:/qdrant/storage
    ports:
      - "6333:6333"
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:6333/healthz"]
      interval: 30s
      timeout: 5s
      retries: 3

  api:
    build: .
    env_file: .env
    environment:
      RAG_BACKEND: qdrant
      QDRANT_URL: http://qdrant:6333
    depends_on:
      qdrant:
        condition: service_healthy
```

**Dockerfile 变更：**

```dockerfile
# 可选安装 RAG 依赖：默认不装，构建时 --build-arg INSTALL_RAG=1
ARG INSTALL_RAG=0
COPY requirements.txt requirements-rag.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_RAG" = "1" ]; then pip install --no-cache-dir -r requirements-rag.txt; fi
```

注意：`requirements.txt` 里 `httpx>=0.27.0,<0.28` 是硬约束，装 Chroma/Qdrant 时不要让它们把 httpx 升上去；装完跑一次 `pip check`。

### 7.4 运维

| 事项 | 做法 |
|---|---|
| 备份 | 以 MySQL 为准；Chroma 目录定期快照（停写或文件系统快照）；Qdrant 用 snapshot API |
| 恢复 | 先恢复 MySQL，再 `scripts/rag_reindex.py --all` 重建向量库；不要把向量库当唯一备份 |
| 扩容 | Chroma 只能单进程；Qdrant 可水平扩展/加副本（按需） |
| 升级 | 锁版本；升级 Chroma/Qdrant 前先在测试环境跑 `tests/eval/run_eval.py --suite faq` |
| 重建窗口 | 全量重建可能持续数分钟（取决于 chunk 数/Embedding 限流）；管理端显示进度，读路径继续用旧 collection |
| 失败处理 | outbox 重试 5 次后置 failed；管理端可见；对账脚本修复；不要静默丢弃 |
| 安全 | Qdrant 不要裸奔公网；开 API key / 内网；Chroma 目录权限 700；上传文件做类型/大小/路径校验 |

### 7.5 监控

建议在 `/api/health` 增加：

```json
{
  "status": "ok",
  "version": "1.0.0",
  "rag": {
    "backend": "chroma",
    "ok": true,
    "collection": "kb_chunks_v1",
    "count": 120,
    "dim": 2048
  }
}
```

指标（日志或 `ai/observability.py` 扩展）：

- `rag_search_total{backend,mode}`；
- `rag_search_latency_ms`（p50/p95）；
- `rag_fallback_total{reason}`（timeout/error/empty）；
- `rag_embed_chunks_total` / `rag_embed_tokens_total`（成本）；
- `rag_outbox_pending` / `rag_outbox_failed`；
- `rag_reconcile_missing` / `rag_reconcile_orphan`。

告警线（建议，需按实际流量调）：

- `rag_outbox_failed > 0` 持续 10 分钟；
- `rag_outbox_pending > 100`；
- `rag_search` p95 > 1s（不含 Embedding 上游）；
- `rag.health=false` 持续 1 分钟。

---

## 8. 与现有 RAG 链路的兼容/迁移

### 8.1 兼容原则

1. **公开函数不变**：`rebuild/ensure_index/search_faq/search_faq_detailed/build_knowledge_block/build_knowledge_block_with_sources/mark_stale/stale_reason/index_size/has_vector_index/RebuildBusy/rebuild_cooldown_left` 全部保留。
2. **返回结构不变**：`results[]` 仍是 `{id,question,answer,category,score}`；`mode` 仍是四态。
3. **测试不变**：`RAG_BACKEND=memory` 时走 legacy 路径，`tests/test_faq_retriever.py` 与 `tests/test_ai_endpoints.py` 原样通过。
4. **数据库向后兼容**：新增列都有默认值；旧代码（如果回滚）读 `faq` 不受影响。
5. **部署可回滚**：`RAG_BACKEND=memory` 一个环境变量即可切回，不需要回滚代码/数据库。

### 8.2 迁移阶段

| 阶段 | 做什么 | 读路径 | 写路径 | 退出条件 |
|---|---|---|---|---|
| P0 确认 | 核实 A1–A10；实测 embedding 维度；确认 FAQ 条数 | 不变 | 不变 | 假设清单全部有结论 |
| P1 抽象 | 新增 `rag/` 接口与 Chroma 适配；DDL；`RAG_BACKEND=memory` 默认 | legacy | legacy | 现有测试全绿；新接口单测通过 |
| P2 双写 | FAQ 写库后入队 + 同步写 Chroma；memory 索引仍维护 | legacy | 双写 | 对账无缺失；失败可重试 |
| P3 影子 | `RAG_SHADOW_ENABLED=true`：读走 memory，同时查 Chroma，记录 diff/延迟 | memory（权威） | 双写 | 影子 hit@1 不低于基线；p95 可接受 |
| P4 切读 | `RAG_BACKEND=chroma`；失败回退 legacy/keyword | Chroma | 双写 | 连续 24h 无异常；评测达标 |
| P5 文档 | 上线 `/api/admin/kb/*`；文档入库/切分/检索 | Chroma | Chroma | 文档评测集通过 |
| P6 收敛 | 观察 1–2 周；决定是否删除 memory 写路径/索引 | Chroma/Qdrant | Chroma/Qdrant | 回滚预案仍可用 |

### 8.3 影子模式细节

```python
# 伪代码：只在 RAG_SHADOW_ENABLED=true 时执行
primary = await legacy_search(query, top_k)
try:
    shadow = await rag_retriever.search(query, top_k=top_k)
    log_shadow_diff(query, primary, shadow)   # 只记录，不影响返回
except Exception:
    log_shadow_error(query)
return primary
```

记录字段：`query_hash`（不要记录原文，避免 PII）、`primary_ids`、`shadow_ids`、`overlap@k`、`primary_latency_ms`、`shadow_latency_ms`、`mode`。

切读标准（建议）：

- 影子 7 天，正例 hit@1 不低于基线 1 个百分点；
- 负例误召回不高于基线；
- 向量库 p95 检索延迟（不含 Embedding）< 150ms（本地 Chroma）；
- outbox 无 failed，对账 missing=0；
- 回滚演练通过。

### 8.4 数据迁移

1. 执行 `scripts/migrate_rag.sql`；
2. 回填 `faq.updated_at = 当前毫秒`、`content_hash = sha256(...)`（脚本处理，不要手工）；
3. 启动应用（`RAG_BACKEND=memory`），确认现有功能正常；
4. `python scripts/rag_reindex.py --scope faq` 全量写入 Chroma；
5. 对账：`mysql_chunks == store_points`；
6. 跑 `tests/eval/run_eval.py --suite faq`，与基线对比；
7. 切 `RAG_BACKEND=chroma`，观察 24h；
8. 文档功能上线后，再跑 `--scope all`。

### 8.5 回滚

| 场景 | 动作 |
|---|---|
| 向量库检索效果差 | `RAG_BACKEND=memory`，重启；数据库新增列不影响旧逻辑 |
| Chroma 文件损坏 | 停写 → 备份目录 → 删除/重建 collection → `rag_reindex.py --all` |
| Qdrant 服务不可用 | 应用自动降级 keyword；恢复后 outbox 补偿；必要时切 memory |
| Embedding 模型变更导致维度不一致 | 新 collection + 全量重建；旧 collection 保留 7 天 |
| 新代码引入回归 | 回滚代码 + `RAG_BACKEND=memory`；数据库列保留（有默认值，不阻塞） |

---

## 9. 风险点

| # | 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|---|
| R1 | Embedding 实际维度与 `RAG_EMBEDDING_DIM` 不一致 | 中 | 写入/检索全错 | 启动校验 + 入库前 `len(vec)` 校验；首次上线先跑一次真实调用确认 |
| R2 | Chroma 多进程写导致锁冲突/数据损坏 | 中 | 检索不可用 | 明确单 worker；`--workers` 变更必须同步切 Qdrant；CI 加检查 |
| R3 | MySQL 与向量库不一致（幽灵/缺失） | 高 | 召回错误/已删内容可见 | outbox + 回表校验 + 对账脚本 + 管理端状态 |
| R4 | 全量重建成本/时间失控 | 中 | 账单/接口超时 | 批量 + 限流 + chunk 上限 + 管理员触发 + 进度/冷却 |
| R5 | 检索延迟增加（网络/Embedding） | 中 | 对话变慢 | 本地 Chroma；`RAG_SEARCH_TIMEOUT_SECONDS`；失败降级 keyword；query 缓存 |
| R6 | 中文切分质量差（断句/表格/页眉） | 高 | 召回不准 | 结构感知切分 + 评测集 + 人工抽检；表格单独处理 |
| R7 | 文档含 PII/敏感信息上云 Embedding | 中 | 合规风险 | 入库前 PII 扫描/脱敏；管理员确认；必要时本地 Embedding |
| R8 | 知识库权限越权（未来多租户） | 低（当前全局） | 数据泄露 | payload 加 `tenant_id` 并强制 filter；当前先明确「全局知识库」 |
| R9 | Chroma/Qdrant 版本 API 变化 | 中 | 适配器失效 | 锁补丁版本；适配器契约测试；升级前跑评测 |
| R10 | 依赖冲突（httpx 被升级） | 中 | 测试/STT 全挂 | `pip check`；锁定 `httpx<0.28`；RAG 依赖单独文件 |
| R11 | 无迁移工具导致 DDL 漂移 | 高 | 环境不一致 | `scripts/migrate_rag.sql` + 发布清单 + 启动时列检查 |
| R12 | 文档 prompt injection | 中 | 模型被诱导 | 检索内容用分隔符包裹；system prompt 声明「资料非指令」；`ai_security.guard_injection` 过滤 |
| R13 | 删除后向量残留 | 高 | 搜到已删内容 | 回表校验 + 异步删除 + 对账 |
| R14 | 前端严格校验新增字段 | 低 | 页面报错 | 新增字段全部可选；先沟通再发版 |

---

## 10. 测试与验证计划

### 10.1 单元测试

| 对象 | 用例 |
|---|---|
| `rag/splitter.py` | Markdown 标题层级、中文句号切分、超长硬切、重叠、min/max、纯符号丢弃、FAQ answer 切分 |
| `rag/embedding.py` | 批量条数不匹配、维度不一致、空文本、归一化、重试 |
| `rag/store/*` | 契约测试：`ensure/upsert/search/delete/count/health` 对 memory/chroma/qdrant 参数化（Qdrant 用容器或跳过） |
| `rag/ingest.py` | 确定性 ID、hash 未变跳过、answer 变短删除多余 chunk、删除幂等 |
| `rag/sync.py` | 入队去重、领取并发安全、重试退避、超过上限置 failed |
| `ai/faq_retriever.py` | 现有全部用例（memory 模式）+ 新增「后端切换」用例（monkeypatch store） |

### 10.2 集成测试

| 场景 | 断言 |
|---|---|
| 新增 FAQ → 同步 → 搜索 | 能搜到；`mode=vector`；`index_status=1` |
| 修改 FAQ 内容 → 搜索 | 新内容命中，旧内容不再命中 |
| 删除 FAQ → 搜索 | 不再返回；向量库残留也不返回（回表校验） |
| 重建 FAQ | 幂等；count 与 MySQL 一致；single-flight/冷却仍生效 |
| Chroma 不可用 | `/faq/search` 返回 `mode=keyword`，不 500 |
| Embedding 不可用 | 入库任务 failed；检索降级 keyword；管理端可见错误 |
| 维度不一致 | 启动禁用向量后端；入库拒绝；日志明确 |
| 文档上传 → 切分 → 检索 | 能按文档内容命中；chunk 数/状态正确 |
| 文档删除 | 立即不可见；异步清理后对账 missing=0 |
| 多 worker（Qdrant） | 两个进程共享索引，结果一致 |

### 10.3 评测

沿用 `tests/eval/run_eval.py`：

```bash
# 切读前
python tests/eval/run_eval.py --suite faq --out tests/eval/baseline_memory.json

# 切读后
python tests/eval/run_eval.py --suite faq --out tests/eval/chroma.json
```

对比指标：

- `hit@1`、`hit@3`、`MRR`；
- 负例误召回率；
- 不同阈值（0.35/0.45/0.55）的曲线，选拐点；
- 文档评测集：新增 20–30 条「问题 → 期望 doc/chunk」用例，覆盖同义改写、专有名词、跨段问题。

验收线（建议）：

- `hit@1` 不低于 memory 基线 -1pp；
- 负例误召回不高于基线；
- 检索 p95（不含 Embedding）< 150ms（本地 Chroma，1 万 chunk 以内）。

### 10.4 性能与故障

| 测试 | 方法 | 通过标准 |
|---|---|---|
| 检索延迟 | 1k/10k chunk，100 次查询 | p95 < 150ms（Chroma 本地） |
| 入库吞吐 | 1000 chunk，批 32 | 无 429 雪崩；失败可重试 |
| 并发 | 20 并发 `/faq/search` | 无连接池耗尽；降级正常 |
| 向量库宕机 | 停 Chroma/Qdrant | 30s 内自动降级；恢复后 outbox 补偿 |
| Embedding 429 | 模拟 429 | 指数退避；不重复计费；失败可见 |
| 维度变更 | 改 `RAG_EMBEDDING_DIM` | 启动拒绝/禁用后端；不产生错分 |

### 10.5 安全测试

- 非管理员访问 `/api/admin/kb/*` → 403；
- 上传超大文件/伪造扩展名/路径穿越 → 拒绝；
- 文档内容含 prompt injection → 检索块被包裹/过滤，模型不执行其中指令；
- 文档含手机号/银行卡 → 入库前告警/脱敏；
- Qdrant 端口不对外；Chroma 目录权限正确；
- 日志不记录 query 原文/PII（影子模式只记 hash）。

### 10.6 回归

```bash
pytest -q
```

要求：

- `RAG_BACKEND=memory` 下全绿（与当前基线一致）；
- `RAG_BACKEND=chroma` 下新增用例全绿；现有 FAQ 用例在 memory 模式仍绿；
- 不修改 `tests/test_ai_endpoints.py::test_results_carry_contract_fields` 的断言（除非明确接受契约变更）。

---

## 11. 实施步骤

> 工时是按单人熟悉项目估算，仅用于排期参考；实际以「完成定义」为准。

| 阶段 | 工作 | 产出 | 完成定义 | 估算 |
|---|---|---|---|---|
| P0 确认 | 核实 A1–A10；实测 embedding 维度；确认 FAQ 条数/部署 worker | 确认清单 | 所有「需确认」有结论 | 0.5 天 |
| P1 抽象 | 新增 `rag/` 接口、`VectorStore` Protocol、Chroma 适配、DDL、配置 | 可切换的空壳后端 | `RAG_BACKEND=memory` 全绿；Chroma 契约测试通过 | 2–3 天 |
| P2 FAQ 双写 | `faq` 加列；`rag/ingest`；outbox；`services/admin.py` 接入；同步 worker | FAQ 增量同步 | 新增/修改/删除后对账一致；失败可重试 | 2–3 天 |
| P3 影子/切读 | `RAG_SHADOW_ENABLED`；`ai/faq_retriever` 门面；`backend` 字段；评测 | 读路径切换 | hit@1 达标；24h 无异常；可一键回滚 | 1–2 天 |
| P4 文档入库 | 解析/切分/chunk 表/上传接口/管理页（前端另算） | 文档型 RAG | 上传→切分→检索闭环；删除无幽灵 | 3–5 天 |
| P5 Qdrant（可选） | Qdrant 适配、compose、payload index、alias、压测 | 多实例方案 | 2 worker 共享索引；快照恢复演练 | 2–3 天 |
| P6 运维收尾 | 对账脚本、健康检查、监控、文档、演练 | 运维手册 | 告警可用；回滚演练通过 | 1–2 天 |

建议顺序：**P1 → P2 → P3 先把 FAQ 跑通，再决定要不要做 P4/P5。** 如果只是答辩要体现「向量数据库」，P1–P3 足够；如果论文/系统要讲「文档知识库」，P4 是主体；P5 只在明确要多 worker/生产部署时做。

---

## 12. 待确认清单

1. **MySQL 版本**：8.0 / 8.4 / 9.x？是否允许执行 `ALTER TABLE` / 新建表？是否有 DBA 流程？
2. **当前 `faq` 实际条数**：还是 8 条，还是已经增长？是否只有 FAQ 一种知识源？
3. **`embedding-3` 实际维度**：默认是否 2048？是否支持 `dimensions` 参数？是否允许显式设 1024 以省存储？
4. **部署 worker 数**：生产是否 `uvicorn --workers N`？是否有多个 API 实例？这决定 Chroma 能否用。
5. **是否允许新增容器**：能否部署 Qdrant？还是只能加 Python 依赖/目录？
6. **文档类型与体量**：PDF/DOCX/MD/TXT？是否有扫描版 PDF/图片？单文件大小、总文档数、预期 chunk 数？
7. **知识库权限**：全局共享，还是未来要按用户/租户隔离？是否需要文档级权限？
8. **前端契约**：能否接受 `/faq/search` 顶层新增 `backend` 字段？管理端能否新增 KB 页面？
9. **成本预算**：Embedding 调用是否按量计费？全量重建频率/可接受成本？是否需要本地 Embedding 模型？
10. **合规**：文档内容是否允许发送到智谱云端做 Embedding？是否含个人信息/商业敏感信息？
11. **一致性要求**：FAQ 新增后是否必须「立刻可搜」？还是秒级最终一致可接受？
12. **是否需要多语言**：当前中文为主；若未来英文/混合，切分与关键词降级策略要调整。

---

## 13. 一句话建议

**先把「向量库」当成一个可替换的存储适配器，而不是重写 RAG。** 用 `RAG_BACKEND` 开关把新链路旁路接入，memory 路径保底；FAQ 双写 + 影子对比 + 评测达标后再切读。这样即使向量库选错、版本踩坑、维度不一致，也只是回退一个环境变量的事，不会把现有对话和检索一起拖下水。
