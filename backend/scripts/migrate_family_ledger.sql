-- ============================================================================
-- 家庭共享账本增量迁移（MySQL 8.0+）
-- 文件：scripts/migrate_family_ledger.sql
-- 执行前必须备份；本脚本可重复执行，通过 information_schema 检查后再 DDL。
-- 个人账本兼容：所有新增 ledger_id 默认 NULL，存量数据无需回填。
-- ============================================================================

SET NAMES utf8mb4;

DELIMITER $$

DROP PROCEDURE IF EXISTS sp_family_add_column$$
CREATE PROCEDURE sp_family_add_column(IN p_table VARCHAR(64), IN p_column VARCHAR(64), IN p_def TEXT)
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.COLUMNS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table AND COLUMN_NAME = p_column
  ) THEN
    SET @ddl = CONCAT('ALTER TABLE `', p_table, '` ADD COLUMN `', p_column, '` ', p_def);
    PREPARE stmt FROM @ddl;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
  END IF;
END$$

DROP PROCEDURE IF EXISTS sp_family_drop_fk$$
CREATE PROCEDURE sp_family_drop_fk(IN p_table VARCHAR(64), IN p_fk VARCHAR(64))
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table
      AND CONSTRAINT_NAME = p_fk AND CONSTRAINT_TYPE = 'FOREIGN KEY'
  ) THEN
    SET @ddl = CONCAT('ALTER TABLE `', p_table, '` DROP FOREIGN KEY `', p_fk, '`');
    PREPARE stmt FROM @ddl;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
  END IF;
END$$

DROP PROCEDURE IF EXISTS sp_family_add_fk$$
CREATE PROCEDURE sp_family_add_fk(IN p_table VARCHAR(64), IN p_fk VARCHAR(64), IN p_def TEXT)
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table AND CONSTRAINT_NAME = p_fk
  ) THEN
    SET @ddl = CONCAT('ALTER TABLE `', p_table, '` ADD CONSTRAINT `', p_fk, '` ', p_def);
    PREPARE stmt FROM @ddl;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
  END IF;
END$$

DROP PROCEDURE IF EXISTS sp_family_drop_index$$
CREATE PROCEDURE sp_family_drop_index(IN p_table VARCHAR(64), IN p_index VARCHAR(64))
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table AND INDEX_NAME = p_index
  ) THEN
    SET @ddl = CONCAT('ALTER TABLE `', p_table, '` DROP INDEX `', p_index, '`');
    PREPARE stmt FROM @ddl;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
  END IF;
END$$

DROP PROCEDURE IF EXISTS sp_family_add_index$$
CREATE PROCEDURE sp_family_add_index(IN p_table VARCHAR(64), IN p_index VARCHAR(64), IN p_def TEXT)
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.STATISTICS
    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = p_table AND INDEX_NAME = p_index
  ) THEN
    SET @ddl = CONCAT('ALTER TABLE `', p_table, '` ADD INDEX `', p_index, '` ', p_def);
    PREPARE stmt FROM @ddl;
    EXECUTE stmt;
    DEALLOCATE PREPARE stmt;
  END IF;
END$$

DELIMITER ;

-- §1 家庭账本主表
CREATE TABLE IF NOT EXISTS ledgers (
  id                BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  name              VARCHAR(50)  NOT NULL COMMENT '家庭账本名称',
  owner_id          BIGINT       NOT NULL COMMENT '当前 Owner',
  status            TINYINT      NOT NULL DEFAULT 1 COMMENT '1生效 0已解散',
  created_by        BIGINT       NULL COMMENT '创建人；删号后置 NULL',
  create_request_id VARCHAR(64)  NULL COMMENT '创建幂等键',
  created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  updated_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_ledger_create_request (created_by, create_request_id),
  KEY idx_ledger_owner_status (owner_id, status),
  CONSTRAINT fk_ledger_owner FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE RESTRICT,
  CONSTRAINT fk_ledger_creator FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='家庭账本主表';

-- §2 成员关系
CREATE TABLE IF NOT EXISTS ledger_members (
  id        BIGINT   NOT NULL AUTO_INCREMENT COMMENT '主键',
  ledger_id BIGINT   NOT NULL COMMENT '家庭账本 ID',
  user_id   BIGINT   NOT NULL COMMENT '成员用户 ID',
  role      TINYINT  NOT NULL DEFAULT 3 COMMENT '1 Owner 2管理员 3成员',
  status    TINYINT  NOT NULL DEFAULT 1 COMMENT '1有效 0已退出/移除',
  joined_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '加入时间',
  left_at   DATETIME NULL COMMENT '退出时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_ledger_member (ledger_id, user_id),
  KEY idx_ledger_member_user_status (user_id, status),
  CONSTRAINT fk_ledger_member_ledger FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE CASCADE,
  CONSTRAINT fk_ledger_member_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='家庭成员关系表';

-- §3 邀请码与审批
CREATE TABLE IF NOT EXISTS ledger_invites (
  id          BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  ledger_id   BIGINT       NOT NULL COMMENT '目标家庭账本',
  code_hash   CHAR(64)     NOT NULL COMMENT '邀请码 SHA-256',
  code_prefix VARCHAR(8)   NOT NULL COMMENT '邀请码展示前缀',
  created_by  BIGINT       NULL COMMENT '邀请发起人',
  expires_at  DATETIME     NOT NULL COMMENT '过期时间',
  status      TINYINT      NOT NULL DEFAULT 0 COMMENT '0有效 1待审批 2已使用 3撤销 4过期 5拒绝',
  used_by     BIGINT       NULL COMMENT '提交申请的用户',
  approved_by BIGINT       NULL COMMENT '审批人',
  approved_at DATETIME     NULL COMMENT '审批时间',
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  PRIMARY KEY (id),
  UNIQUE KEY uk_ledger_invite_code (code_hash),
  KEY idx_ledger_invite_pending (ledger_id, status, expires_at),
  CONSTRAINT fk_ledger_invite_ledger FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE CASCADE,
  CONSTRAINT fk_ledger_invite_creator FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
  CONSTRAINT fk_ledger_invite_user FOREIGN KEY (used_by) REFERENCES users(id) ON DELETE SET NULL,
  CONSTRAINT fk_ledger_invite_approver FOREIGN KEY (approved_by) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='家庭邀请码与审批记录';

-- §4 审计日志
CREATE TABLE IF NOT EXISTS ledger_audit_logs (
  id          BIGINT       NOT NULL AUTO_INCREMENT COMMENT '主键',
  ledger_id   BIGINT       NOT NULL COMMENT '家庭账本 ID',
  actor_id    BIGINT       NULL COMMENT '操作人；删号后置 NULL',
  action      VARCHAR(40)  NOT NULL COMMENT '操作动作',
  target_type VARCHAR(20)  NULL COMMENT '操作对象类型',
  target_id   BIGINT       NULL COMMENT '操作对象 ID',
  detail      JSON         NULL COMMENT '结构化详情',
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '操作时间',
  PRIMARY KEY (id),
  KEY idx_ledger_audit_ledger_time (ledger_id, created_at),
  CONSTRAINT fk_ledger_audit_ledger FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE CASCADE,
  CONSTRAINT fk_ledger_audit_actor FOREIGN KEY (actor_id) REFERENCES users(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='家庭账本审计日志';

-- §5 records：增加账本维度，共享记录不随创建人级联删除
CALL sp_family_add_column('records', 'ledger_id', "BIGINT NULL COMMENT '家庭账本 ID；NULL=个人账本' AFTER user_id");
CALL sp_family_add_column('records', 'copied_from_record_id', "BIGINT NULL COMMENT '自动复制的来源个人账单 ID' AFTER ledger_id");
CALL sp_family_add_column('records', 'creator_name_snapshot', "VARCHAR(50) NULL COMMENT '创建人昵称/用户名快照' AFTER copied_from_record_id");
ALTER TABLE records MODIFY COLUMN user_id BIGINT NULL DEFAULT NULL COMMENT '创建人 ID；个人账本必填，家庭创建人删号后置 NULL';
CALL sp_family_drop_fk('records', 'fk_records_user');
CALL sp_family_add_fk('records', 'fk_records_user', 'FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL');
CALL sp_family_add_fk('records', 'fk_records_ledger', 'FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE RESTRICT');
CALL sp_family_add_fk('records', 'fk_records_copied_from', 'FOREIGN KEY (copied_from_record_id) REFERENCES records(id) ON DELETE SET NULL');
CALL sp_family_add_index('records', 'idx_records_ledger_status_date', '(ledger_id, status, date)');
CALL sp_family_add_index('records', 'idx_records_ledger_user_status_date', '(ledger_id, user_id, status, date)');

-- §6 categories：系统/个人/家庭分类共用表，通过 ledger_id 区分作用域
CALL sp_family_add_column('categories', 'ledger_id', "BIGINT NULL COMMENT '家庭账本 ID；NULL=系统预设或个人分类' AFTER user_id");
CALL sp_family_add_column('categories', 'creator_name_snapshot', "VARCHAR(50) NULL COMMENT '创建人昵称/用户名快照' AFTER ledger_id");
CALL sp_family_drop_fk('categories', 'fk_categories_user');
CALL sp_family_add_fk('categories', 'fk_categories_user', 'FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL');
CALL sp_family_add_fk('categories', 'fk_categories_ledger', 'FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE RESTRICT');
CALL sp_family_add_index('categories', 'idx_categories_ledger_type_status', '(ledger_id, type, status)');

-- §7 budgets：个人预算仍按 user_id 唯一，家庭预算按 ledger_id 唯一
CALL sp_family_add_column('budgets', 'ledger_id', "BIGINT NULL COMMENT '家庭账本 ID；NULL=个人账本' AFTER user_id");
CALL sp_family_add_column('budgets', 'creator_name_snapshot', "VARCHAR(50) NULL COMMENT '创建人昵称/用户名快照' AFTER ledger_id");
ALTER TABLE budgets MODIFY COLUMN user_id BIGINT NULL DEFAULT NULL COMMENT '创建人 ID；个人账本必填，家庭创建人删号后置 NULL';
CALL sp_family_drop_fk('budgets', 'fk_budgets_user');
CALL sp_family_add_fk('budgets', 'fk_budgets_user', 'FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL');
CALL sp_family_add_fk('budgets', 'fk_budgets_ledger', 'FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE RESTRICT');
CALL sp_family_add_index('budgets', 'uk_budget_ledger_period', '(ledger_id, year, month)');
CALL sp_family_add_index('budgets', 'idx_budget_ledger_status', '(ledger_id, status)');

-- §8 budget_alert_logs：家庭预警按成员分别生成，已读状态独立
CALL sp_family_add_column('budget_alert_logs', 'ledger_id', "BIGINT NULL COMMENT '家庭账本 ID；NULL=个人预算' AFTER user_id");
CALL sp_family_add_fk('budget_alert_logs', 'fk_budget_alert_ledger', 'FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE RESTRICT');
CALL sp_family_drop_index('budget_alert_logs', 'uk_alert_dedup');
CALL sp_family_add_index('budget_alert_logs', 'uk_alert_dedup', '(budget_id, item_id, alert_level, user_id)');
CALL sp_family_add_index('budget_alert_logs', 'idx_alert_ledger_user', '(ledger_id, user_id, read_status)');

-- §9 ai_bookkeeping_logs：标记 AI 记账目标账本，弱幂等在应用层加入账本作用域
CALL sp_family_add_column('ai_bookkeeping_logs', 'ledger_id', "BIGINT NULL COMMENT '记账目标家庭账本；NULL=个人账本' AFTER user_id");
CALL sp_family_add_fk('ai_bookkeeping_logs', 'fk_abk_ledger', 'FOREIGN KEY (ledger_id) REFERENCES ledgers(id) ON DELETE RESTRICT');
CALL sp_family_add_index('ai_bookkeeping_logs', 'idx_abk_ledger', '(ledger_id, created_at)');

-- §10 清理辅助存储过程
DROP PROCEDURE IF EXISTS sp_family_add_column;
DROP PROCEDURE IF EXISTS sp_family_drop_fk;
DROP PROCEDURE IF EXISTS sp_family_add_fk;
DROP PROCEDURE IF EXISTS sp_family_drop_index;
DROP PROCEDURE IF EXISTS sp_family_add_index;

-- §11 验收查询
-- SHOW TABLES LIKE 'ledger%';
-- SHOW COLUMNS FROM records LIKE 'ledger_id';
-- SHOW COLUMNS FROM categories LIKE 'ledger_id';
-- SHOW COLUMNS FROM budgets LIKE 'ledger_id';
-- SHOW INDEX FROM budget_alert_logs WHERE Key_name='uk_alert_dedup';
-- SELECT COUNT(*) AS family_records FROM records WHERE ledger_id IS NOT NULL;
