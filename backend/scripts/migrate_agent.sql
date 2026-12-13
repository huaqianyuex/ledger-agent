-- Agent 编排三表（P0）——可重复执行
-- 口径见 models/agent.py 与 docs/记账系统Agent化转型方案.md §6.3/§7.2。
-- agent_steps / agent_confirmations 的 run_id 不建外键：保留期不同，允许先于 run 归档。

CREATE TABLE IF NOT EXISTS `agent_runs` (
  `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键 ID',
  `run_id` VARCHAR(40) NOT NULL COMMENT '对外 run ID',
  `user_id` BIGINT NOT NULL COMMENT '发起用户',
  `channel` VARCHAR(16) NOT NULL DEFAULT 'web' COMMENT 'web/wechat_mp/h5',
  `session_id` VARCHAR(64) NULL COMMENT '关联会话',
  `ledger_id` BIGINT NULL COMMENT '家庭账本；NULL=个人',
  `client_msg_id` VARCHAR(64) NULL COMMENT '客户端幂等键',
  `intent` VARCHAR(20) NULL COMMENT '意图',
  `intent_confidence` DECIMAL(3,2) NULL COMMENT '意图置信度',
  `status` VARCHAR(20) NOT NULL COMMENT '运行状态',
  `slots_json` JSON NULL COMMENT '槽位快照',
  `plan_json` JSON NULL COMMENT '计划步骤',
  `response` TEXT NULL COMMENT '最终回复',
  `tokens_in` INT NOT NULL DEFAULT 0,
  `tokens_out` INT NOT NULL DEFAULT 0,
  `latency_ms` INT NULL,
  `error_code` VARCHAR(40) NULL,
  `expires_at` DATETIME NULL,
  `finished_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_agent_run` (`run_id`),
  UNIQUE KEY `uk_agent_client_msg` (`user_id`, `client_msg_id`),
  KEY `idx_agent_user_time` (`user_id`, `created_at`),
  KEY `idx_agent_status_expire` (`status`, `expires_at`),
  CONSTRAINT `fk_agent_run_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE,
  CONSTRAINT `fk_agent_run_session` FOREIGN KEY (`session_id`) REFERENCES `sessions` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 运行主表';

CREATE TABLE IF NOT EXISTS `agent_steps` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `run_id` VARCHAR(40) NOT NULL,
  `seq` INT NOT NULL,
  `tool` VARCHAR(64) NOT NULL,
  `args_json` JSON NULL,
  `args_hash` CHAR(64) NOT NULL,
  `result_json` JSON NULL,
  `result_hash` CHAR(64) NULL,
  `ok` TINYINT NOT NULL DEFAULT 0,
  `error_code` VARCHAR(40) NULL,
  `duration_ms` INT NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_agent_step` (`run_id`, `seq`),
  KEY `idx_agent_step_run` (`run_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 工具调用审计';

CREATE TABLE IF NOT EXISTS `agent_confirmations` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `token_hash` CHAR(64) NOT NULL,
  `run_id` VARCHAR(40) NOT NULL,
  `risk_level` VARCHAR(16) NOT NULL,
  `payload_json` JSON NOT NULL,
  `result_json` JSON NULL,
  `expires_at` DATETIME NOT NULL,
  `consumed_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_agent_confirm` (`token_hash`),
  KEY `idx_agent_confirm_run` (`run_id`),
  KEY `idx_agent_confirm_expire` (`expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 人工确认令牌';

CREATE TABLE IF NOT EXISTS `agent_undo_tokens` (
  `id` BIGINT NOT NULL AUTO_INCREMENT,
  `token_hash` CHAR(64) NOT NULL,
  `user_id` BIGINT NOT NULL,
  `record_id` BIGINT NOT NULL,
  `action` VARCHAR(16) NOT NULL COMMENT 'delete=恢复软删 / update=回写原值',
  `snapshot_json` JSON NOT NULL,
  `expires_at` DATETIME NOT NULL,
  `consumed_at` DATETIME NULL,
  `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_agent_undo` (`token_hash`),
  KEY `idx_agent_undo_user` (`user_id`, `expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='Agent 撤销令牌';