# ledger-agent

AI 记账系统：LLM 通过工具调用完成记账、查询与预算，涉及金额变动的写操作一律人工确认。
FastAPI + React + uni-app 全栈。

「记账系统 → Agent 系统」的落地成果：单 Agent 编排器 + 确定性工具层。LLM 只做两件事——
把自然语言分类到固定意图、把参数抽取到严格 Schema；所有用户查询、权限校验、账本写入
均由服务端确定性代码完成。账本事实只来自工具返回值，回答必须通过数字白名单校验，不编造金额。

## 核心能力

| 模块 | 能力 | 主要端点 |
|---|---|---|
| Agent 记账 | 自然语言 → 解析条目 → 分类 → 入账；预览/确认分离 | `POST /api/agent/run`（SSE） |
| 人工确认边界 | ≤200 且高置信自动入账；200~2000、大额>2000、低置信、批量>3、回溯日期一律确认 | `POST /api/agent/confirm`（结果回放，重复点击不重算） |
| 撤销 | 删除 7 天内、修改 5 分钟内回滚 | `POST /api/agent/undo` |
| 查询/分析 | 月度汇总、分类占比、模型洞察，数字白名单校验 | 同上意图路由 |
| 预算 | 月度总预算 + 分类预算；超预算预警扫描 | `POST /api/agent/run`（意图）或 `/api/budgets` |
| 语音转写 | 语音记账（Whisper，OpenAI 兼容网关可替换） | `POST /api/ai/voice/transcribe` |
| 财务知识问答 | FAQ 内存索引 + RAG 向量检索（memory/chroma 两种后端） | `GET /api/ai/faq/search`、`POST /api/ai/chat` |
| 用户画像 | 连续记账达标后服务端统计 + LLM 画像，对话注入灰度 | `GET /api/ai/profile` |
| 管理助手 | 管理员对话式批量管理：邮件/封禁/解封/用户查询，任务化执行 + 审计 | `/api/admin/assistant/*` |
| 会员与充值 | 套餐价格服务端唯一源；模拟支付与 HMAC 回调；配额分级（免费/会员） | `/api/recharge/*`、`/api/membership/*` |
| 家庭账本 | 邀请制共享账本（默认关闭，迁移后开启） | `/api/ledger/*` |

## 技术栈

- 后端：Python ≥3.10、FastAPI、SQLAlchemy 2.0 (asyncio)、aiomysql、bcrypt + PyJWT、APScheduler
- AI：langchain-openai（对话/分析/Embedding），OpenAI 兼容网关可替换；语音走 Whisper provider
- 测试：pytest（httpx TestClient），进程内限流内存实现，RAG 测试强制 memory 后端
- Web：React 18 + Vite + Ant Design
- App：uni-app（一套代码覆盖 H5 / 微信小程序 / Android）

## 项目结构

```
backend/
├── main.py               # FastAPI 入口：CORS、单 worker 守卫、任务装配
├── config/settings.py    # 全部环境变量与启动安全校验（JWT_SECRET 必填）
├── agent/                # Agent 编排：意图路由、槽位、策略、确认令牌、执行器
├── admin_agent/          # 管理助手：工具集、预览/确认、邮件任务执行
├── ai/                   # 对话链、分析链、画像、OTR 脱敏与注入防护、语音转写
├── rag/                  # 切分、Embedding、检索、outbox 同步任务
├── crud/ services/       # 数据访问与业务服务层
├── routers/              # HTTP 端点（AI、Agent、账本、预算、会员、充值、管理…）
├── models/ schemas/      # ORM 模型与请求/响应校验
├── tasks/                # 定时任务：软删清理、画像刷新、RAG 同步、预算预警
├── scripts/              # 数据库迁移与运维脚本
└── tests/                # 单测 + 集成测试
personal-ledger-frontend/ # React Web（已接入 Agent 链路）
personal-ledger-uniapp/   # uni-app 三端（ai-chat 页默认走 Agent，?legacy=1 回退旧链路）
sql/                      # 建库脚本（init_mysql.sql + 增量迁移）
docs/                     # 转型方案、接口文档、设计说明
```

## 快速开始

### 1) 环境

Python ≥3.10、MySQL ≥8.0、Node.js ≥18。

### 2) 数据库

```bash
mysql -u root -p < sql/init_mysql.sql
mysql -u root -p bookkeeping_fastapi < backend/scripts/migrate_agent.sql
```

### 3) 配置

```bash
cd backend
cp .env.example .env   # 必填 JWT_SECRET（≥32 位随机）；AI 能力需填 ZHIPU_API_KEY
```

未配置 API Key 时服务可启动，仅 AI/Agent 对话类功能不可用。开发环境可设
`JWT_SECRET_INSECURE_OK=1` 跳过密钥强度校验（生产禁止）。

### 4) 启动后端与前端

```bash
# 终端 1
cd backend
uvicorn main:app --reload --port 8000

# 终端 2
cd personal-ledger-frontend
npm install
npm run dev
```

- 接口文档：`http://localhost:8000/docs`；健康检查：`GET /api/health`
- Web 端：`http://localhost:5173`，登录后进入 AI 记账助手页面
- uni-app 真机调试：`src/api/config.js` 中 `192.168.x.x` 改成本机局域网 IP，见 `personal-ledger-uniapp/微信小程序开发接入与适配手册.md`

### 同时启动

后端 8080 端口默认（Dockerfile 与 `APP_PORT` 一致）；本地开发用 8000，二者不冲突。

## Agent 链路

```
用户消息 ──► /api/agent/run (SSE)
   ├─ run          会话与 run_id
   ├─ intent       意图（bookkeeping/query/amend/delete/chitchat…）
   ├─ tool         工具调用与结果摘要
   ├─ confirm      写操作需人工确认（金额/目标/影响预览）
   ├─ content      流式回答（数字白名单校验）
   └─ done / error
```

撤销不走 SSE：`POST /api/agent/undo` 由前端的「撤销」按钮单独触发。SSE 事件契约见 `backend/agent/schemas.py`；旧对话链路仍在 `POST /api/ai/chat`，两套并存。

**人工确认边界**

- 自动入账：金额 ≤ 200 且高置信；确认：200~2000、大额 > 2000（二次确认）、批量 > 3、低置信、回溯日期；
- 修改/删除历史记录：一律确认；预算下调低于本月已花：确认；查询/分析：自动；
- 写操作只走模板化计划（LLM 不自选工具）；确认令牌原子消费、可回放。

## 安全设计要点

- JWT 带 jti（同秒登录可区分、吊销前提）；bcrypt `$2a$` 兼容旧数据；
- 用户输入上云前本地脱敏（手机号/卡号/身份证/邮箱 → 占位符）+ 提示词注入过滤，落库存原文；
- 密钥强度启动校验：JWT_SECRET 缺失/过短/仓库默认值直接拒绝启动；
- 充值价格服务端唯一，客户端只传套餐 ID；回调 HMAC 验签，密钥未配置时从 JWT_SECRET 派生；
- 配额/并发槽/限流为进程内状态，`WORKER_CONCURRENCY_LOCK=true` 时多 worker 拒绝启动。

## 测试与验证

```bash
cd backend
python -m pytest tests/test_agent_*.py -q   # Agent 专项（12 文件，70 项）
python -m pytest -q                          # 全量
```

全量基线：**1129 项收集，0 失败、1 跳过**（跳过项为无 API Key 环境下的 Embedding 用例）。
配置真实 `ZHIPU_API_KEY` 后该用例自动纳入执行。

## 文档

| 文档 | 内容 |
|---|---|
| `docs/记账系统Agent化转型方案.md` | Agent 化转型方案（P0/P1/P2 路线图） |
| `backend/docs/后端接口文档.md` | 全部 HTTP 端点契约与错误码 |
| `backend/docs/RAG向量数据库接入方案.md` | RAG 后端选型与接入流程 |
| `backend/docs/财务知识问答系统设计方案.md` | FAQ + 知识库问答设计 |
| `backend/docs/家庭共享账本设计说明.md` | 共享账本的数据模型与权限 |
| `personal-ledger-uniapp/微信小程序开发接入与适配手册.md` | AppID、合法域名、局域网调试 |

## 未完成（按方案 P1/P2）

- 长期记忆（`user_memory`）、微信订阅消息推送、家庭账本写权限细化；
- CSV 导入、评测 CI、Redis 多实例限流、Chroma 生产部署（当前默认 memory 后端）。
