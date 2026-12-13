-- ============================================================================
-- 预算管理模块数据表（P0：编制 / 执行跟踪 / 预警留痕）
--
-- 适用：MySQL 8.0+（utf8mb4 / InnoDB）。项目无 Alembic，本脚本人工执行，
--       每次执行前先跑「前置检查」，执行完跑「验收查询」，回滚语句见文末。
--
-- 执行纪律（对齐 migrate_profile_rag.sql）：
--   1. 本脚本可重复执行（CREATE TABLE IF NOT EXISTS）；
--   2. 只加表、不改动既有列，旧代码在未部署新版本时不受影响；
--   3. 生产执行前备份：mysqldump <db> > backup_$(date +%F).sql
--
-- 口径说明：
--   - 新表沿用 IdMixin/TimestampMixin 约定（BIGINT 自增主键 + DATETIME
--     server_default），与 user_financial_profile 等新表同套；
--   - 金额一律 DECIMAL(10,2)（项目「禁 float/double 存钱」铁律）；
--   - 软删：status 0=已删除 1=正常（与 records.status 同口径）。
--     ⚠️ 唯一键含软删行的占位问题不在库层解决（uk(user_id, year, month) /
--        uk(budget_id, category_id) 会挡住软删行重建），而是应用层 UPSERT：
--        「软删后重建」一律恢复原行（status=1 + 覆盖字段），见 crud/budget.py；
--   - 记账统计口径与画像/统计模块一致：records.status=1 计入、type 0=支出/1=收入
--     （实现在 crud/statistics.py::get_range_summary，caliber_version=1）；
--   - budget_alert_logs.item_id 用 0 表示「总额级预警」而非 NULL：MySQL 唯一索引
--     不约束 NULL，用 NULL 去重会失效（0 占位才能让 uk_dedup 生效）。
-- ============================================================================

-- ────────────────────────────────────────────────────────────────────────────
-- §0 前置检查（人工执行，确认环境符合预期后再继续）
-- ────────────────────────────────────────────────────────────────────────────
-- SELECT VERSION() AS mysql_version;                 -- 期望 8.0+
-- SHOW TABLES LIKE 'budgets';                        -- 期望为空（重复执行保护）
-- SHOW TABLES LIKE 'budget_items';

-- ────────────────────────────────────────────────────────────────────────────
-- §1 月度预算主表
--
-- 每用户每月一行（uk(user_id, year, month)），POST 语义为 UPSERT：
-- 已有生效行即更新，已有软删行即恢复，前端无需区分「新建/修改」。
-- total_amount=0 表示「仅分类预算、不设总额」，总额级进度/预警不参与计算。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS budgets (
  id           BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  user_id      BIGINT       NOT NULL COMMENT '归属用户',
  year         SMALLINT     NOT NULL COMMENT '预算年份',
  month        TINYINT      NOT NULL COMMENT '预算月份 1-12',
  total_amount DECIMAL(10,2) NOT NULL DEFAULT 0.00 COMMENT '月度总预算；0=仅分类预算',
  note         VARCHAR(200) NULL COMMENT '备注',
  status       TINYINT      NOT NULL DEFAULT 1 COMMENT '0已删除 1正常（软删）',
  created_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at   DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                            ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_budget_user_period (user_id, year, month),
  KEY idx_budget_user_status (user_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='月度预算主表';

-- ────────────────────────────────────────────────────────────────────────────
-- §2 分类预算明细表
--
-- 每预算每分类一行；保存时全量同步（新集合外的行置 status=0 软删，
-- 集合内的行恢复/更新），与主表同一事务提交。
-- category_id 外键 ondelete=RESTRICT：分类不可物理删（categories 本就只禁用
-- 不物理删），禁用分类的预算行保留、执行进度照常聚合。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS budget_items (
  id          BIGINT        NOT NULL AUTO_INCREMENT COMMENT '主键',
  budget_id   BIGINT        NOT NULL COMMENT '所属预算',
  category_id BIGINT        NOT NULL COMMENT '分类 ID（仅支出分类）',
  amount      DECIMAL(10,2) NOT NULL COMMENT '分类限额',
  status      TINYINT       NOT NULL DEFAULT 1 COMMENT '0已删除 1正常（软删）',
  created_at  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
                           ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_budget_item_pos (budget_id, category_id),
  KEY idx_budget_item_budget (budget_id, status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='分类预算明细表';

-- ────────────────────────────────────────────────────────────────────────────
-- §3 预警留痕表
--
-- 预警去重键 uk_dedup：同预算同对象同级别只留一条（重复扫描不刷屏）；
-- 级别升级（接近→超支）时 alert_level 不同，新级别自然插入新行。
-- P0 预警由查询接口实时现算（不落库），本表自 P1「每日扫描任务 + 预警中心」
-- 起写入；先建表是为了让 P1 上线时无需再次执行迁移。
-- ────────────────────────────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS budget_alert_logs (
  id            BIGINT        NOT NULL AUTO_INCREMENT COMMENT '主键',
  user_id       BIGINT        NOT NULL COMMENT '归属用户',
  budget_id     BIGINT        NOT NULL COMMENT '所属预算',
  item_id       BIGINT        NOT NULL DEFAULT 0 COMMENT '分类预算行 ID；0=总额级',
  alert_level   TINYINT       NOT NULL COMMENT '1接近超支(执行率>=80%) 2已超支(>=100%)',
  spent_amount  DECIMAL(10,2) NOT NULL DEFAULT 0.00 COMMENT '触发时已支出金额（快照）',
  budget_amount DECIMAL(10,2) NOT NULL DEFAULT 0.00 COMMENT '触发时限额（快照）',
  message       VARCHAR(200)  NOT NULL COMMENT '展示文案（不含账单备注，防 PII）',
  read_status   TINYINT       NOT NULL DEFAULT 0 COMMENT '0未读 1已读',
  created_at    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP
                             ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_alert_dedup (budget_id, item_id, alert_level),
  KEY idx_alert_user_read (user_id, read_status),
  KEY idx_alert_budget (budget_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='预算预警留痕表（P1 预警中心数据源）';

-- ────────────────────────────────────────────────────────────────────────────
-- §4 验收查询（执行后人工核对）
-- ────────────────────────────────────────────────────────────────────────────
-- SHOW CREATE TABLE budgets\G            -- 确认 uk_budget_user_period 存在
-- SHOW CREATE TABLE budget_items\G       -- 确认 uk_budget_item_pos 存在
-- SHOW CREATE TABLE budget_alert_logs\G  -- 确认 uk_alert_dedup 存在
-- SELECT TABLE_NAME, TABLE_ROWS FROM information_schema.TABLES
--  WHERE TABLE_SCHEMA = DATABASE()
--    AND TABLE_NAME IN ('budgets', 'budget_items', 'budget_alert_logs');

-- ────────────────────────────────────────────────────────────────────────────
-- §5 回滚（仅在需要回退整个预算模块数据层时执行；表内无生产数据前可用）
-- ────────────────────────────────────────────────────────────────────────────
-- DROP TABLE IF EXISTS budget_alert_logs;
-- DROP TABLE IF EXISTS budget_items;      -- 先删子表
-- DROP TABLE IF EXISTS budgets;
