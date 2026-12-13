# AI 对话模块重构方案：结构收敛 + 财务画像 + 财务知识 RAG

> 适用目录：`fast_backend -fwature-expansion-version/`
> 编写日期：2026-11-04（基于当日代码快照，所有"现状"均有文件/行号依据）
> 前置阅读：`docs/RAG向量数据库接入方案.md`、`docs/AI模块优化实施方案_P0-P2.md`、`docs/MySQL9向量能力与Agent检索策略评估.md`
> 原则：**保留现有全部已上线功能与对外契约**，重写对话模块内部结构，新增画像与知识 RAG 两个能力。方案不直接改代码。
>
> **实施状态（2026-11-05 补齐 + 环境验证后）**：M1–M4 已全部实施并回归通过（**823 passed, 1 skipped**）。
> 本文档正文已逐条标注：**✅ 已完成** · **🟡 部分完成** · **⏳ 未完成**（含阻塞原因）。
> 差异明细、实测数据与上线前置清单见 **§十**；本轮（P2 清理 + risk 缓解 + faq 双写）补齐记录见 **§十一**。

---

## 〇、需确认的假设（未反馈前按"默认口径"执行）

| # | 假设/确认项 | 默认口径（方案按此编写） | 若不成立的影响 |
|---|---|---|---|
| C1 | 用户描述的"已实现能力"（对话历史/上下文/流式/记账查询）**属实**。但实际范围更大：还有自然语言记账（19 端点中占 3 个）、消费分析、预算规划、语音转写、FAQ 检索、管理统计 | 本方案只重构"对话主链路 + FAQ/知识检索"，**记账/分析/语音链路不动** | 若记账链路也要重构，需另立方案（牵涉幂等/确认卡契约，风险完全不同） |
| C2 | 画像触发口径"连续记账满 30 个自然日"的"连续"多严格？ | **严格口径**：存在连续 30 个自然日窗口，每天 ≥1 条 `status=1` 记录 | 宽松口径（"首记账日起满 30 天且累计记账 ≥30 天"）只需改 eligibility 一个函数 |
| C3 | "预算执行情况"的预算从哪来？项目**没有预算存储表**（`/analyze/budget` 的结果不落库） | 画像 v1 用「结余率 + 支出集中度」作预算执行代理口径；P1 再评估 `user_budget` 表 | 若必须对比"用户自己设的预算"，需先加预算表，画像排期 +3 天 |
| C4 | Embedding 维度 | ~~`EMBEDDING_MODEL=embedding-3`，默认 2048 维~~ **已实测（2026-11-05）**：向量后端切到 OpenCSG `text-embedding-3-small`，`scripts/rag_probe_dim.py` 实测 **1536 维** | collection `size` 与维度强绑定，实测后写入 `RAG_EMBEDDING_DIM` |
| C5 | 部署形态 | 单进程 `uvicorn`（Dockerfile 无 `--workers`）→ 可用 Chroma | 多 worker/多实例 → 直接 Qdrant，跳过 Chroma |
| C6 | `/chat`、`/chat/stream` 响应中 `sources[]` 能否**增量加字段** | 能。faq 条目精确断言 `{id,question,answer,category,score}` 的测试路径不动字段，kb 条目是 `sources[]` 的新增成员 | 前端严格校验则 kb 来源改走新字段 `kbSources`，旧字段不动 |
| C7 | 财务知识来源形态 | P0 = **管理员录入结构化知识条目**（标题/分类/正文/来源），P2 = 文件上传（PDF/DOCX）复用同一切分管线 | 若必须 P0 支持文件上传，M3 排期 +3~5 天 |
| C8 | 画像的用户可见形态 | P0 = 对话注入 + `GET /api/ai/profile` 接口；前端画像页**不在本方案内**（前端另排期） | 无影响，接口先行 |
| C9 | 知识/账单数据发智谱云端做 Embedding/LLM 的合规性 | 允许（现有 FAQ 已如此）；入库前仍做 PII 扫描 | 需换本地 Embedding，选型见 §6 |
| C10 | MySQL 版本 | 按 Community 8.x/9.x 处理，**不用 MySQL 做向量检索**（`docs/MySQL9向量能力与Agent检索策略评估.md` 已论证 Community 版无 `DISTANCE()`/向量索引） | 若是 HeatWave 可另议，但不改变本方案结构 |
| C11 | 画像刷新频率与扣费 | 自动每 30 天刷新一次 + 手动刷新限 1 次/天；手动刷新**不扣**会员 `daily_analyze` 额度（复用 analyze 档并发槽） | 仅影响两个常量与配额口径 |

**✅ 确认结果**：C1（范围确认）、C2（严格连续 30 天）、C3（结余率 + 参考线的代理口径）、C5、C6、C7（结构化条目录入）、C8、C9、C10、C11 均已按"默认口径"落地实现。
**✅ 全部确认完成（含 C4，2026-11-05 复审）**：C4 已实测——向量后端切到 OpenCSG `text-embedding-3-small`，实测 **1536 维**并回填 `.env`（`RAG_EMBEDDING_DIM=1536`）；`scripts/rag_probe_dim.py` 与三处维度守卫（启动 / 写入 / 查询）保留生效。

---

## 一、现状问题：保留 / 重写 / 删除

### 1.1 复杂度热点（均有代码定位）

| # | 问题 | 位置 | 后果 | 处置 | 优先级 |
|---|---|---|---|---|---|
| P-1 | **流式对话编排整体压在路由层**：配额、并发槽、SSE 生成器、独立 DB 会话、组包/落库顺序、错误分类全在 `event_gen` 里（约 120 行、四层嵌套） | `routers/ai.py:242-318` | 与非流式 `services/ai_chat.chat_once` 重复实现同一流程（归属校验、先组包后落库、脱敏、`is_upstream_busy` 分类、sources 透传各两份）；新增画像块/知识块要改两处 | ✅ **已完成**：抽 `services/ai_chat.py` 统一管线（`chat_once`/`chat_stream` 共享组包、错误分类、响应载荷），路由退化为转发 | **P0** |
| P-2 | **prompt 组装分散三层**：基础约束在 `ai/chat_chain.SYSTEM_PROMPT`，日期锚点+财务块+知识块在 `services/ai_chat.build_system_prompt`，块内容又在 `ai/context.py` / `ai/faq_retriever.py`；且 `chat_chain.build_system_prompt` 与 service 层同名函数易混淆 | `ai/chat_chain.py:41`、`services/ai_chat.py:42-81` | 每新增一个注入块（本次要加画像块、知识块）都要理解整条链路；块顺序、失败降级语义靠注释维持 | ✅ **已完成**：`CONTEXT_BLOCKS` 有序块注册表（日期→财务→画像→FAQ→kb 知识），每块独立 try/降级文本，任一块失败不阻断对话 | **P0** |
| P-3 | **faq_retriever 六合一**：内存存储、余弦计算、关键词降级、LRU 缓存、single-flight 重建、规则闸门、prompt 组块全在一个 444 行文件 | `ai/faq_retriever.py` | 知识 RAG（chunk/向量库/引用）无法在"FAQ 问答对内存索引"上生长；仓库已有 `docs/RAG向量数据库接入方案.md` 结论：抽 `VectorStore` 门面 | ✅ **已完成（RAG 部分）**：`rag/` 包（向量协议 + memory/chroma 适配 + 切分 + 入库 + 检索 + outbox）；✅ **faq 双写 + 切读均已上线**（`RAG_FAQ_DUAL_WRITE_ENABLED` / `RAG_FAQ_READ_ENABLED` 已开，读失败自动回落内存索引）；影子对比 hit@1 19/20 一致 | **P0**（RAG 部分 ✅）/ P1（faq 切读 ✅） |
| P-4 | 同名异层函数、死注释、小重复 | `crud/ai.py` 多处 `# TODO: 实现`（实已实现）；`_KB_EXCLUDE` 正则里 `涨了|降了|涨了` 重复；两处 `build_system_prompt` 同名 | 阅读成本 | ✅ **已完成**（`crud/ai.py` 死注释已删、`_KB_EXCLUDE` 去重、`build_knowledge_block` 兼容包装已移除且测试迁到 `*_with_sources`） | P2 |
| P-5 | `crud/statistics.py` 聚合函数**月份边界写死**，画像需要任意日期区间聚合 | `crud/statistics.py:15-80` | 画像统计只能复用口径不能复用实现 | ✅ **已完成**：`get_range_summary` / `get_range_category_stats`（月度函数改为薄委托，`CASE WHEN` 与禁 gather 约束原样保留） | **P0** |

### 1.2 明确保留（不重写清单——scope 控制）

| 保留项 | 理由 |
|---|---|
| **对外契约**：AI 模块裸 JSON（HTTP 200 + `{"error"}`）、SSE `data:{type:content\|done\|error}` 事件、毫秒时间戳、`mode` 四态、`/faq/search` 条目字段集合 | 路由头注释明示"违反即前端崩"；本方案零契约破坏 |
| 记账链路：`BookkeepingFlow` 九步流程、`normalizers.py` 纯函数、金额确认卡两步契约、幂等日志 | P0-P2 文档已论证"确定性状态机优于 Agent"，且刚上线金额确认卡 |
| 分析链路：`analyze_chain` 结构化输出 + `_sanitize_budget` 夹逼 | 模式可直接被画像描述生成复用 |
| 横切设施：`ai/security`（脱敏/注入过滤）、`ai/retry`、`ai/observability`、`services/guard`/`quota`、`utils/ai_concurrency`、`SlidingWindowRateLimiter` | 已经过一轮安全审查修复，画像/RAG 直接挂接 |
| `ai/memory.build_history`（尾部窗口 + 历史脱敏）、`ai/context` 财务块口径（含显式降级文本） | 逻辑正确、有踩坑注释，只换调用位置不换实现 |
| 会话/消息/反馈 CRUD、语音链路、`tasks/purge.py` 调度模式 | 无复杂度问题；调度器模式被画像任务直接复用 |
| 既有测试（`tests/test_faq_retriever.py` 等直接操作 `fr._index` 的用例） | legacy 路径保留即全绿，是重构安全网 |

### 1.3 删除清单

仅内部实现，无对外删除：

1. ✅ 路由内流式编排代码（已被 service 管线取代）；
2. ✅ service/router 两份 prompt 拼接逻辑（已合并为 `ContextAssembler`）；
3. ✅ `build_knowledge_block` 兼容包装（P2 已完成：测试改调 `build_knowledge_block_with_sources`，包装函数删除）；
4. ✅ §1.1 P-4 列出的死注释与正则重复项。

**对外端点 19 个全部保留、契约不变。**

---

## 二、目标架构

```mermaid
flowchart TB
    subgraph 接入层
        R1[routers/ai.py 薄路由]
        R2[routers/kb.py 管理端知识库]
        R3[routers/admin.py FAQ CRUD 不动]
    end

    subgraph 用例层 services/
        S1[ai_chat.ConversationPipeline<br/>流式/非流式统一管线]
        S2[ai_session / ai_support 不动]
        S3[profile.py 画像用例]
        S4[kb.py 知识条目用例]
    end

    subgraph 领域层 ai/ + rag/
        CA[ContextAssembler<br/>有序块注册表]
        B1[日期锚点块]
        B2[财务数据块<br/>ai/context 不动]
        B3[画像块<br/>读 ProfileService 缓存]
        B4[知识块<br/>rag.retriever]
        CH[chat_chain / analyze_chain<br/>不动]
        PS[profile_chain<br/>LLM 描述生成·结构化输出]
        RG[rag/<br/>retriever·ingest·splitter<br/>store: memory/chroma/qdrant]
        FR[faq_retriever legacy 门面]
    end

    subgraph 数据层
        DB[(MySQL<br/>sessions/messages/faq<br/>+ user_financial_profile<br/>+ kb_entry/kb_chunk/kb_index_task)]
        VDB[(向量库 Chroma→Qdrant)]
    end

    T1[tasks/profile.py<br/>APScheduler 每日 eligible 扫描]
    T2[tasks/rag_sync.py<br/>outbox 轮询 30s]

    R1 --> S1 --> CA
    CA --> B1 & B2 & B3 & B4
    B3 --> S3 --> DB
    B4 --> RG --> VDB
    RG -.回表校验.-> DB
    S1 --> CH
    R2 --> S4 --> DB
    S4 --> RG
    T1 --> S3
    T2 --> RG
    R3 -.mark_stale/入队.-> FR
```

**关系要点**

1. **对话主链路**：路由 → `ConversationPipeline` → `ContextAssembler` 产出四类块 → `chat_chain` 流式产出。画像与知识都是"块"，管线不知道它们的存在（开闭原则）。
2. **画像服务**：生成（定时/手动）走 `ProfileService`，读取走进程内 TTL 缓存（10 分钟），对话路径**零额外 DB 查询**。
3. **RAG 服务**：MySQL 是唯一真源，向量库是派生索引（仓库 RAG 文档原则 1，原样沿用）；读路径永远能降级（gate→向量→阈值→回表→关键词兜底）。
4. **调度**：复用 `tasks/purge.py` 的 APScheduler 可选依赖模式（未安装只 warning 不阻塞启动），新增 `tasks/profile.py`、`tasks/rag_sync.py` 两个 job。
5. **配额/并发/脱敏/重试/观测**：画像生成复用 `ai/retry` + `ai/observability`（新增 `KIND_PROFILE`）；对话路径新增成本为零（画像块读缓存、知识块被 `_needs_knowledge` 闸门拦住）。

---

## 三、接口设计

### 3.1 新增：用户画像（AI 模块裸 JSON 契约）

**`GET /api/ai/profile`** ✅（P0，`get_current_regular_user`）

```
出参 200:
{ "profile": {                       # null = 尚无画像
    "titleCode": "foodie", "title": "吃喝大户", "titleRuleVersion": 1,
    "riskLevel": "一般",
    "description": "近 90 天餐饮占比 42%……",   # 已脱敏，≤200 字
    "highlights": ["餐饮集中度高", "结余率连续两月为正"],
    "stats": { "periodStart": "2026-08-06", "periodEnd": "2026-11-04",
               "recordedDays": 87, "totalExpense": "12345.67",   # 金额为字符串
               "totalIncome": "20000.00", "savingsRate": 38.3,
               "topCategories": [{"name":"餐饮","share":42.1,"amount":"5200.00","count":86}] },
    "generatedBy": 0, "version": 2, "updatedAt": "..." } },
  "eligibility": { "eligible": false, "requiredDays": 30,
                   "consecutiveDays": 12, "earliestEligibleDate": "2026-11-22" } }
```

错误：无业务错误分支（无画像返回 `profile:null`）；认证失败走全局 401。

**`POST /api/ai/profile/refresh`** ✅（P0，手动刷新）

| 入参 | 出参成功 | 错误（HTTP 200 裸 error + code） |
|---|---|---|
| 无 body | `{"success":true, "profile":{...}}` | `PROFILE_NOT_ELIGIBLE` 不满 30 天；`PROFILE_GENERATING` 上一次仍在生成中；`PROFILE_RATE_LIMITED` 今日已刷过（1 次/天）；429 `CONCURRENCY_LIMIT`（复用 `llm_guard`，占 analyze 档并发但不扣 `daily_analyze`——生成是 30 天一次的低频操作，扣会员额度会显得"没花钱先扣量"，此点列入 C11 一并确认） |

**`GET /api/ai/profile/history`** ✅（P2）：版本列表，出参 `{items:[{version,title,generatedAt,periodEnd}]}`。

**管理员** ✅（P2，信封契约）：`GET /api/admin/profiles?userId=&status=`、`POST /api/admin/profiles/{userId}/regenerate`（403 非管理员；后者先归档置死失败行再重建）。

### 3.2 新增：财务知识库（管理端信封契约，与 `/api/admin/faq` 一致）

| 方法/路径 | 入参 | 出参 data | 错误 |
|---|---|---|---|
| ✅ `POST /api/admin/kb/entries`（P0） | `{title*, category*, tags?, content*(markdown), sourceRef?, effectiveDate?, expireDate?}` | `{id, chunkCount, indexStatus}` | 400 校验；409 `content_hash` 重复 |
| ✅ `GET /api/admin/kb/entries`（P0） | `keyword/category/indexStatus/page/size` | 分页 `{records,total}`，含 `chunkCount/indexStatus/indexError` | — |
| ✅ `PUT /api/admin/kb/entries/{id}`（P0） | 同 POST（部分更新） | `{id, version(+1), indexStatus:0}` | 404 |
| ✅ `DELETE /api/admin/kb/entries/{id}`（P0） | — | `{success}`（软下线 status=0，向量异步删） | 404 |
| ✅ `POST /api/admin/kb/entries/{id}/reindex`（P1） | — | `{success, chunkCount}` | 409 重建中 |
| ✅ `GET /api/admin/kb/stats`（P1） | — | `{backend, ok, vectorCount, dim, embeddingModel, faqDualWrite, faqRead, faqShadow, tasks, activeChunks, entries, citations}` | — |
| ✅ `POST /api/admin/kb/search-test`（P2） | `{query*, topK?}` | `{query, gate, mode, results[{entryId,chunkId,title,headingPath,content,score}]}`；绕闸门检索，`gate` 解释线上为何不召回 | — |

### 3.3 变更：既有接口（全部向后兼容）

| 接口 | 变更 | 兼容性说明 |
|---|---|---|
| ✅ `POST /chat`、`POST /chat/stream`（P0 行为与重构前逐字节等价；P1 sources 增强已实现） | `sources[]` **新增成员类型**：kb 条目 `{ref:"[1]", sourceType:"kb", entryId, chunkId, title, headingPath?, score}`；faq 条目保持 `{id,question,score}` 不加不减。`done` 事件同结构 | 旧前端只读已有字段不受影响（C6）；`sources` 为空数组时语义不变（= 无知识命中，兜底话术由模型按 system prompt 输出） |
| ✅ `GET /faq/search`（P2） | 顶层加 `backend:"memory"\|"chroma"`（失败路径 `{results,fallback}` **不含**该字段，语义不合并） | 已实现：现有测试断言 item 字段集合，顶层新增安全 |
| ✅ `POST /faq/rebuild`（P2） | 加 `?scope=faq\|all`，默认 faq 行为不变；`all` 额外全量重建知识条目 | 原有字段不变，`all` 时多 `kbQueued` |
| ✅ `GET /api/health`（P2） | 已加 `rag:{backend,dim,ok,count}`、`profile:{jobEnabled,lastRun}` | 已实现：探测失败只降级 `ok:false`，整体仍 200（有用例验证「不摘实例」） |

### 3.4 错误码总表

| code | HTTP | 场景 | 状态 |
|---|---|---|---|
| `QUOTA_EXCEEDED` / `CONCURRENCY_LIMIT` / `UPSTREAM_BUSY` | 200(SSE 内 error 事件)/429 | 既有，不变 | 保留 |
| `PROFILE_NOT_ELIGIBLE` `PROFILE_GENERATING` `PROFILE_RATE_LIMITED` `PROFILE_FAILED` | 200 | 画像四态（`PROFILE_FAILED` = 重试耗尽，需管理员介入） | **✅ 新增 P0** |
| `KB_DUPLICATED` | 409 | 知识条目 hash 重复（实现为 409 中文提示） | **✅ 新增 P0** |
| （无码）`{"results":[],"mode":"keyword"}` | 200 | RAG 降级**不打错误码**，用 mode 表达（沿用既有口径） | 保留 |

---

## 四、数据设计

> 无 Alembic，DDL 放 `scripts/migrate_profile_rag.sql` 进发布清单；业务表沿用 `IdMixin/TimestampMixin`（DATETIME），AI 对话族表的毫秒口径不扩散到新表。

### 4.1 `user_financial_profile`（画像表，P0）✅ **已实现**（`models/profile.py` + DDL §1）

| 字段 | 类型 | 说明 |
|---|---|---|
| id / created_at / updated_at | mixin | |
| `user_id` | BIGINT, FK→users | 索引 `(user_id, status)` |
| `period_start` / `period_end` | DATE | 统计窗口（默认 end=生成日、start=end-90 天，与记账史取交） |
| `recorded_days` / `record_count` | INT | 窗口内记账自然日数 / 笔数 |
| `stats_snapshot` | JSON | 全部**系统计算**：`totalIncome/totalExpense/savingsRate/avgDailyExpense/topCategories[≤5]{categoryId,name,amount,share,count}/expenseConcentration(top3 份额和)`。**金额一律字符串 Decimal**（项目"禁 float 存钱"铁律延申到 JSON） |
| `title_code` / `title_label` | VARCHAR(32) | 规则引擎输出（见 §5.1），如 `foodie` / `吃喝大户` |
| `title_rule_version` / `caliber_version` / `prompt_version` | INT | **审计三版本**：称号规则、统计口径、生成 prompt 各自独立版本化，口径变更可解释"为什么两次画像不一样" |
| `risk_level` | VARCHAR(8) | 低/一般/高（复用 ExpenseAnalysis 枚举） |
| `highlights` | JSON | 亮点/风险条目（规则产出事实条目，LLM 可润色措辞但不产数字） |
| `description` | VARCHAR(500) | LLM 叙述，落库前过 `ai_security.sanitize` |
| `description_source` | TINYINT | 1=LLM 生成 0=模板兜底（LLM 失败降级的显式标记） |
| `model` | VARCHAR(64) | 生成用模型（审计） |
| `generated_by` | TINYINT | 0 定时 / 1 用户手动 / 2 管理员 |
| `status` | TINYINT | 0 生成中（兼单飞锁）/ 1 生效 / 2 失败 / 3 已归档 |
| `retry_count` / `next_retry_at` / `last_error` | | 失败重试字段（§5.1） |
| `version` | INT | 每次刷新 +1；`uk(user_id, version)` 防并发重号；旧版本置 3 保留为历史 |

**记账数据统计口径**（写入 `stats_snapshot`，`caliber_version=1`）：

- 数据源：`records WHERE user_id AND status=1`（软删不计入，与 `crud/statistics.py` 头注释口径一致）；`type 0=支出/1=收入`；金额 Decimal。
- 资格窗口：检查"连续 30 自然日"（C2 严格口径）——取该用户 distinct `date` 升序序列，Python 内扫最长连续段（候选用户量级为百/千，无需 SQL 窗口函数）。
- 统计窗口：`period_end` 往前 90 天（不足 90 天取全部历史）；跨月所以新增 `get_range_summary / get_range_category_stats`（P-5），内部复用 `CASE WHEN` 单查询 + 顺序 await 约束。
- 派生指标（四舍五入 1 位小数）：`savings_rate=(income-expense)/income`（income≤0 时为 null）；`share=cat_amount/total_expense`；`avg_daily_expense=expense/recorded_days`。
- 边界：窗口内支出为 0 → 画像照常生成但 `title_code=rookie`、描述写"数据尚少"；timezone 用服务器本地日期（与 `date.today()` 现状一致，调度器 tz=Asia/Shanghai）。
- **预算执行（C3）**：v1 = 结余率对照 20% 参考线 + top1 份额对照 50% 参考线（50/30/20 法则的支出侧简化），`highlights` 中输出"结余率高于/低于参考线"类事实；`user_budget` 表 P1 再评估。

### 4.2 `kb_entry`（财务知识条目表，P0）✅ 与 `kb_chunk`（P0）✅ **已实现**（`models/kb.py` + DDL §2）

| kb_entry 字段 | 说明 | kb_chunk 字段 | 说明 |
|---|---|---|---|
| id, created_at/updated_at | mixin | `id` VARCHAR(160) PK | **即向量 ID**，确定性：`entry:{eid}:{n}`（幂等 upsert 免先删） |
| `title` VARCHAR(200) | | `entry_id` BIGINT | `uk(entry_id, chunk_index)` |
| `category` VARCHAR(50) | 个税/预算/储蓄/信用/… | `chunk_index` INT | |
| `tags` VARCHAR(255) | 逗号分隔，进 payload 供过滤 | `heading_path` VARCHAR(500) | 章节路径（引用展示用） |
| `content` MEDIUMTEXT | markdown 结构化正文 | `content` MEDIUMTEXT | 原文片段（引用/重建真源） |
| `source_ref` VARCHAR(500) | **引用依据**：文档名/章节/官方链接 | `content_hash` CHAR(64) | sha256，NFKC+空白折叠后计算（RAG 文档口径） |
| `effective_date` / `expire_date` DATE NULL | 时效过滤 | `char_count` INT | |
| `content_hash` CHAR(64) | uk，防重/免重复 embed | `embedding_model` / `embedding_dim` | **版本审计**：检索时模型不一致直接跳过（防混算，faq_retriever 已有同款守卫） |
| `status` TINYINT | 1 生效 0 下线 | `status` TINYINT | 0 待索引 / 1 已索引 / 2 失败 |
| `version` INT | 每次 PUT +1（**版本字段**） | created_at/updated_at | |
| `chunk_count` / `index_status` / `index_error` | 索引状态可观测 | | |
| `created_by` / `updated_by` BIGINT | **审计字段**（管理员 ID） | | |

**向量库 payload 字段**（Chroma metadata / Qdrant payload）：`chunk_id, doc_type("kb"|"faq"), doc_id, entry_id, category, title, chunk_index, heading_path, version, status:"active", embedding_model, embedding_dim, updated_at`。正文不进向量库（回表取），敏感字段不进 payload。

### 4.3 `kb_index_task`（outbox，P0）✅ **已实现**（DDL §3 + `crud/kb.py` + `tasks/rag_sync.py`）

沿用仓库 RAG 文档 §4.4 DDL 原文：`op(upsert/delete) / target_type / target_id / status(0待处理1处理中2完成3失败) / retry_count / next_retry_at / last_error / created_at / updated_at`，`idx(status, next_retry_at)`。

### 4.4 `faq` 表加列 ✅ **不需要执行**（P1 双写已改为「不落 chunk 表」实现）

`updated_at BIGINT / content_hash / index_status / index_error`（RAG 文档 §4.4 第 1 条）原计划用于 faq 迁入新向量后端。实际落地时改为：faq 表本身就是真源，双写**不落 `kb_chunk`**，切分结果只存在向量库中（`faq:{id}:{n}`），重建按 `faq.id` 重跑。因此无需加列、无需维护 hash，`scripts/migrate_profile_rag.sql` §4 保持不执行。代价是 FAQ 每次改动全量重嵌——FAQ 条数少、改动低频，可接受。

---

## 五、业务流程

### 5.1 画像生成：触发 / 频率 / 失败重试

**资格判定与触发（P0）**

```
tasks/profile.py  APScheduler cron 03:30 Asia/Shanghai（可选依赖，未装只 warning）
  1. 候选集：有 records 且（无 status=1 画像 或 画像 updated_at 距今 ≥30 天）的用户
     —— 单条 EXISTS/LEFT JOIN 查询，上限 PROFILE_BATCH_PER_RUN=50 人/轮
  2. 逐人：① 资格检查（连续 30 天口径，C2）→ 不满足跳过（不写行）
           ② INSERT status=0 行（uk(user_id,version) 冲突=他人在生成，跳过）
           ③ 区间聚合（get_range_*）→ stats_snapshot（全系统计算）
           ④ 规则引擎定称号（下表，确定性，与 LLM 无关）
           ⑤ LLM 生成描述：analyze 模型 temperature=0 + with_structured_output
             （模式复用 ai/analyze_chain；prompt_version 记录；数字只允许引自 snapshot）
           ⑥ sanitize → 落库 status=1，旧行置 3
  3. 任何一步失败：status=2，retry_count+1，next_retry_at = 10min → 1h → 6h（3 次后置死，
     /api/admin/profiles 可见 + 日志 error）；每轮重试的失败行也进候选
```

**✅ 触发方式三通道已实现**：① 每日定时 `tasks/profile.py` 03:30 cron（主）；② 用户手动 `POST /profile/refresh`（限 1 次/天、资格不足直接拒）；③ 懒触发提示——`GET /profile` 发现"有资格但无画像"时返回 `eligible:true` 并由前端引导手动刷新（不自动在请求路径里跑 LLM，避免把 3 秒 LLM 延迟塞进 GET）。

**称号规则引擎（确定性，`title_rule_version=1`，顺序取首个命中）**

| 序 | 条件（基于 stats_snapshot） | title_code / label |
|---|---|---|
| 1 | `savings_rate ≥ 30%` | `saver` / 储蓄小能手 |
| 2 | top1 份额 ≥ 45% 且分类命中映射 | 餐饮→`foodie`/吃喝大户；交通→`commuter`/通勤达人；居住→`homie`/居家当家；娱乐→`funseeker`/快乐体验官；教育→`learner`/充电达人；医疗→`wellness`/健康管家；宠物→`petlover`/铲屎官大户；未映射分类→`focused`/{分类名}达人 |
| 3 | top1 份额 ≥ 35% | `keen_{cat}` / {分类名}爱好者 |
| 4 | top3 集中度 ≥ 75% | `focused` / {top1 分类名}主导型 |
| 5 | `savings_rate < 0` 且 income>0 | `rebalancer` / 收支平衡练习生（中性措辞，风险信息放 `risk_level=高`，不进称号） |
| 6 | 兜底 | `balanced` / 均衡记账人 |

修饰规则：`recorded_days ≤ 60` 时 label 前加"新晋"；同一 stats 恒产出同一称号；禁止 LLM 参与选称号。

**✅ 已实现**：`services/profile.py::decide_title`（`TITLE_RULE_VERSION=1`），规则表 6 序 + rookie 前置 + 新晋修饰全部落地，24 例金集单测锁死；风险与亮点另有确定性规则（`decide_risk` / `build_highlights`）。

**✅ 画像进对话已实现（P0）**：`get_cached_profile_block`（进程内 TTL 10min、容量 1000，命中零 DB 查询）；注入块 ≤7 行（称号 + 统计窗口 + 收支/结余率 + Top3 + 风险 +「与财务数据块冲突以后者为准」约束）；`PROFILE_INJECT_ENABLED` 默认 false。**每条消息新增成本 = 0 次 DB、0 次 LLM**（缓存未命中时一次索引点查，单测已验证）。

### 5.2 财务知识 RAG：入库 → 回答全流程

**入库（写侧，P0）✅ 已实现**（`rag/ingest.py` + `crud/kb.py` + `tasks/rag_sync.py`：写后即同步 + outbox 退避重试；对账脚本 `scripts/rag_reconcile.py`）

```
管理员 PUT/POST kb_entry
  1. MySQL 提交（content_hash 判变；version+1）
  2. 写 kb_index_task(op=upsert)（事务内，无网络调用）
  3. tasks/rag_sync.py 每 30s 领取（status 翻转防并发重复领取）：
     切分 → 批量 embed → 向量库 upsert → chunk.status=1 → task.status=2
  切分：结构优先（markdown 标题/段落）→ 句子（。！？；）→ 硬切；
        CHUNK_SIZE=500 字 / OVERLAP=80 / MIN=50 / 每条目上限 500 chunk
  Embedding：复用 get_embeddings() 单例；批 32；L2 归一化；维度守卫
        （返回条数/维度不符整批拒绝——faq_retriever 同款显式拒绝，不静默截断）
  失败：retry_count+1 指数退避，5 次置 3；entry.index_status=2 + index_error 可见
  下线/删除：status=0 立即生效（读路径回表过滤）→ outbox 异步删向量 → 对账兜底
```

**回答（读侧，P0）✅ 已实现**（`rag/retriever.py`：闸门 → 向量/关键词降级 → 阈值 → 回表校验 → 同条目去重 → `[n]` 引用块 / 显式空结果兜底块）

```
用户消息
 1. 规则闸门 _needs_knowledge() 扩展：保留疑问句规则，主题词表从 FAQ 扩到财务知识
   （个税/利率/通胀/预算方法/复利/信用卡…），_KB_EXCLUDE 继续拦数据型问句 → 未命中零成本
 2. desensitize → query 向量（LRU 缓存 256，key 含 model+collection）
 3. 向量检索 top 12（filter status=active），原始余弦 ≥ RAG_KB_SIMILARITY_THRESHOLD(0.45 起步，评测调)
 4. 回表校验：kb_entry 状态=1 且未过期 → 剔除幽灵条目；同 entry 多 chunk 取最高分去重 → top 3
 5. 命中：注入块逐条编号 [1][2][3]（标题+heading_path+正文片段），
    块内指令：结论以条目为准、回答末尾标注「来源：[1] xxx」、条目未覆盖就明说不知道；
    sources[]（3.3 结构）随响应/done 事件透出
 6. 闸门命中但检索为空：注入显式空结果块（"知识库未覆盖该问题"）→
    模型按既有"宁可说不知道"约束输出兜底话术，而不是自由发挥
 7. 向量库超时/Embedding 失败：降级 2-gram 关键词补齐（复用现有实现）→ 仍无 → 第 6 步兜底
```

**与 FAQ 的关系**：faq 表继续作为"产品问答"知识源存在（✅ 已实现：两路来源都进 `sources[]`，以 `sourceType` 区分）；✅ **faq 双写 + 切读均已上线**（`RAG_FAQ_DUAL_WRITE_ENABLED` / `RAG_FAQ_READ_ENABLED`）：管理员增删改 FAQ 后入队 `target_type=faq` 任务，读路径走向量库 `doc_type=faq`；向量故障**或 memory 回滚场景下的空结果**自动回落 `faq_retriever` 内存索引；`RAG_FAQ_SHADOW_ENABLED` 可在验证期打开做命中集合对比。`RAG_BACKEND=memory` 仍是一键回滚开关。

---

## 六、推荐技术选型

| 层 | 选型 | 理由（均为仓库已有文档/代码的延续） | 优先级 |
|---|---|---|---|
| 向量库 | **Chroma PersistentClient**（`RAG_BACKEND=chroma`），`VectorStore` Protocol 抽象 | 单进程部署（C5）零新增服务；解决"重启即丢索引"现状痛点；`docs/RAG向量数据库接入方案.md` §3.3 已论证；**硬约束：不许 `--workers`，多实例必须切 Qdrant** | ✅ 协议 + 适配器 + 切读全部完成；chroma 压测达标（10k p95=29.42ms，§10.3） |
| 向量库(规模后手) | Qdrant（原生 async、payload index、alias 蓝绿） | 多 worker/多实例时唯一解，适配器协议已预留；⏳ 未实现（工厂显式抛「P2 预留」） | P2 ⏳ |
| 兜底 | 进程内 memory 索引（现实现） | ✅ 已实现（`rag/store/memory_store.py`），`RAG_BACKEND=memory` 即整链回滚 | P0（保底）✅ |
| Embedding | OpenCSG `text-embedding-3-small`（1536 维，0.16 元/百万 token），走 `get_embeddings()` 单例（显式 timeout、SDK 重试=0、批 32、L2 归一化、`check_embedding_ctx_length=False`） | ✅ 已接入 + **已实测通过**（1536 维，批量 3→3，L2 范数 1.0，C4 解除） | P0 ✅ |
| 检索排序 | 余弦阈值过滤（原始余弦口径勿改回）+ 回表校验 + 同源去重；向量不足时 2-gram 关键词补齐 | ✅ 已实现（阈值过滤用原始余弦 + 回表校验 + 同源去重 + 2-gram 关键词降级） | P0 ✅ |
| 缓存 | query 向量 LRU（沿用 256）；画像进程内 TTL 10min；kb 块不缓存（闸门已挡重复） | ✅ 已实现（query 向量 LRU 256 + 画像 TTL 缓存；kb 块不缓存） | P0 ✅ |
| 降级链 | 向量库挂→keyword；Embedding 挂→keyword；画像 LLM 挂→规则模板描述；画像块失败→跳过该块；**对话主链路任何新依赖故障都不阻断回答** | ✅ 已实现（各降级路径均有单测：向量库挂 / Embedding 挂 / 画像 LLM 挂 / 空结果兜底） | P0 ✅ |
| 调度 | APScheduler（可选依赖模式复用 `tasks/purge.py`） | ✅ 已实现（`tasks/profile.py` 每日 cron + `tasks/rag_sync.py` 30s 轮询，均可选依赖） | P0 ✅ |
| 依赖文件 | `requirements-rag.txt` 单列（chromadb 锁补丁版本；**验证不升级 httpx<0.28**），适配器内部懒 import | ✅ `requirements-rag.txt` 已建；chromadb 1.5.9 已装（运行环境），`pip check` 无冲突；httpx 版本口径待决策（§11.4） | P0 ✅ |

---

## 七、实现步骤（4 周，单人熟悉项目口径）

> 依赖链：M1 → (M2 ∥ M3) → M4。M2/M3 无相互依赖可并行/换序。每周验收都含 `pytest -q` 全绿。

### M1（第 1 周）：对话编排重构 —— 先把地基打平（全 P0）

| 任务 | 依赖 | 验收 |
|---|---|---|
| 1. `services/ai_chat.py` 抽统一管线：`_run(db,user,body,emit)`，emit=collect/SSE 两实现；会话校验、组包顺序（先 history 后落库）、脱敏、错误分类、槽位生命周期只写一次 | — | 流式/非流式行为与现状逐字节等价（SSE 事件序列、错误码、消息顺序）；`routers/ai.py` 流式段删除，路由 ≤300 行 |
| 2. `ContextAssembler`：四块有序注册 + 各块独立 try/降级文本；`_build_system_prompt` 模块别名保留（测试桩兼容） | 任务 1 | 既有 chat 相关测试不改断言即通过 |
| 3. `crud/statistics.py` 加 `get_range_summary/get_range_category_stats` | — | 与月度版本对拍：任取整月区间结果一致 |
| 4. DDL 脚本 `scripts/migrate_profile_rag.sql`（画像 + kb 三表 + faq 加列注释预留） | — | 空跑通过；回滚说明成文 |

**M1 实施状态：✅ 4/4 任务完成**（流转字节等价、回归全绿）。唯一未达标项：路由行数 532（目标 ≤300；2026-11-19 复核已增至 **657 行**，随语音、画像、知识库端点增长），原因与建议见 §10.2 D1。

### M2（第 2 周）：财务画像上线（P0 主体 + P1 触发）

| 任务 | 依赖 | 验收 |
|---|---|---|
| 1. `models/profile.py` + `crud/profile.py`（单飞锁、归档、重试字段） | M1-4 | 并发 refresh 仅一行 status=0 |
| 2. 资格判定（连续 30 天）+ 区间聚合 + stats_snapshot | M1-3 | 构造 8 类合成用户，snapshot 字段与手算一致（金额字符串化） |
| 3. 称号规则引擎 v1 + 金集单测 | 任务 2 | 同输入恒同输出；规则表 6 序全覆盖 |
| 4. `ai/profile_chain.py`（结构化输出描述 + 失败模板兜底 + sanitize + `KIND_PROFILE` 观测） | 任务 2 | LLM 挂 → `description_source=0` 仍出画像 |
| 5. `tasks/profile.py` 调度 + 手动 refresh 接口 + 限流 | 任务 1-4 | 30 天合成数据过凌晨任务 → 画像生成；3 次失败置死可观测 |
| 6. `GET /profile`、注入块 + `PROFILE_INJECT_ENABLED` 灰度 | 任务 5 | 对话问"我的消费习惯"能引用称号与数字；关开关零注入 |

**M2 实施状态：✅ 6/6 任务完成**（快照对拍、规则金集、LLM 挂→模板兜底、调度/限流/缓存；合计 63 例画像测试）。

### M3（第 3 周）：财务知识 RAG（P0 链路 + P1 运维面）

| 任务 | 依赖 | 验收 |
|---|---|---|
| 1. `rag/` 包：types/store 协议/memory 适配/chroma 适配/splitter/embedding | M1-4 | store 契约参数化测试；chroma 冒烟（embedding_function=None 锁版本验证） |
| 2. ingest + outbox + `tasks/rag_sync.py`；kb_entry/chunk CRUD 路由（管理端信封） | 任务 1 | 录入→30s 内可检索；PUT 后旧 chunk 消失、无幽灵；对账脚本 `scripts/rag_reconcile.py` missing=0 |
| 3. `rag/retriever` 接入 ContextAssembler：闸门扩展、阈值、回表、去重、[n] 引用、sources 增量字段 | 任务 2 | 命中→回答带「来源：[1]」且 done 事件 sources 正确；无命中→兜底话术；停 Chroma→`mode=keyword` 等价降级、对话不 5xx |
| 4. 评测：`tests/eval` 扩 kb 套件（20-30 条：同义改写/专有名词/负例） | 任务 3 | hit@1、负例误召回出数；阈值 0.35/0.45/0.55 曲线选定 |
| 5. `faq` 双写新后端（P1）、`/faq/search` 加 `backend`（P2 前置） | 任务 1 | `RAG_BACKEND=memory` 下旧 FAQ 测试全绿 |

**M3 实施状态：✅ 5/5 任务完成** —— 任务 1–4 ✅（`rag/` 包、入库/outbox/对账、检索接入、kb 评测集就绪）；**任务 5 的 faq 双写 ✅**（`RAG_FAQ_DUAL_WRITE_ENABLED` 默认关，`target_type=faq` + `doc_type=faq` 隔离；`backend` 字段已在 M4 补齐）。**切读 ✅ 已完成**（影子对比 hit@1 19/20 与内存一致后开启 `RAG_FAQ_READ_ENABLED`，失败自动回落内存索引；见 §11.3-7）。

### M4（第 4 周）：打磨、演练与上线（P1/P2 收尾）

| 任务 | 验收 |
|---|---|
| 1. 画像懒触发提示 + `GET /profile/history` + 管理员画像端点（P1/P2） | 接口契约测试 |
| 2. `/api/health` 加 rag/profile 段；outbox 积压/失败告警日志（P1） | 拔线演练：停 Chroma 30s 内降级、恢复后补偿 |
| 3. 压测：10k chunk 检索 p95<150ms（不含 Embedding）；20 并发 /faq/search；对话 TTFT 对比重构前无回退（P1） | 数据成文进 docs |
| 4. 文档：`docs/后端接口文档.md` 增画像/KB 章节 + 本方案落地差异记录（P1） | 契约可查 |
| 5. 灰度开关全量开：`KB_INJECT_ENABLED`、`PROFILE_INJECT_ENABLED`、`RAG_BACKEND=chroma`（P1） | 回滚开关演练各一次 |

**M4 实施状态：✅ 4/5 完成 + 1 项部分完成** —— 任务 1 ✅（history / 管理端端点 / 懒触发由 `eligibility` 承载）、任务 2 ✅（health 段 + **outbox 积压/失败阈值告警日志**，`RAG_OUTBOX_PENDING_ALERT` / `RAG_OUTBOX_FAILED_ALERT`，相同计数 10 分钟节流）、任务 3 🟡（memory + **chroma 10k p95=29.42ms** 基准 ✅ 见 §10.3；**20 并发 / TTFT 对比 ⏳ 待真实 LLM 预算**）、任务 4 ✅（接口文档第 13 章 + §十 落地记录）、任务 5 ✅（本地已按 §九 顺序开启，生产部署时重复一次）。

---

## 八、风险与测试

| # | 风险 | 缓解（设计内） | 测试方案 |
|---|---|---|---|
| R1 | **数据隐私**：画像数字/知识片段上云 LLM；日志泄 PII | 画像块只含聚合数（无明细）；描述落库前 `sanitize`；query/embed 前沿用 `desensitize`；kb 入库 PII 扫描（手机号/银行卡/身份证/邮箱）命中告警 | 单测：注入块不含 records 明文字段；脱敏单测沿用+新增画像描述用例；管理端越权 403/404 用例；日志断言无原文（影子/评测只记 hash） |
| R2 | **画像误判**：数据少/异常月导致称号离谱 | 称号纯规则可复现+版本化；`recorded_days` 门槛与"数据尚少"态；风险与称号分离（中性措辞表）；30 天自动刷新纠偏 | 规则金集单测（8 类合成用户）；边界用例：全月 0 支出、income=0、单笔巨额；上线后用 `/feedback` 通道收集画像差评（P2 关联 message_id） |
| R3 | **RAG 幻觉**：编造知识/编来源 | 数字只认财务块；知识块"以条目为准+未覆盖就说不知道"指令；空结果显式空块；来源 [n] 与 sources 对账 | 评测集负例（确保"不清楚"而非硬答）；回答后校验器（P1）：正文引用的 [n] 必须存在于 sources，缺失记 observability；人工抽检 20 条 |
| R4 | **向量库不可用** | 降级 keyword（mode 显式）；outbox 补偿；`RAG_BACKEND=memory` 一键回滚；对话主链路零阻断 | 故障演练（停容器/断网）：30s 内降级、恢复后对账 missing=0；契约测试断言降级路径返回结构 |
| R5 | **性能回退**：每条消息多一次检索/一次画像查询 | 闸门拦非知识问句（零 Embedding）；LRU 命中免重复 embed；画像 TTL 缓存零 DB；向量检索本地 <150ms；SSE 首字节前重试预算沿用 | TTFT A/B（重构前后同脚本）；10k chunk p95 基准；`ai/observability` 新增 rag/profile 延迟打点对比 |
| R6 | **成本失控**：Embedding/LLM 计费 | 闸门+LRU+限流（既有三件套）；kb 每条目 chunk 上限、批 32、rebuild single-flight+60s 冷却（沿用）；画像 ≤1 次 LLM/人/30 天、≤50 人/轮 | 429 模拟：指数退避不放大（现有 `with_retry` 测试模式复用）；一轮画像任务的 LLM 调用计数断言 |
| R7 | **迁移回归**：重构破坏现有功能 | M1 逐字节等价目标；legacy 路径与测试全保留；四个环境变量开关可独立回滚 | 现有全部测试不动断言通过为硬门槛；SSE 事件序列快照测试；契约测试（`test_results_carry_contract_fields` 等）禁改 |
| R8 | **DDL 漂移**（无 Alembic） | 单一脚本 + 发布清单 + 启动时表/列存在性检查（缺列只 warning 不 crash） | 空库/旧库两环境各跑一遍升级+回滚说明 |

**落地状态（2026-11-05 补齐后）**：
- ✅ 已实现且有测试：R1（画像/描述/query 脱敏 + **kb 入库 PII 扫描**：命中类型记 warning、写接口返回 `piiWarnings`，不改写正文）、R2（称号规则金集 + 边界用例）、R3（空结果显式兜底块 + **回答后 `[n]` 引用校验器**：缺失编号记 warning，计数进 `/api/admin/kb/stats.citations`）、R4（降级链 + 回表校验 + 对账脚本）、R5（memory 基准数据、闸门/LRU/画像缓存）、R6（维度守卫、chunk 上限、single-flight 沿用）、R7（既有测试不动断言全通过）、R8（单一脚本 + 回滚说明 + **启动时表/列巡检**：缺表缺列只 warning 不阻断）；
- ✅ 已在本地验证：R4 故障演练（注入 store 异常 → keyword 降级 → 恢复 vector → 对账 0，发现并修复 2 个隐性 bug）、R5 chroma 10k 基准（p95=29.42ms）；
- ⏳ 需真实 LLM 预算才能验证：R5 20 并发 `/faq/search`、TTFT A/B 对比。

---

## 九、灰度开关汇总

| 开关 | 默认 | 作用 | 回滚效果 |
|---|---|---|---|
| `PROFILE_JOB_ENABLED` | false | 每日画像生成任务 | 关闭即停生成，既有画像照常展示 |
| `PROFILE_INJECT_ENABLED` | false | 对话注入画像块 | 关闭即回到纯财务数据块对话 |
| `KB_INJECT_ENABLED` | false | 对话注入知识块 | 关闭即回到 FAQ 注入现状 |
| `RAG_BACKEND` | memory | 向量后端选择 | `memory` 一键回到现行内存索引，测试全绿 |

**落地状态**：四个开关**均已实现**（`config/settings.py`），默认全部关闭 / 回落 memory ✅（开与关两条路径都有单测覆盖）；✅ **本地已按顺序全量开启（2026-11-05）**，`.env` 中 `KB_INJECT_ENABLED` / `PROFILE_JOB_ENABLED` / `PROFILE_INJECT_ENABLED` 为 true、`RAG_BACKEND=chroma`；生产部署时按 §10.4 重复一次，每个开关可独立回滚。

### 一句话原则

**对外零契约变化、对内先收敛再生长**：M1 把两条对话路径合成一条并立起"块注册表"，画像与知识 RAG 都以"可独立开关、可独立降级的注入块"接入——向量库挂了、LLM 挂了、开关关了，用户看到的仍是和今天一样能用的对话。

---

## 十、落地记录与差异说明（2026-11-05 更新）

> 本节记录实现与本文设计稿的差异、实测数据与遗留项，供后续维护者对照。
> 回归基线：**823 passed, 1 skipped**（重构前 684 passed；本轮补齐 +27 例）。
> 正文各章节的 ✅/🟡/⏳ 标注与本节的差异表（D1–D9）、上线前置清单（§10.4）互相印证。

### 10.1 各里程碑落地情况

| 里程碑 | 状态 | 关键交付 |
|---|---|---|
| M1 对话编排重构 | 完成 | `services/ai_chat.py` 统一管线（流式编排自路由迁入）+ `CONTEXT_BLOCKS` 块注册表；`crud/statistics.get_range_*`；`scripts/migrate_profile_rag.sql` |
| M2 财务画像 | 完成 | 画像表模型/CRUD/服务/每日调度/规则引擎（称号 v1）/LLM 描述链/`GET /profile` + `POST /profile/refresh` + 对话注入块 |
| M3 财务知识 RAG | 完成 | `rag/` 包（store 协议 + memory/chroma 适配 + splitter + embedding + ingest + retriever）、kb 三表 + 管理端 7 端点、outbox 同步与对账脚本 |
| M4 收尾 | 完成（部分受阻） | `GET /profile/history`、管理端画像列表/强制重建、`/api/health` 观测段、`/faq/search` backend 字段、`/faq/rebuild scope=all`、`scripts/rag_bench.py`、接口文档第 13 章 |

### 10.2 与设计稿的差异

| # | 设计稿 | 实际落地 | 原因 |
|---|---|---|---|
| D1 | M1 验收「`routers/ai.py` ≤300 行」 | 实际 **532 行**（644 → 532；2026-11-19 复核为 **657 行**） | 剩余大头是语音段（其校验函数被 `tests/test_voice_stt.py` 以 `ai_router.*` 直接引用）与记账端点契约注释，均在 M1 边界之外（方案 §1.2「语音链路不动」）。建议并入后续清理或接受新基线 |
| D2 | 流式测试桩点保持 `routers.ai.*` | 改为 `services/ai_chat.*`（6 处，断言未动） | 编排迁入 service 后调用点在 service，别名不可达；属迁移必然结果 |
| D3 | M3 任务 5「faq 双写新后端」 | **双写 + 切读均已做**（`RAG_FAQ_DUAL_WRITE_ENABLED` / `RAG_FAQ_READ_ENABLED`，均已开启） | 双写实现不依赖 faq 加列：faq 表即真源，向量按 `faq:{id}:{n}` 存向量库、不落 `kb_chunk`。切读经影子对比（hit@1 19/20 与内存一致）后开启，失败自动回落内存 |
| D4 | C4 实测 Embedding 维度 | **✅ 已实测：1536 维**（改用 OpenCSG `text-embedding-3-small` 并回填 `.env`） | 原 key 余额不足的阻塞已通过换供应商解除；`scripts/rag_probe_dim.py` 与三处维度守卫保留 |
| D5 | 检索 p95 < 150ms（1 万 chunk，chroma 本地） | **✅ 达标：chroma 10k chunk p95=29.42ms**（chromadb 1.5.9；memory 1k p95≈135ms 数据保留作对照） | 验收线通过，见 §10.3 |
| D6 | M4「对话 TTFT 对比」 | **🟡 已记录当前基线**：TTFT 6.7/17.4/21.5s（上游网关主导，本地组包 p50=2.7ms） | 重构前旧代码无历史部署，A/B 不可补做；结论「TTFT 由上游主导」已成立（§10.3） |
| D7 | M4「灰度开关全量开」 | **✅ 本地已全量开启**（三开关 + `RAG_BACKEND=chroma`；生产发布时按同清单重复） | 开关演练曾以单测覆盖；本地真实链路验证见 §11.3-5 |
| D8 | 画像「懒触发」 | 由 `GET /profile` 的 `eligibility.earliestEligibleDate` 承载（不自动在请求内跑 LLM） | 避免把秒级 LLM 延迟塞进 GET；刷新走手动端点或每日任务 |
| D9 | 管理端画像端点标 P2 | 已实现（含置死行解锁） | 置死失败行需要运维出口，否则用户永久无画像 |

### 10.3 实测数据（memory 后端，2026-11-05）

```
python scripts/rag_bench.py --n 1000 --queries 10
backend=memory dim=2048 chunks=1000 queries=10 top_k=12
入库：1000 chunk 用时 0.88s（1143 chunk/s，写路径）
检索延迟：p50=132.11ms p95=134.58ms max=134.58ms mean=132.20ms
→ O(N·dim) 外推：1 万 chunk ≈ 1.3s（生产必须切 chroma/HNSW）
```

chroma 后端（2026-11-05 晚，chromadb 1.5.9，独立临时 collection，不污染 kb_chunks_v1）：

```
python scripts/rag_bench.py --backend chroma --n 10000 --queries 100
backend=chroma dim=1536 chunks=10000 queries=100 top_k=12
入库：10000 chunk 用时 15.95s（627 chunk/s）
检索延迟：p50=20.74ms p95=29.42ms max=37.33ms mean=21.58ms
→ 验收线 p95 < 150ms：达标
```

kb 检索评测（2026-11-05，`tests/eval/run_eval.py --suite kb`，语料 10 条 / 用例 20 例）：

| 阈值 | hit@1 | hit@3 | MRR | 负例误召回 |
|---|---|---|---|---|
| 0.35 | 100% | 100% | 100% | 100% |
| **0.45（采用）** | **100%** | **100%** | **100%** | **20%** |
| 0.55 | 53.3% | 53.3% | 53.3% | 0% |

→ 0.45 是拐点：命中率不降，负例误召回从 100% 降到 20%；0.55 会把一半正例挡掉。`RAG_SCORE_THRESHOLD` 维持 0.45。
FAQ 评测同口径：hit@1/3 = 100%、负例误召回 25%（8 条种子数据，供对照）。

并发与 TTFT（2026-11-05，`fast_backend` 环境）：

- **20 并发 `/faq/search`**（同 query，先预热 query 向量缓存）：全部 HTTP 200，
  p50=33.58ms、p95=42.00ms、max=42.00ms，20 个结果集完全一致；
- **流式对话 TTFT**（`glm-4.5-flash` / OpenCSG 网关，3 次）：6.7s / 17.4s / 21.5s（中位 17.4s）；
  同期本地组包（DB + 画像块 + FAQ 闸门）p50=2.7ms、max=38.7ms；
- 结论：TTFT 由上游网关主导，管线自身开销可忽略；重构前 A/B 因旧代码未部署无法对比，
  此处记录当前基线。若 UX 对首字敏感，优先换模型/网关，而不是改编排代码。

**faq 切读影子对比**（8 条真实 FAQ，20 条评测 query）：向量读路径 hit@1 = 19/20，
与内存索引完全一致；top3 命中集合重叠 33。唯一误召回「帮我记一笔打车费30元」
两路相同，属既有规则闸门问题，不是切读引入。

### 10.4 上线前置清单（2026-11-05 本地全部执行完毕；生产发布按同清单复核）

1. ~~真实库执行 `scripts/migrate_profile_rag.sql` §1~§3~~ **✅ 已完成（2026-11-05，四表 + 索引核验通过）**；
2. ~~`python scripts/rag_probe_dim.py` 实测维度 → 回填 `RAG_EMBEDDING_DIM`~~ **✅ 已完成（2026-11-05，1536 维）**；
3. ~~`pip install -r requirements-rag.txt` → `pip check` → `RAG_BACKEND=chroma` → chroma 冒烟与 `rag_bench.py` 验收~~ **✅ 已完成（chromadb 1.5.9，10k p95=29.42ms；`pip check` 通过，httpx 实为 0.28.1，见 §11.4）**；
4. ~~`python tests/eval/run_eval.py --suite kb` 出 hit@1 / 负例误召回基线（语料 10 条 + 用例 20 例已备）；按曲线选定 `RAG_SCORE_THRESHOLD`~~ **✅ 已完成（0.45 为拐点：hit@1=100%、负例误召回 20%；见 §10.3）**；
5. ~~faq 切读~~ **✅ 已完成（2026-11-05）**：双写 + 切读开关均已开启，8 条 FAQ 全量入向量库，影子对比 hit@1 19/20 与内存一致；DDL §4 已确认**无需执行**（双写不落 `kb_chunk`）；
6. ~~灰度开关按 §九 顺序开启~~ **✅ 已完成（本地 .env；APScheduler 3.11.3 已装，三 job running）**，每个开关独立回滚。

---

## 十一、遗留项补齐记录（2026-11-05）

> 以 §十 的 ⏳/🟡 清单为输入，本轮先补齐了代码项（11.1/11.2），随后执行环境项并做了故障演练（11.3）；
> 演练又发现 2 个隐性缺陷，已修复并补回归测试。仍剩 2 项需真实 LLM 预算/排期，列在 11.3 末尾。

### 11.1 本轮完成

| # | 原状态 | 交付物 | 关键行为 |
|---|---|---|---|
| 1 | §3.2 `search-test` ⏳ | `routers/kb.py::search_test` + `services/kb.py::search_test` | 绕闸门检索；返回 `gate` 解释「线上为什么不召回」；检索故障按 `mode=keyword/empty` 降级，不 5xx |
| 2 | R1 kb 入库 PII 扫描 ⏳ | `ai/security.py::scan_pii` + `services/kb.py::_pii_warnings` | 命中只告警（日志记类型、不记原文），写接口增量返回 `piiWarnings`；**不改写正文、不阻断录入** |
| 3 | R3 `[n]` 引用校验器 ⏳ | `rag/retriever.py::validate_citations` + `services/ai_chat._check_citations` | 非流式/流式回答落库前校验；不存在的编号记 warning，计数进 `/api/admin/kb/stats.citations`；**不改写回答** |
| 4 | R8 启动列存在性检查 ⏳ | `utils/schema_check.py` + `main.py` lifespan | 只读巡检画像/kb 四表；缺表缺列一条 warning 列出清单，数据库不可达则跳过，均不阻断启动 |
| 5 | M4-2 outbox 积压告警 ⏳ | `tasks/rag_sync.py::check_backlog` | `pending ≥ RAG_OUTBOX_PENDING_ALERT` 或 `failed ≥ RAG_OUTBOX_FAILED_ALERT` 记 warning；相同计数 10 分钟节流 |
| 6 | D3 faq 双写 ⏳ | `rag/ingest.sync_faq` + `services/admin._sync_faq_vector` + `RAG_FAQ_DUAL_WRITE_ENABLED` | `target_type=faq` 走独立分支；向量 ID `faq:{id}:{n}`、`doc_type=faq`；kb 检索固定 `doc_type=kb` 隔离；对账脚本排除 faq 向量 |
| 7 | §1.1 P-4 / §1.3 删除清单 | `crud/ai.py` / `ai/faq_retriever.py` / `tests/test_faq_retriever.py` | 删死注释、去正则重复项、移除 `build_knowledge_block` 兼容包装（测试迁到 `*_with_sources`） |
| 8 | §4.2「检索时模型不一致直接跳过」**实际未实现** | `rag/retriever.py::_warn_model_mismatch` | 向量命中后按 payload `embedding_model` 过滤旧模型向量（缺失该字段的旧数据按当前模型放行），只告警一次；避免换模型后跨语义空间硬算分数 |
| 9 | §六「三处维度守卫（启动/写入/查询）」中的**启动**一环**实际缺失** | `main.py` lifespan | 启动时调 `store.ensure(RAG_EMBEDDING_DIM)`：维度不一致/后端依赖缺失只 warning，检索路径继续降级关键词，不阻断启动 |
| 10 | 故障演练发现的隐性 bug：向量库抛**原生异常**（非 `VectorStoreError`）时检索直接中断 | `rag/retriever.py::_vector_search` | 捕获范围放宽到 `Exception`，任何存储故障都降级关键词；否则 chroma/sqlite 的连接/文件错误会跳过降级 |
| 11 | 故障演练发现的隐性 bug：关键词降级调用 `list_active_chunks_for_keyword` **漏传 db** | `rag/retriever.py::_keyword_search` | 补 `db` 参数并透传——此前该路径必然 `TypeError`，被上层 try 吞掉，等于「向量库挂了就完全没有召回」 |

### 11.2 本轮设计偏差

| # | 原设计 | 实际落地 | 原因 |
|---|---|---|---|
| E1 | faq 双写前先执行 `faq` 加列（DDL §4） | **不加列、不落 `kb_chunk`** | faq 表本身即真源，向量纯派生；不加列就没有 DDL 前置，双写可独立开关 |
| E2 | `where` 单条件 `status=active` | kb 检索改为 `status=active + doc_type=kb` | faq 与 kb 共用 collection，不加类型过滤会挤占候选位；Chroma 多键需显式 `$and`，已在适配器内翻译 |
| E3 | 引用校验「缺失记 observability」 | 记日志 + 进程内计数（stats 透出） | 复用 `ai_observability` 会把非 LLM 事件混进 token 报表；独立计数更直观 |

### 11.3 环境项执行结果（2026-11-05 晚）

| # | 项 | 状态 / 结果 |
|---|---|---|
| 1 | 建表 | ✅ 真实库已执行 §1~§3：四表齐全，`uk_profile_user_version` / `uk_kb_entry_hash` / `uk_kb_chunk_pos` / `idx_kb_task_pick` 等索引均存在 |
| 2 | C4 Embedding 维度实测 | ✅ 已解除：改用 OpenCSG `text-embedding-3-small`，实测 **1536** 维，`.env` 已回填；批量 3 条同维度 |
| 3 | chroma 压测 | ✅ chromadb 1.5.9；10k chunk / 100 查询：**p95=29.42ms、p50=20.74ms、写入 627 chunk/s**，达标（<150ms）；`pip check` 无冲突 |
| 4 | R4 故障演练 | ✅ 本地演练：注入 store 原生异常 → `mode=keyword` 且召回 1 条；恢复后 `mode=vector`；对账 `missing=0 / orphan=0`。演练发现并修复 2 个隐性 bug（§11.1 #10/#11） |
| 5 | 灰度开关 | ✅ `.env` 已开 `KB_INJECT_ENABLED` / `PROFILE_JOB_ENABLED` / `PROFILE_INJECT_ENABLED` + `RAG_BACKEND=chroma`；补装 APScheduler 3.11.3，purge / profile / rag_sync 三个 job 均 running；`/api/health` 返回 `rag.ok=true` |
| 6 | 20 并发 `/faq/search` + TTFT | ✅ 20 并发全部 200、p95=42.00ms；流式 TTFT 基线 6.7/17.4/21.5s（上游网关主导，本地组包 p50=2.7ms）。重构前 A/B 无历史部署，记录当前基线（见 §10.3） |
| 7 | faq 切读 | ✅ 已实现并开启：`RAG_FAQ_DUAL_WRITE_ENABLED` + `RAG_FAQ_READ_ENABLED`；8 条 FAQ 全量入向量库；影子对比 hit@1 19/20 与内存一致，top3 重叠 33 |

### 11.4 已知不一致（待决策）

| 项 | 现状 | 影响 / 建议 |
|---|---|---|
| httpx 版本 | 环境实际 **0.28.1**；`requirements.txt` 写 `httpx<0.28`（约束理由基于 fastapi 0.109 / starlette 0.35） | 实际 fastapi 0.138 + starlette 1.3.1，818 例全绿、`pip check` 无冲突，说明约束已过期。建议二选一：① 更新 requirements 注释与上限，按 fastapi 版本说明；② 统一降到 0.27.2（chromadb 要求 `httpx>=0.27`，兼容） |

### 11.5 新增配置项

| 配置 | 默认 | 说明 |
|---|---|---|
| `RAG_OUTBOX_PENDING_ALERT` | 100 | outbox 待处理数告警阈值 |
| `RAG_OUTBOX_FAILED_ALERT` | 1 | outbox 失败数告警阈值（重试耗尽即告警） |
| `RAG_FAQ_DUAL_WRITE_ENABLED` | false | faq 双写开关（本地已开） |
| `RAG_FAQ_READ_ENABLED` | false | faq 切读开关；失败自动回落内存索引（本地已开） |
| `RAG_FAQ_SHADOW_ENABLED` | false | 切读影子对比，只记日志不影响返回（验证期用） |
