-- ============================================================================
-- AI 对话模块重构 M1：财务画像 + 财务知识 RAG 的数据表（方案 §四）
--
-- 适用：MySQL 8.0+（utf8mb4 / InnoDB）。项目无 Alembic，本脚本人工执行，
--       每次执行前先跑「前置检查」，执行完跑「验收查询」，回滚语句见文末。
--
-- 执行纪律（发布清单）：
--   1. 本脚本可重复执行（CREATE TABLE IF NOT EXISTS / 加列前先查列存在）；
--   2. 只加表加列、不改动既有列，旧代码在未部署新版本时不受影响；
--   3. §4 已确认**不需要执行**（faq 双写不落 kb_chunk，faq 表即真源），保留仅作参考；
--   4. 生产执行前备份：mysqldump <db> faq sessions messages > backup_$(date +%F).sql
--
-- 口径说明：
--   - 新表沿用 IdMixin/TimestampMixin 约定（BIGINT 自增主键 + DATETIME
--     server_default），**不**沿用 sessions/messages 的「业务字符串 ID +
--     BIGINT 毫秒时间戳」口径（那是旧 Express 契约，不扩散到新表）；
--   - 金额在 JSON 快照里一律存**字符串 Decimal**（项目「禁 float 存钱」
--     铁律延伸到 JSON），统计与展示由应用层转换；
--   - 记账数据统计口径（status=1 计入、type 0=支出/1=收入）见方案 §4.1，
--     代码实现在 crud/statistics.py::get_range_*（caliber_version=1）。
-- ============================================================================

-- ────────────────────────────────────────────────────────────────────────────
-- §0 前置检查（人工执行，确认环境符合预期后再继续）
-- ────────────────────────────────────────────────────────────────────────────
-- SELECT VERSION() AS mysql_version;                 -- 期望 8.0+
-- SELECT COUNT(*) FROM faq;                          -- 记录知识条目基线
-- SHOW TABLES LIKE 'user_financial_profile';         -- 期望为空（重复执行保护）
-- SHOW TABLES LIKE 'kb_entry';

-- ────────────────────────────────────────────────────────────────────────────
-- §1 用户财务画像表（方案 §4.1，P0）
--
-- 读路径：生效画像 = status=1 且 user_id 匹配，按 id DESC 取 1 条。
-- 单飞锁：生成中的行 status=0；uk(user_id, version) 兜住并发刷新的重复插入。
-- 失败重试：status=2 + retry_count / next_retry_at（10min→1h→6h，3 次置死），
--           不另建任务表——画像是每用户一行低频任务，行内字段足够。
-- 版本/审计：version 每次刷新 +1，旧版本置 status=3 归档保留；
--           title_rule_version / caliber_version / prompt_version 三口径独立
--           版本化，用于解释「为什么两次画像不一样」。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_financial_profile (
  id                  BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  user_id             BIGINT       NOT NULL COMMENT '归属用户',
  period_start        DATE         NOT NULL COMMENT '统计窗口起点（含）',
  period_end          DATE         NOT NULL COMMENT '统计窗口终点（含，=生成日）',
  recorded_days       INT          NOT NULL DEFAULT 0 COMMENT '窗口内记账自然日数',
  record_count        INT          NOT NULL DEFAULT 0 COMMENT '窗口内记录笔数（status=1）',
  stats_snapshot      JSON         NOT NULL COMMENT '系统计算快照：收支/结余率/Top分类（金额为字符串Decimal）',
  title_code          VARCHAR(32)  NOT NULL COMMENT '称号规则代码，如 foodie/saver/balanced',
  title_label         VARCHAR(32)  NOT NULL COMMENT '称号展示文案，如 吃喝大户',
  title_rule_version  INT          NOT NULL DEFAULT 1 COMMENT '称号规则版本',
  risk_level          VARCHAR(8)   NOT NULL DEFAULT '一般' COMMENT '低/一般/高',
  highlights          JSON         NULL COMMENT '亮点/风险事实条目（规则产出，LLM 不产数字）',
  description         VARCHAR(500) NULL COMMENT 'LLM 叙述（落库前已 sanitize）',
  description_source  TINYINT      NOT NULL DEFAULT 0 COMMENT '0=模板兜底 1=LLM 生成',
  model               VARCHAR(64)  NULL COMMENT '生成描述用的模型（审计）',
  generated_by        TINYINT      NOT NULL DEFAULT 0 COMMENT '0=定时 1=用户手动 2=管理员',
  status              TINYINT      NOT NULL DEFAULT 0 COMMENT '0生成中(单飞锁) 1生效 2失败 3已归档',
  retry_count         INT          NOT NULL DEFAULT 0 COMMENT '失败重试次数',
  next_retry_at       DATETIME     NULL COMMENT '下次重试时间（指数退避）',
  last_error          VARCHAR(255) NULL COMMENT '最近一次失败原因',
  caliber_version     INT          NOT NULL DEFAULT 1 COMMENT '统计口径版本（get_range_* 口径变更时 +1）',
  prompt_version      INT          NOT NULL DEFAULT 1 COMMENT '生成 prompt 版本',
  version             INT          NOT NULL DEFAULT 1 COMMENT '画像版本，每次刷新 +1',
  created_at          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at          DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                                   ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_profile_user_version (user_id, version),
  KEY idx_profile_user_status (user_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='用户财务画像（AI 对话模块 M1）';

-- ────────────────────────────────────────────────────────────────────────────
-- §2 财务知识条目 + 切分表（方案 §4.2，P0）
--
-- MySQL 是唯一真源，向量库是派生索引（可从 §2 全量重建）。
-- kb_chunk.id 即向量 ID，确定性生成 entry:{entry_id}:{n}，upsert 天然幂等。
-- 不建跨表外键：向量 ID 面向向量库，按应用层 + 对账脚本保证一致。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS kb_entry (
  id            BIGINT        NOT NULL AUTO_INCREMENT COMMENT '主键',
  title         VARCHAR(200)  NOT NULL COMMENT '条目标题',
  category      VARCHAR(50)   NOT NULL DEFAULT '综合' COMMENT '分类：个税/预算/储蓄/信用/综合…',
  tags          VARCHAR(255)  NULL COMMENT '逗号分隔标签（进向量 payload 供过滤）',
  content       MEDIUMTEXT    NOT NULL COMMENT 'markdown 结构化正文（切分真源）',
  source_ref    VARCHAR(500)  NULL COMMENT '引用依据：文档名/章节/官方链接',
  effective_date DATE         NULL COMMENT '生效日期（时效过滤，NULL=不限）',
  expire_date   DATE          NULL COMMENT '失效日期（时效过滤，NULL=不过期）',
  content_hash  CHAR(64)      NOT NULL COMMENT 'sha256(NFKC+空白折叠后正文)，防重/免重复 embed',
  status        TINYINT       NOT NULL DEFAULT 1 COMMENT '1生效 0下线（下线立即从读路径消失）',
  version       INT           NOT NULL DEFAULT 1 COMMENT '版本，每次 PUT +1（审计）',
  chunk_count   INT           NOT NULL DEFAULT 0 COMMENT '切分出的 chunk 数',
  index_status  TINYINT       NOT NULL DEFAULT 0 COMMENT '0待索引 1已索引 2失败',
  index_error   VARCHAR(255)  NULL COMMENT '最近一次索引失败原因',
  created_by    BIGINT        NOT NULL COMMENT '创建管理员（审计）',
  updated_by    BIGINT        NULL COMMENT '最后修改管理员（审计）',
  created_at    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
                             ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_kb_entry_hash (content_hash),
  KEY idx_kb_entry_status (status, category),
  KEY idx_kb_entry_index_status (index_status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='财务知识条目（RAG 真源）';

CREATE TABLE IF NOT EXISTS kb_chunk (
  id              VARCHAR(160) NOT NULL COMMENT '即向量 ID：entry:{entry_id}:{n}',
  entry_id        BIGINT       NOT NULL COMMENT '所属知识条目',
  chunk_index     INT          NOT NULL DEFAULT 0 COMMENT '条目内序号（0 起）',
  heading_path    VARCHAR(500) NULL COMMENT '章节路径（引用展示用）',
  content         MEDIUMTEXT   NOT NULL COMMENT '原文片段（引用/重建真源）',
  content_hash    CHAR(64)     NOT NULL COMMENT 'sha256，NFKC+空白折叠后计算',
  char_count      INT          NOT NULL DEFAULT 0 COMMENT '片段字符数',
  embedding_model VARCHAR(64)  NOT NULL COMMENT '向量化模型（检索时与 query 模型比对，不一致跳过）',
  embedding_dim   INT          NOT NULL DEFAULT 0 COMMENT '向量维度（防混算守卫）',
  status          TINYINT      NOT NULL DEFAULT 0 COMMENT '0待索引 1已索引 2失败',
  created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                               ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_kb_chunk_pos (entry_id, chunk_index),
  KEY idx_kb_chunk_status (status),
  KEY idx_kb_chunk_entry (entry_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='财务知识切分片段（MySQL 侧真源，向量库的重建依据）';

-- ────────────────────────────────────────────────────────────────────────────
-- §3 向量索引任务 outbox（方案 §4.3，P0）
--
-- 写库先提交、再同步向量：业务写 MySQL 成功即返回，索引失败进本表重试
-- （30s 轮询、指数退避、5 次置死），最终一致由「回表校验 + 对账脚本」兜底。
--
-- 租约（整改 S2，2026-11-19）：status=1 表示「已被某进程领取」。领取时把
-- next_retry_at 改写为「领取时刻 + RAG_SYNC_LEASE_SECONDS」作为租约到期时间，
-- 超过它仍是 1 即判定持有进程已崩溃，由 crud.kb.reclaim_stale_claims 放回
-- status=0 重新入队。因此 next_retry_at 的语义是：
--   * status=0 → 本任务最早可被领取的时刻
--   * status=1 → 本次领取的租约到期时刻
-- 无需新增列（仍是 BIGINT 毫秒），存量表可直接沿用。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS kb_index_task (
  id            BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  op            VARCHAR(16)  NOT NULL COMMENT 'upsert/delete/reindex',
  target_type   VARCHAR(16)  NOT NULL COMMENT 'kb_entry/faq（faq 双写）',
  target_id     VARCHAR(64)  NOT NULL COMMENT '目标 ID',
  status        TINYINT      NOT NULL DEFAULT 0 COMMENT '0待处理 1处理中 2完成 3失败',
  retry_count   INT          NOT NULL DEFAULT 0 COMMENT '重试次数（5 次置死）',
  next_retry_at BIGINT       NOT NULL DEFAULT 0 COMMENT '下次重试毫秒时间戳（任务表随 AI 族口径）',
  last_error    VARCHAR(500) NULL COMMENT '最近一次失败原因',
  created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                             ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  KEY idx_kb_task_pick (status, next_retry_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='向量索引 outbox 任务（失败重试与对账依据）';

-- ────────────────────────────────────────────────────────────────────────────
-- §4 【已确认不需要执行】faq 表加列（方案 §4.4）
--
-- faq 双写已改为「不落 kb_chunk」实现：faq 表本身即真源，向量按 faq:{id}:{n}
-- 直接写向量库，重建按 faq.id 重跑。因此不需要 content_hash/index_status 列。
-- 本段仅保留作历史方案参考，**不要执行**。
-- ────────────────────────────────────────────────────────────────────────────
-- SELECT COUNT(*) FROM information_schema.COLUMNS
--  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'faq' AND COLUMN_NAME = 'content_hash';
--
-- ALTER TABLE faq
--   ADD COLUMN updated_at   BIGINT       NOT NULL DEFAULT 0 COMMENT '毫秒时间戳（随 AI 族口径）',
--   ADD COLUMN content_hash CHAR(64)     NULL COMMENT 'sha256(question|answer|category)',
--   ADD COLUMN index_status TINYINT      NOT NULL DEFAULT 0 COMMENT '0待索引 1已索引 2失败',
--   ADD COLUMN index_error  VARCHAR(255) NULL COMMENT '最近一次索引失败原因',
--   ADD KEY idx_faq_index_status (index_status);
--
-- -- 存量回填（应用停机窗口内执行，或用脚本按行刷新触发）：
-- -- UPDATE faq SET updated_at = CAST(UNIX_TIMESTAMP(NOW(3)) * 1000 AS UNSIGNED);

-- ────────────────────────────────────────────────────────────────────────────
-- §5 验收查询（执行后人工核对）
-- ────────────────────────────────────────────────────────────────────────────
-- SHOW CREATE TABLE user_financial_profile\G   -- 确认 uk_profile_user_version 存在
-- SHOW CREATE TABLE kb_entry\G                 -- 确认 uk_kb_entry_hash 存在
-- SHOW CREATE TABLE kb_chunk\G                 -- 确认 uk_kb_chunk_pos 存在
-- SHOW CREATE TABLE kb_index_task\G            -- 确认 idx_kb_task_pick 存在
-- SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES
--  WHERE TABLE_SCHEMA = DATABASE()
--    AND TABLE_NAME IN ('user_financial_profile','kb_entry','kb_chunk','kb_index_task');

-- ────────────────────────────────────────────────────────────────────────────
-- §6 回滚（仅在需要回退整个 M1/M2/M3 数据层时执行；表内无生产数据前可用）
-- ────────────────────────────────────────────────────────────────────────────
-- DROP TABLE IF EXISTS kb_index_task;
-- DROP TABLE IF EXISTS kb_chunk;            -- 先删派生表
-- DROP TABLE IF EXISTS kb_entry;
-- DROP TABLE IF EXISTS user_financial_profile;
-- §4 的 faq 加列回滚：ALTER TABLE faq DROP INDEX idx_faq_index_status;
--                     ALTER TABLE faq DROP COLUMN index_error;
--                     ALTER TABLE faq DROP COLUMN index_status;
--                     ALTER TABLE faq DROP COLUMN content_hash;
--                     ALTER TABLE faq DROP COLUMN updated_at;
