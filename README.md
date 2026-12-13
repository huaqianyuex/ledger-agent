# 记账系统 Agent 化（P0）

本目录是「记账系统 → Agent 系统」转型 P0 的落地工作区。

## 边界

- 代码基线：`backend/`，复制自原项目扩展版后端（`fast_backend -fwature-expansion-version`），
  仅保留源码、路由、模型、服务与测试；**不含 `.env`、缓存、上传、数据目录**（避免密钥外泄）。
- `sql/` 由原项目复制，提供建库脚本。
- 后续任何改动只在本目录内进行，不修改路径之外的文件。

## 已落地的内容

| 层 | 内容 |
|---|---|
| 基础设施 | `config/settings.py` 新增 10 个 `AGENT_*` 阈值；`models/agent.py` 三张表（run/step/confirmation）；`scripts/migrate_agent.sql`；`crud/record.create_records_batch`（只 flush，批量原子写）；`ai/category_alias.resolve_with_candidates`（带候选分类解析，不破坏原函数） |
| Agent 核心 | 统一信封 `ToolResult`；`RunContext`（user_id/ledger_id 只由服务端注入）；工具注册表；策略引擎（大额/低置信/改删/预算下调）；槽位抽取（相对时间、金额、关键词）；规则 + LLM 意图路由；审计存储（脱敏 + 幂等）；确认令牌（原子消费、结果回放）；执行器（超时、异常映射、审计步）；回答组装（数字白名单） |
| 工具集 | 10 个 P0 工具：解析、分类解析、新增/修改/删除、查询、预算查询、预算设置、月度汇总、分类占比 |
| 编排器 | `agent/orchestrator.py`：意图 → 槽位 → 计划 → 工具 → 校验 → 人工确认 → 回执；写操作只走模板化计划 |
| HTTP | `POST /api/agent/run`（SSE 事件：run/intent/tool/confirm/content/done/error）；`POST /api/agent/confirm`（不重新调 LLM，重复点击回放结果） |
| 测试 | 8 个 Agent 测试文件（62 项），外加编排器端到端集成测试（自动入账、幂等回放、大额确认） |

## 人工确认边界

- 自动入账：金额 ≤200 且高置信；确认：200~2000、大额>2000（二次确认）、批量>3、低置信、回溯日期；
- 修改/删除历史记录：**一律确认**；预算下调到低于本月已花：**确认**；查询/分析：自动；
- 账本事实只来自工具返回值，回答必须通过数字白名单校验，不得编造金额。

## 启动

```bash
# 1) 环境：Python ≥3.10，MySQL ≥8.0，依赖见 backend/requirements.txt
cd backend
pip install -r requirements.txt

# 2) 数据库
mysql -u root -p < ../sql/init_mysql.sql
mysql -u root -p bookkeeping_fastapi < scripts/migrate_agent.sql

# 3) 配置
cp .env.example .env   # 填 JWT_SECRET 与 AGNES_API_KEY；不填 Key 则 AI/Agent 不可用

# 4) 启动
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

接口文档：`http://localhost:8000/docs`，健康检查 `GET /api/health`。

## 测试

```bash
cd backend
python -m pytest tests/test_agent_*.py -q          # Agent 专项（62 项）
python -m pytest -q                                 # 全量
```

全量基线：1116 项收集通过；按 `.env.example` 提供 API Key 占位后 **0 失败、1 跳过**。
注意：`ZHIPU_API_KEY/OPENAI_API_KEY/EMBEDDING_API_KEY` 未配置时，`test_llm_retry` 的
Embedding 用例会因缺少凭证失败——这是环境问题，不是代码回归。

## P1 增强（已落地）

- **撤销**：`agent_undo_tokens` 表；`ledger.restore_transaction` 工具；删除 7 天、修改 5 分钟内回滚；
  `POST /api/agent/undo`（HTTP）；审计时间线已脱敏、不暴露入参/结果明文。
- **分析/知识/画像**：`insight.explain`（服务端算 facts + 数字白名单）、`knowledge.search`
  （RAG→FAQ 带引用）、`profile.get`（快照 + stale 标记），`knowledge` 意图已接入编排器。
- **管理端审计**：`GET /api/admin/agent/runs`、`GET /api/admin/agent/runs/{run_id}/steps`（只读）。
- **账本列表**：`ledger.list_scopes`（个人 + 已加入家庭账本）。

## 前端

- `personal-ledger-frontend/`：React + Vite Web 端（已复制，`node_modules` 已安装）；
- `personal-ledger-uniapp/`：uni-app 三端（已复制）。`ai-chat` 页默认切到 Agent 链路：发送 → `/api/agent/run`（SSE）→ 流式回答；confirm 弹金额确认卡；修改/删除回执带「撤销」。URL 加 `?legacy=1` 可回退旧 `/api/ai` 链路；
- Web 的 `AiChat` 页已接入 Agent：发送 → `/api/agent/run`（SSE）→ 流式回答；
  大额/改删等会弹「确认写操作」卡片，确认后写入；修改/删除回执上出现「撤销」按钮，
  调 `/api/agent/undo`（删除 7 天 / 修改 5 分钟内）。

### 同时启动后端与 Web

```bash
# 终端 1
cd backend && uvicorn main:app --reload --port 8000

# 终端 2
cd personal-ledger-frontend && npm run dev
```

打开 `http://localhost:5173`，登录后进入 AI 记账助手页面。

## 未完成（按方案 P1/P2）

- 长期记忆（`user_memory`）、微信订阅消息推送、家庭账本写权限细化、
  CSV 导入、评测 CI、Redis 多实例。

## 前端

P0 尚未包含前端改造。现有前端（React Web + uni-app）可直接对接
`/api/agent/run` 与 `/api/agent/confirm` 两个端点，SSE 事件见
`agent/schemas.py` 与 `docs/记账系统Agent化转型方案.md` §7.3。