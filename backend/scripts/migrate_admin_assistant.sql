-- 管理助手 AI 表结构 —— 可重复执行
-- 口径见 models/admin_assistant.py 与 .stepcode/plans/session-01a26e2d-*.md §3.3
-- 说明：审计表不建 users 外键；邮箱只存脱敏值/哈希；JSON 字段用于冻结参数与预览。

CREATE TABLE IF NOT EXISTS `admin_tasks` (
  `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键 ID',
  `task_id` VARCHAR(40) NOT NULL COMMENT '对外任务 ID：at_{ms}_{rand}',
  `admin_id` BIGINT NOT NULL COMMENT '发起管理员 ID（不建外键）',
  `admin_username` VARCHAR(50) NOT NULL COMMENT '发起人用户名快照',
  `action` VARCHAR(20) NOT NULL COMMENT 'email_send/user_ban/user_unban',
  `status` VARCHAR(20) NOT NULL DEFAULT 'draft' COMMENT '任务状态',
  `params_json` JSON NULL COMMENT '冻结参数',
  `content_snapshot` TEXT NULL COMMENT '冻结的邮件主题/正文模板',
  `preview_json` JSON NULL COMMENT '预览摘要（脱敏）',
  `preview_hash` CHAR(64) NULL COMMENT '预览哈希',
  `risk_level` VARCHAR(16) NOT NULL DEFAULT 'admin_low',
  `target_count` INT NOT NULL DEFAULT 0,
  `success_count` INT NOT NULL DEFAULT 0,
  `failed_count` INT NOT NULL DEFAULT 0,
  `skipped_count` INT NOT NULL DEFAULT 0,
  `cancelled_count` INT NOT NULL DEFAULT 0,
  `attempt` INT NOT NULL DEFAULT 0 COMMENT '任务级恢复/重试轮次',
  `lease_expires_at` DATETIME NULL COMMENT 'worker 租约到期',
  `next_retry_at` DATETIME NULL COMMENT '任务级退避重试时间',
  `idempotency_key` VARCHAR(64) NULL COMMENT '确认幂等键',
  `retry_of_task_id` VARCHAR(40) NULL COMMENT '重试/补偿来源任务',
  `error_code` VARCHAR(40) NULL,
  `error_message` VARCHAR(500) NULL,
  `confirmed_at` DATETIME NULL,
  `started_at` DATETIME NULL,
  `finished_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_admin_task_id` (`task_id`),
  UNIQUE KEY `uk_admin_task_idem` (`idempotency_key`),
  KEY `idx_admin_task_pick` (`status`, `next_retry_at`),
  KEY `idx_admin_task_admin_time` (`admin_id`, `created_at`),
  KEY `idx_admin_task_action_time` (`action`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理助手批量任务';

CREATE TABLE IF NOT EXISTS `admin_task_items` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `task_id` VARCHAR(40) NOT NULL,
  `user_id` BIGINT NOT NULL,
  `username_snapshot` VARCHAR(50) NULL,
  `recipient_masked` VARCHAR(120) NULL COMMENT '脱敏邮箱',
  `recipient_hash` VARCHAR(64) NULL COMMENT '邮箱哈希',
  `status` VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/success/failed/skipped/cancelled',
  `attempts` INT NOT NULL DEFAULT 0,
  `error_code` VARCHAR(40) NULL,
  `error_message` VARCHAR(500) NULL,
  `result_json` JSON NULL,
  `dedup_key` VARCHAR(160) NULL COMMENT '同日同模板同用户去重键',
  `processed_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_admin_item` (`task_id`, `user_id`),
  UNIQUE KEY `uk_admin_item_dedup` (`dedup_key`),
  KEY `idx_admin_item_task_status` (`task_id`, `status`),
  KEY `idx_admin_item_user_time` (`user_id`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理助手任务明细';

CREATE TABLE IF NOT EXISTS `admin_operation_logs` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `task_id` VARCHAR(40) NULL,
  `admin_id` BIGINT NULL COMMENT '系统动作为 NULL',
  `admin_username` VARCHAR(50) NULL,
  `action` VARCHAR(40) NOT NULL,
  `phase` VARCHAR(24) NOT NULL,
  `target_count` INT NOT NULL DEFAULT 0,
  `success_count` INT NOT NULL DEFAULT 0,
  `failed_count` INT NOT NULL DEFAULT 0,
  `skipped_count` INT NOT NULL DEFAULT 0,
  `detail_json` JSON NULL COMMENT '脱敏摘要',
  `ip` VARCHAR(64) NULL,
  `user_agent` VARCHAR(255) NULL,
  `request_id` VARCHAR(64) NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_admin_log_task` (`task_id`, `id`),
  KEY `idx_admin_log_admin_time` (`admin_id`, `created_at`),
  KEY `idx_admin_log_action_time` (`action`, `created_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理助手操作日志（append-only）';

CREATE TABLE IF NOT EXISTS `admin_email_templates` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `template_key` VARCHAR(64) NOT NULL,
  `name` VARCHAR(100) NOT NULL,
  `subject` VARCHAR(200) NOT NULL,
  `body` TEXT NOT NULL,
  `variables_json` JSON NULL,
  `is_system` TINYINT NOT NULL DEFAULT 0,
  `status` TINYINT NOT NULL DEFAULT 1 COMMENT '1启用 0停用',
  `version` INT NOT NULL DEFAULT 1,
  `created_by` BIGINT NULL,
  `updated_by` BIGINT NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_admin_template_key` (`template_key`),
  KEY `idx_admin_template_status` (`status`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理助手邮件模板';

INSERT IGNORE INTO `admin_email_templates`
  (`template_key`, `name`, `subject`, `body`, `variables_json`, `is_system`, `status`, `version`)
VALUES
  ('account_banned', '封禁通知', '你的账号已被封禁',
   '你好 {username}：\n\n你的账号因「{reason}」已被封禁，解封时间：{banUntil}。\n如有疑问，请联系{appName}管理员。\n\n—— {appName}',
   JSON_ARRAY('username', 'reason', 'banUntil', 'appName'), 1, 1, 1),
  ('account_unbanned', '解封通知', '你的账号已恢复使用',
   '你好 {username}：\n\n你的账号已解除封禁，可以重新登录{appName}。\n请遵守平台规则，避免再次被限制。\n\n—— {appName}',
   JSON_ARRAY('username', 'appName'), 1, 1, 1),
  ('membership_expiring', '会员到期提醒', '你的会员即将到期',
   '你好 {username}：\n\n你的会员将于 {membershipExpiresAt} 到期，剩余 {daysLeft} 天。\n如需继续使用会员权益，请及时续费。\n\n—— {appName}',
   JSON_ARRAY('username', 'membershipExpiresAt', 'daysLeft', 'appName'), 1, 1, 1);

CREATE TABLE IF NOT EXISTS `admin_permissions` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `admin_id` BIGINT NOT NULL,
  `permission_key` VARCHAR(64) NOT NULL,
  `granted_by` BIGINT NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_admin_permission` (`admin_id`, `permission_key`),
  KEY `idx_admin_permission_admin` (`admin_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理员工具级权限';

CREATE TABLE IF NOT EXISTS `user_bans` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `user_id` BIGINT NOT NULL,
  `task_id` VARCHAR(40) NULL,
  `reason` VARCHAR(200) NULL,
  `expires_at` DATETIME NULL COMMENT 'NULL=永久',
  `status` TINYINT NOT NULL DEFAULT 1 COMMENT '1生效 2手动解封 3到期解封 4被新封禁覆盖',
  `created_by` BIGINT NULL,
  `lifted_at` DATETIME NULL,
  `lifted_by` BIGINT NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_user_ban_user_status` (`user_id`, `status`),
  KEY `idx_user_ban_status_expire` (`status`, `expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户封禁记录';

CREATE TABLE IF NOT EXISTS `admin_upload_batches` (
  `id` VARCHAR(40) NOT NULL COMMENT 'up_{ms}_{rand}',
  `admin_id` BIGINT NOT NULL,
  `payload_json` JSON NOT NULL,
  `expires_at` DATETIME NOT NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  KEY `idx_admin_upload_expire` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理助手上传名单批次';
