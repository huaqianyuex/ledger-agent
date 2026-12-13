-- ============================================================================
--  智能个人记账管理系统 · MySQL 8 数据库初始化脚本
--  文件：sql/init_mysql.sql
--  生成日期：2026-09-10
-- ============================================================================
--
--  【一】目标数据库
--    MySQL 8.0+ / 存储引擎 InnoDB / 字符集 utf8mb4 / 排序规则 utf8mb4_general_ci
--    金额统一 DECIMAL(10,2)（禁止 FLOAT/DOUBLE 存钱）
--    业务表时间用 DATETIME（无小数秒）；AI 会话相关时间用 BIGINT 毫秒时间戳
--    标识符命名：全部小写 snake_case，脚本内一律使用反引号包裹
--
--  【二】执行方式
--    mysql -u root -p < sql/init_mysql.sql
--    或在客户端中直接整段执行。脚本可重复执行（CREATE IF NOT EXISTS + 幂等 INSERT）。
--
--  【三】依赖顺序（先主表后从表，勿调整）
--    1. users                 用户主表
--    2. user_token            依赖 users
--    3. categories            依赖 users
--    4. records               依赖 users, categories
--    5. sessions              依赖 users
--    6. messages              依赖 sessions
--    7. feedback              依赖 messages
--    8. faq                   独立字典表
--    9. ai_bookkeeping_logs   依赖 users, sessions, messages, 自身
--    10. user_membership      依赖 users（会员模块，docs/membership-plan.md §2）
--    11. ai_usage_daily       依赖 users（会员模块，docs/membership-plan.md §2）
--    12. membership_codes     依赖 users（会员模块，docs/membership-plan.md §2）
--    13. recharge_orders      依赖 users（充值模块，docs/fastapi-backend/11-充值与审批模块.md）
--    14. recharge_audit_logs  依赖 recharge_orders, users（充值模块）
--
--  【四】表间关系说明
--    users          1 : N  categories            （一个用户多个分类）
--    users          1 : N  records               （一个用户多条账单）
--    categories     1 : N  records               （一个分类下多条账单）
--    users          1 : N  user_token            （一个用户可有多枚有效令牌/多端登录）
--    users          1 : N  sessions              （一个用户多个 AI 会话）
--    sessions       1 : N  messages              （一个会话多条消息）
--    messages       1 : N  feedback              （一条消息可被反馈多次）
--    users          1 : N  ai_bookkeeping_logs   （一个用户多次 AI 记账请求）
--    sessions       1 : N  ai_bookkeeping_logs   （一次记账请求可挂在某会话下）
--    ai_bookkeeping_logs 1 : N ai_bookkeeping_logs （parent_id 自关联：追问续写 / 纠错链路）
--    faq            —      独立字典表，无外键
--    users          1 : 1  user_membership       （一个用户一行会员信息；免费用户可无行）
--    users          1 : N  ai_usage_daily        （一个用户按天多条用量记录）
--    users          1 : N  membership_codes      （used_by：一个用户可核销多张码，可空）
--    users          1 : N  recharge_orders       （一个用户多笔充值订单）
--    users          1 : N  recharge_audit_logs   （actor_id：一个用户多条操作留痕，可空）
--    recharge_orders 1 : N recharge_audit_logs   （一笔订单多条审计留痕，append-only）
--    * 一对一：users 1:1 user_membership（会员信息，见上）
--    * 多对多：本系统无 N:M 关系，因此不需要中间表
--
--  【五】设计决策与已知偏差（务必阅读）
--    本项目存在两套并行的口径（`fast_backend/models/` 代码版 与
--    `docs/fastapi-backend/02-数据库设计.md` 文档版），二者在表名、字段、类型上不一致。
--    本脚本按以下约定折中，逐条如下：
--
--    (1) 表名口径【混用，有意为之】
--        业务表  → 复数（代码版）：users / user_token / categories / records
--        AI 表   → 单数（文档版）：sessions / messages / feedback / faq
--        ⚠️ 代码里 AI 表名是 chat_sessions / chat_messages / feedbacks / faqs，
--           与前端/接口文档约定不符，采用本脚本后需同步改 `fast_backend/models/chat.py`。
--
--    (2) `users.role` 用 **TINYINT 0/1**（0=普通用户，1=管理员）。
--        ⚠️ 前端硬约束：`components/AdminRoute.jsx` 用 `if (user.role !== 1)` 拦截管理后台、
--           `components/MainLayout.jsx` 用 `user?.role === 1` 决定是否显示管理入口、
--           `pages/AdminUsers.jsx` 用 `record.role === 1` 渲染「管理员」标签并禁用删除按钮。
--           若改成字符串 'user'/'admin'，管理后台会**整个进不去**、用户列表标签全错。
--        仓库中 `fast_backend/models/user.py` 曾写作 `VARCHAR(20)`，已一并改回 TINYINT。
--
--    (3) categories.user_id 允许 NULL，NULL 表示「系统预设分类」，随文档版语义。
--        ⚠️ 代码版写法是 `NOT NULL DEFAULT 0`，但 0 不是 users 表里存在的 id，
--           一旦建了真实外键就无法插入。改为 NULL 是同时满足「系统预设」与
--           「真实外键约束」的唯一做法，业务层判断需从 `user_id == 0` 改为 `user_id IS NULL`。
--
--    (4) records.category_id 外键为 ON DELETE RESTRICT。
--        ⚠️ 这会改变既有行为 B7：原 Java 允许「删除分类后账单保留悬空 category_id」，
--           建立外键后删除仍有账单的分类会被拒绝（errno 1451）。
--           若产品必须保留原行为，就不能建这条外键（见文件末尾「变体 B」）。
--
--    (5) `type` 语义统一为 **0=支出 / 1=收入**（`categories.type` 与 `records.type` 同一套）。
--        ⚠️ 这是**前端硬约束**，不是可选项：Web 端 `Records.jsx` 用
--           `categories.filter(c => c.type === 0)` 取支出分类、`categoryType === 0 ? '-' : '+'`
--           判正负号，`MainLayout.jsx` / `AdminRecords.jsx` / `Dashboard.jsx` 与 uni-app
--           的 `records/index`、`records/add-edit` 同理；`Dashboard` 还传 `type=0|1` 查统计。
--           若改成 1/2，支出分类会全被过滤掉、收支颜色与正负号全部反向。
--        仓库里 `fast_backend/` 的模型与 `fast_backend/docs/API文档_FastAPI.md` 曾写作
--        「1 支出 / 2 收入」，属未传导的错误，已一并改回 0/1。
--
--    (6) 业务表的创建/更新时间列统一为 created_at / updated_at（随 TimestampMixin）。
--        ⚠️ 文档版与旧 Java 库用的是 create_time / update_time。迁移存量数据时需做列名映射。
--
--    (7) ai_bookkeeping_logs 是本脚本新增的表（自然语言记账功能依赖），
--        其时间列沿用 created_at / updated_at（02 §3.5 原文写作 create_time / update_time，
--        此处统一，需同步修订该文档）。
--
--    (8) faq.embedding 默认不建（随文档版 02 §3.4，向量在启动时内存构建）。
--        若希望向量持久化以加快启动，启用该列的注释行即可（代码版有此列）。
--
-- ============================================================================


-- ---------------------------------------------------------------------------
-- 0. 库与全局设置
-- ---------------------------------------------------------------------------

CREATE DATABASE IF NOT EXISTS `bookkeeping_fastapi`
    DEFAULT CHARACTER SET utf8mb4
    DEFAULT COLLATE utf8mb4_general_ci;

USE `bookkeeping_fastapi`;

SET NAMES utf8mb4;
SET SESSION time_zone = '+08:00';

-- 【可选】需要清空重建时，取消下面整段的注释后再执行。
-- 注意：DROP 会永久删除数据，且 MySQL 的 DDL 会隐式提交，无法回滚。
--
-- SET FOREIGN_KEY_CHECKS = 0;
-- DROP TABLE IF EXISTS `ai_bookkeeping_logs`;
-- DROP TABLE IF EXISTS `feedback`;
-- DROP TABLE IF EXISTS `messages`;
-- DROP TABLE IF EXISTS `faq`;
-- DROP TABLE IF EXISTS `sessions`;
-- DROP TABLE IF EXISTS `records`;
-- DROP TABLE IF EXISTS `categories`;
-- DROP TABLE IF EXISTS `user_token`;
-- DROP TABLE IF EXISTS `users`;
-- SET FOREIGN_KEY_CHECKS = 1;


-- ============================================================================
--  一、业务表
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 1. users —— 用户账号表
--    用途：存放系统登录账号，是全部业务数据的归属主体。
--          几乎所有业务查询都会带 `user_id = 当前用户`，实现多用户数据隔离。
--    来源：fast_backend/models/user.py
--    关系：被 user_token / categories / records / sessions / ai_bookkeeping_logs 引用（1:N）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `users` (
    `id`            BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '用户 ID，主键',
    `username`      VARCHAR(50)  NOT NULL                          COMMENT '用户名，登录账号，全局唯一',
    `password`      VARCHAR(100) NOT NULL                          COMMENT '密码哈希（BCrypt，$2b$10$ 开头共 60 字符）',
    `nickname`      VARCHAR(50)  NULL     DEFAULT NULL             COMMENT '昵称，可为空',
    `avatar`        VARCHAR(200) NULL     DEFAULT NULL             COMMENT '头像相对路径，如 /uploads/avatars/xxx.png',
    `email`         VARCHAR(100) NULL     DEFAULT NULL             COMMENT '邮箱，可为空',
    `phone`         VARCHAR(20)  NULL     DEFAULT NULL             COMMENT '手机号，唯一，可为空',
    `role`          TINYINT      NOT NULL DEFAULT 0                COMMENT '角色：0=普通用户，1=管理员',
    `status`        TINYINT      NOT NULL DEFAULT 1                COMMENT '状态：0=禁用，1=启用',
    `last_login_at` DATETIME     NULL     DEFAULT NULL             COMMENT '最后登录时间',
    `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_users_username` (`username`),
    UNIQUE KEY `uk_users_phone` (`phone`),
    KEY `idx_users_status` (`status`)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '用户账号表';


-- ---------------------------------------------------------------------------
-- 2. user_token —— 用户登录令牌表
--    用途：记录已签发的登录令牌，支持令牌吊销与多端登录管理。
--          （服务端同时支持无状态 JWT；本表用于需要主动失效令牌的场景）
--    来源：fast_backend/models/user.py → UserToken
--    关系：user_token.user_id → users.id（N:1）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `user_token` (
    `id`         BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '令牌 ID，主键',
    `user_id`    BIGINT       NOT NULL                          COMMENT '所属用户 ID',
    `token`      VARCHAR(255) NOT NULL                          COMMENT '令牌值（JWT 或随机串），唯一',
    `expires_at` DATETIME     NOT NULL                          COMMENT '过期时间',
    `created_at` DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_user_token_token` (`token`),
    KEY `idx_user_token_user` (`user_id`),
    CONSTRAINT `fk_user_token_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '用户登录令牌表';


-- ---------------------------------------------------------------------------
-- 2.1 ledgers —— 家庭账本主表
-- 2.2 ledger_members —— 家庭成员关系
-- 2.3 ledger_invites —— 邀请码与审批
-- 2.4 ledger_audit_logs —— 家庭账本审计
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ledgers` (
    `id`                BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `name`              VARCHAR(50)  NOT NULL                          COMMENT '家庭账本名称',
    `owner_id`          BIGINT       NOT NULL                          COMMENT '当前 Owner',
    `status`            TINYINT      NOT NULL DEFAULT 1                COMMENT '1生效 0已解散',
    `created_by`        BIGINT       NULL     DEFAULT NULL             COMMENT '创建人；删号后置 NULL',
    `create_request_id` VARCHAR(64)  NULL     DEFAULT NULL             COMMENT '创建幂等键',
    `created_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_ledger_create_request` (`created_by`, `create_request_id`),
    KEY `idx_ledger_owner_status` (`owner_id`, `status`),
    CONSTRAINT `fk_ledger_owner` FOREIGN KEY (`owner_id`) REFERENCES `users` (`id`) ON DELETE RESTRICT,
    CONSTRAINT `fk_ledger_creator` FOREIGN KEY (`created_by`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='家庭账本主表';

CREATE TABLE IF NOT EXISTS `ledger_members` (
    `id`        BIGINT   NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `ledger_id` BIGINT   NOT NULL                          COMMENT '家庭账本 ID',
    `user_id`   BIGINT   NOT NULL                          COMMENT '成员用户 ID',
    `role`      TINYINT  NOT NULL DEFAULT 3                COMMENT '1 Owner 2管理员 3成员',
    `status`    TINYINT  NOT NULL DEFAULT 1                COMMENT '1有效 0已退出/移除',
    `joined_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '加入时间',
    `left_at`   DATETIME NULL     DEFAULT NULL             COMMENT '退出时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_ledger_member` (`ledger_id`, `user_id`),
    KEY `idx_ledger_member_user_status` (`user_id`, `status`),
    CONSTRAINT `fk_ledger_member_ledger` FOREIGN KEY (`ledger_id`) REFERENCES `ledgers` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_ledger_member_user` FOREIGN KEY (`user_id`) REFERENCES `users` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='家庭成员关系表';

CREATE TABLE IF NOT EXISTS `ledger_invites` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `ledger_id`   BIGINT       NOT NULL                          COMMENT '目标家庭账本',
    `code_hash`   CHAR(64)     NOT NULL                          COMMENT '邀请码 SHA-256',
    `code_prefix` VARCHAR(8)   NOT NULL                          COMMENT '邀请码展示前缀',
    `created_by`  BIGINT       NULL     DEFAULT NULL             COMMENT '邀请发起人',
    `expires_at`  DATETIME     NOT NULL                          COMMENT '过期时间',
    `status`      TINYINT      NOT NULL DEFAULT 0                COMMENT '0有效 1待审批 2已使用 3撤销 4过期 5拒绝',
    `used_by`     BIGINT       NULL     DEFAULT NULL             COMMENT '提交申请的用户',
    `approved_by` BIGINT       NULL     DEFAULT NULL             COMMENT '审批人',
    `approved_at` DATETIME     NULL     DEFAULT NULL             COMMENT '审批时间',
    `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_ledger_invite_code` (`code_hash`),
    KEY `idx_ledger_invite_pending` (`ledger_id`, `status`, `expires_at`),
    CONSTRAINT `fk_ledger_invite_ledger` FOREIGN KEY (`ledger_id`) REFERENCES `ledgers` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_ledger_invite_creator` FOREIGN KEY (`created_by`) REFERENCES `users` (`id`) ON DELETE SET NULL,
    CONSTRAINT `fk_ledger_invite_user` FOREIGN KEY (`used_by`) REFERENCES `users` (`id`) ON DELETE SET NULL,
    CONSTRAINT `fk_ledger_invite_approver` FOREIGN KEY (`approved_by`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='家庭邀请码与审批记录';

CREATE TABLE IF NOT EXISTS `ledger_audit_logs` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `ledger_id`   BIGINT       NOT NULL                          COMMENT '家庭账本 ID',
    `actor_id`    BIGINT       NULL     DEFAULT NULL             COMMENT '操作人；删号后置 NULL',
    `action`      VARCHAR(40)  NOT NULL                          COMMENT '操作动作',
    `target_type` VARCHAR(20)  NULL     DEFAULT NULL             COMMENT '操作对象类型',
    `target_id`   BIGINT       NULL     DEFAULT NULL             COMMENT '操作对象 ID',
    `detail`      JSON         NULL                              COMMENT '结构化详情',
    `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '操作时间',
    PRIMARY KEY (`id`),
    KEY `idx_ledger_audit_ledger_time` (`ledger_id`, `created_at`),
    CONSTRAINT `fk_ledger_audit_ledger` FOREIGN KEY (`ledger_id`) REFERENCES `ledgers` (`id`) ON DELETE CASCADE,
    CONSTRAINT `fk_ledger_audit_actor` FOREIGN KEY (`actor_id`) REFERENCES `users` (`id`) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='家庭账本审计日志';

-- ---------------------------------------------------------------------------
-- 3. categories —— 收支分类表
--    用途：账单的分类字典。既存放系统预设分类（user_id 为 NULL），
--          也存放用户自建分类（user_id 指向本人）。
--          系统预设中的「其他」是 AI 自然语言记账识别不出分类时的兜底归属。
--    来源：fast_backend/models/category.py
--    关系：categories.user_id → users.id（N:1）；被 records.category_id 引用（1:N）
--    注意：type 取值 0=支出 / 1=收入（与 records.type 同一套语义，前端按此判断）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `categories` (
    `id`         BIGINT      NOT NULL AUTO_INCREMENT           COMMENT '分类 ID，主键',
    `user_id`    BIGINT      NULL     DEFAULT NULL             COMMENT '归属用户 ID；ledger_id 为 NULL 时 NULL 表示系统预设分类',
    `ledger_id`  BIGINT      NULL     DEFAULT NULL             COMMENT '家庭账本 ID；NULL 表示系统预设或个人分类',
    `creator_name_snapshot` VARCHAR(50) NULL DEFAULT NULL      COMMENT '创建人昵称/用户名快照',
    `name`       VARCHAR(50) NOT NULL                          COMMENT '分类名称，如 餐饮/交通/工资',
    `type`       TINYINT     NOT NULL                          COMMENT '收支类型：0=支出，1=收入',
    `icon`       VARCHAR(50) NULL     DEFAULT NULL             COMMENT '图标标识，可为空',
    `sort_order` INT         NOT NULL DEFAULT 0                COMMENT '排序值，越小越靠前',
    `status`     TINYINT     NOT NULL DEFAULT 1                COMMENT '状态：0=禁用，1=启用',
    `created_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    KEY `idx_categories_user_type` (`user_id`, `type`),
    KEY `idx_categories_ledger_type_status` (`ledger_id`, `type`, `status`),
    CONSTRAINT `fk_categories_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT `fk_categories_ledger` FOREIGN KEY (`ledger_id`)
        REFERENCES `ledgers` (`id`) ON DELETE RESTRICT ON UPDATE CASCADE
    -- 【可选】若要求「同一用户、同一类型下分类名唯一」，取消下一行注释：
    -- , UNIQUE KEY `uk_categories_user_name_type` (`user_id`, `name`, `type`)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '收支分类表（user_id 为 NULL 表示系统预设）';


-- ---------------------------------------------------------------------------
-- 4. records —— 记账流水表（核心业务表）
--    用途：存放每一笔收入/支出。手工记账（POST /api/records）与
--          AI 自然语言记账（POST /api/ai/bookkeeping）最终都写入本表。
--    来源：fast_backend/models/record.py
--    关系：records.user_id → users.id（N:1）；records.category_id → categories.id（N:1）
--    注意：type 取值 0=支出 / 1=收入；status=0 表示已软删除（AI 记账的「撤销」走软删）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `records` (
    `id`          BIGINT        NOT NULL AUTO_INCREMENT           COMMENT '账单 ID，主键',
    `user_id`     BIGINT        NULL     DEFAULT NULL             COMMENT '创建人 ID；个人账本必填，家庭创建人删号后置 NULL',
    `ledger_id`   BIGINT        NULL     DEFAULT NULL             COMMENT '家庭账本 ID；NULL 表示个人账本',
    `copied_from_record_id` BIGINT NULL DEFAULT NULL              COMMENT '自动复制的来源个人账单 ID',
    `creator_name_snapshot` VARCHAR(50) NULL DEFAULT NULL          COMMENT '创建人昵称/用户名快照',
    `category_id` BIGINT        NOT NULL                          COMMENT '分类 ID',
    `type`        TINYINT       NOT NULL                          COMMENT '收支类型：0=支出，1=收入',
    `amount`      DECIMAL(10,2) NOT NULL                          COMMENT '金额，必须大于 0，最大 99999999.99',
    `date`        DATE          NOT NULL                          COMMENT '记账日期',
    `remark`      VARCHAR(200)  NULL     DEFAULT NULL             COMMENT '备注，可为空',
    `status`      TINYINT       NOT NULL DEFAULT 1                COMMENT '状态：0=已删除（软删），1=正常',
    `created_at`  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    KEY `idx_records_user_date` (`user_id`, `date`),
    KEY `idx_records_category` (`category_id`),
    KEY `idx_records_user_status_date` (`user_id`, `status`, `date`),
    KEY `idx_records_ledger_status_date` (`ledger_id`, `status`, `date`),
    KEY `idx_records_ledger_user_status_date` (`ledger_id`, `user_id`, `status`, `date`),
    CONSTRAINT `fk_records_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT `fk_records_ledger` FOREIGN KEY (`ledger_id`)
        REFERENCES `ledgers` (`id`) ON DELETE RESTRICT ON UPDATE CASCADE,
    CONSTRAINT `fk_records_copied_from` FOREIGN KEY (`copied_from_record_id`)
        REFERENCES `records` (`id`) ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT `fk_records_category` FOREIGN KEY (`category_id`)
        REFERENCES `categories` (`id`) ON DELETE RESTRICT ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '记账流水表';


-- ============================================================================
--  二、AI 助手表
--  时间列说明：sessions / messages / feedback 的时间列均为 **BIGINT 毫秒时间戳**，
--             前端用 Date.now() 直接比对并做相对时间格式化，切勿改成 DATETIME。
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 5. sessions —— AI 对话会话表（软删除）
--    用途：AI 助手的会话列表。deleted_at 为 0 表示未删除，
--          大于 0 时存放删除那一刻的毫秒时间戳（软删，由定时任务在 7 天后物理清除）。
--    来源：docs/fastapi-backend/02-数据库设计.md §3.1
--    关系：sessions.user_id → users.id（N:1）；被 messages、ai_bookkeeping_logs 引用（1:N）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `sessions` (
    `id`         VARCHAR(64) NOT NULL                          COMMENT '主键，格式 session_{毫秒}_{随机≤9位}',
    `user_id`    BIGINT      NULL     DEFAULT NULL             COMMENT '归属用户 ID；NULL 表示历史遗留无主数据',
    `title`      VARCHAR(50) NOT NULL                          COMMENT '会话标题，默认「新对话」',
    `auto_title` TINYINT     NOT NULL DEFAULT 1                COMMENT '标题是否可被 AI 覆盖：1=可覆盖，0=用户已重命名锁定',
    `created_at` BIGINT      NOT NULL                          COMMENT '创建时间（毫秒时间戳）',
    `updated_at` BIGINT      NOT NULL                          COMMENT '更新时间（毫秒时间戳）',
    `deleted_at` BIGINT      NOT NULL DEFAULT 0                COMMENT '软删标记：0=未删除，>0=删除时的毫秒时间戳',
    PRIMARY KEY (`id`),
    KEY `idx_sessions_user` (`user_id`, `deleted_at`, `updated_at`),
    CONSTRAINT `fk_sessions_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'AI 对话会话表（时间列为毫秒时间戳）';


-- ---------------------------------------------------------------------------
-- 6. messages —— AI 对话消息表
--    用途：存放会话内的每一轮消息（role=user / assistant）。
--    来源：docs/fastapi-backend/02-数据库设计.md §3.2
--    关系：messages.session_id → sessions.id（N:1）；被 feedback.message_id 引用（1:N）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `messages` (
    `id`         VARCHAR(64) NOT NULL                          COMMENT '主键，格式 msg_{毫秒}_{随机≤9位}',
    `session_id` VARCHAR(64) NOT NULL                          COMMENT '所属会话 ID',
    `role`       VARCHAR(16) NOT NULL                          COMMENT '角色：user=用户，assistant=AI',
    `content`    TEXT        NOT NULL                          COMMENT '消息正文',
    `timestamp`  BIGINT      NOT NULL                          COMMENT '发送时间（毫秒时间戳）',
    PRIMARY KEY (`id`),
    KEY `idx_messages_session_ts` (`session_id`, `timestamp`),
    CONSTRAINT `fk_messages_session` FOREIGN KEY (`session_id`)
        REFERENCES `sessions` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'AI 对话消息表（时间列为毫秒时间戳）';


-- ---------------------------------------------------------------------------
-- 7. feedback —— AI 回复反馈表
--    用途：用户对某条 AI 回复的评分与留言，用于满意度统计
--          （GET /api/ai/admin/stats 的 averageRating 取自本表）。
--    来源：docs/fastapi-backend/02-数据库设计.md §3.3
--    关系：feedback.message_id → messages.id（N:1）
--    注意：本表按文档版未设 user_id，因此无法按用户维度隔离反馈。
--          如需「谁反馈的」分析，需新增 user_id 列并同步 02/08 文档。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `feedback` (
    `id`         VARCHAR(64) NOT NULL                          COMMENT '主键，格式 feedback_{毫秒}_{随机≤9位}',
    `user_id`    BIGINT      NOT NULL                          COMMENT '反馈人 ID，关联 users.id',
    `message_id` VARCHAR(64) NOT NULL                          COMMENT '被评价的消息 ID',
    `rating`     TINYINT     NOT NULL                          COMMENT '评分，1~5',
    `comment`    TEXT        NULL                              COMMENT '文字反馈内容，可为空',
    `timestamp`  BIGINT      NOT NULL                          COMMENT '反馈时间（毫秒时间戳）',
    PRIMARY KEY (`id`),
    KEY `idx_feedback_message` (`message_id`),
    KEY `idx_feedback_user` (`user_id`),
    CONSTRAINT `fk_feedback_message` FOREIGN KEY (`message_id`)
        REFERENCES `messages` (`id`) ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT `fk_feedback_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'AI 回复反馈表（时间列为毫秒时间戳）';


-- ---------------------------------------------------------------------------
-- 8. faq —— FAQ 知识库表（基础配置数据字典表）
--    用途：AI 助手的常见问题知识库，供语义检索（GET /api/ai/faq/search）使用；
--          启动时预加载并构建向量索引，POST /api/ai/faq/rebuild 可全量重建。
--    来源：docs/fastapi-backend/02-数据库设计.md §3.4
--    关系：独立字典表，无外键
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `faq` (
    `id`       INT         NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `question` TEXT        NOT NULL                          COMMENT '问题',
    `answer`   TEXT        NOT NULL                          COMMENT '回答',
    `category` VARCHAR(50) NOT NULL                          COMMENT '分类标签，如 记账操作/账单查询',
    -- `embedding` TEXT     NULL                              COMMENT '向量（JSON 数组）；启用后可持久化向量',
    PRIMARY KEY (`id`),
    KEY `idx_faq_category` (`category`)
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'FAQ 知识库表';


-- ============================================================================
--  三、AI 自然语言记账表
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 9. ai_bookkeeping_logs —— AI 自然语言记账日志表
--    用途：一表三用 ——
--          ① 幂等去重：client_msg_id 强幂等 + dedup_hash 5 分钟窗口弱幂等，
--             保证同一条消息不会重复入账；
--          ② 追问草稿：信息不全（如缺金额）时暂存半成品，status=0，
--             用户补充后携带 draft_id 续写，30 分钟过期；
--          ③ 审计与纠错样本：记录「AI 记账 → 用户修改/撤销」的完整链路。
--    来源：docs/fastapi-backend/02-数据库设计.md §3.5
--    关系：user_id → users.id；session_id → sessions.id；message_id → messages.id；
--          parent_id → 自身 id（自关联，指向被续写/被修改的原日志）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ai_bookkeeping_logs` (
    `id`            BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '主键',
    `request_id`    VARCHAR(64)  NOT NULL                          COMMENT '对外请求 ID，格式 bk_{毫秒}_{随机}',
    `user_id`       BIGINT       NOT NULL                          COMMENT '发起用户 ID',
    `ledger_id`     BIGINT       NULL     DEFAULT NULL             COMMENT '记账目标家庭账本；NULL 表示个人账本',
    `source`        VARCHAR(10)  NOT NULL DEFAULT 'text'             COMMENT '来源：text=手输/文本记账，voice=语音记账',
    `session_id`    VARCHAR(64)  NULL     DEFAULT NULL             COMMENT '关联的 AI 会话 ID，可为空',
    `message_id`    VARCHAR(64)  NULL     DEFAULT NULL             COMMENT '关联的消息 ID，可为空',
    `client_msg_id` VARCHAR(64)  NULL     DEFAULT NULL             COMMENT '客户端幂等键（UUID）；NULL 表示不启用强幂等',
    `dedup_hash`    CHAR(64)     NOT NULL                          COMMENT 'SHA256(user_id|归一化文本)，用于弱幂等窗口去重',
    `raw_text`      VARCHAR(500) NOT NULL                          COMMENT '用户原始消息文本',
    `intent`        VARCHAR(20)  NOT NULL                          COMMENT '意图：bookkeeping/amend/delete/query/chitchat',
    `action`        VARCHAR(20)  NOT NULL                          COMMENT '处理结果：created/clarify/ignored/duplicate/preview/amend/delete/error',
    `parse_json`    JSON         NULL                              COMMENT 'LLM 抽取出的原始解析结果',
    `record_ids`    JSON         NULL                              COMMENT '本次入账的 records.id 数组，如 [128,129]',
    `error_msg`     VARCHAR(200) NULL     DEFAULT NULL             COMMENT '失败原因（仅内部记录，不回显给前端）',
    `status`        TINYINT      NOT NULL DEFAULT 1                COMMENT '状态：0=草稿待追问，1=已处理，2=已回滚',
    `parent_id`     BIGINT       NULL     DEFAULT NULL             COMMENT '指向原日志 ID（追问续写 / 修改 / 撤销）',
    `created_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_abk_request_id` (`request_id`),
    UNIQUE KEY `uk_abk_client_msg` (`user_id`, `client_msg_id`),
    KEY `idx_abk_dedup` (`user_id`, `dedup_hash`, `created_at`),
    KEY `idx_abk_user_recent` (`user_id`, `created_at`),
    KEY `idx_abk_session` (`session_id`, `id`),
    KEY `idx_abk_parent` (`parent_id`),
    KEY `idx_abk_ledger` (`ledger_id`, `created_at`),
    CONSTRAINT `fk_abk_ledger` FOREIGN KEY (`ledger_id`)
        REFERENCES `ledgers` (`id`) ON DELETE RESTRICT ON UPDATE CASCADE,
    CONSTRAINT `fk_abk_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT `fk_abk_session` FOREIGN KEY (`session_id`)
        REFERENCES `sessions` (`id`) ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT `fk_abk_message` FOREIGN KEY (`message_id`)
        REFERENCES `messages` (`id`) ON DELETE SET NULL ON UPDATE CASCADE,
    CONSTRAINT `fk_abk_parent` FOREIGN KEY (`parent_id`)
        REFERENCES `ai_bookkeeping_logs` (`id`) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'AI 自然语言记账日志表（幂等 / 追问草稿 / 审计）';

-- ⚠️ `client_msg_id` 允许为 NULL：MySQL 唯一索引对多行 NULL 不冲突，
--    这正是「未传幂等键时不触发强幂等」的预期行为，切勿改为 NOT NULL。


-- ---------------------------------------------------------------------------
-- 10. user_membership —— 用户会员表（会员模块，docs/membership-plan.md §2）
--    用途：会员等级与到期时间。免费用户可以没有行；过期在查询时惰性降级为免费
--          （tier==1 且 expires_at > NOW() 才算会员），无定时任务。
--    来源：docs/membership-plan.md §2.1
--    关系：user_membership.user_id → users.id（1:1，uk_membership_user）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `user_membership` (
    `id`         BIGINT      NOT NULL AUTO_INCREMENT           COMMENT '主键 ID',
    `user_id`    BIGINT      NOT NULL                          COMMENT '用户 ID，1:1 唯一',
    `tier`       TINYINT     NOT NULL DEFAULT 0                COMMENT '等级：0=免费 1=会员',
    `expires_at` DATETIME    NULL     DEFAULT NULL             COMMENT '会员到期时间；NULL=永久（仅免费档）',
    `source`     TINYINT     NOT NULL DEFAULT 0                COMMENT '开通来源：0=兑换码 1=管理员开通',
    `created_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_membership_user` (`user_id`),
    CONSTRAINT `fk_membership_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '用户会员表（1:1，免费用户可无行）';


-- ---------------------------------------------------------------------------
-- 11. ai_usage_daily —— AI 每日用量表（会员模块，docs/membership-plan.md §2）
--    用途：按 (user_id, usage_date) 唯一计数，MySQL upsert 累加；跨天自然归零，无需定时重置。
--    来源：docs/membership-plan.md §2.1
--    关系：ai_usage_daily.user_id → users.id（N:1）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ai_usage_daily` (
    `id`                BIGINT   NOT NULL AUTO_INCREMENT           COMMENT '主键 ID',
    `user_id`           BIGINT   NOT NULL                          COMMENT '用户 ID',
    `usage_date`        DATE     NOT NULL                          COMMENT '统计日期',
    `chat_count`        INT      NOT NULL DEFAULT 0                COMMENT '当日 AI 对话次数',
    `analyze_count`     INT      NOT NULL DEFAULT 0                COMMENT '当日分析次数（消费分析+预算规划）',
    `bookkeeping_count` INT      NOT NULL DEFAULT 0                COMMENT '当日智能记账解析次数',
    `created_at`        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`        DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_usage_user_date` (`user_id`, `usage_date`),
    CONSTRAINT `fk_usage_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = 'AI 每日用量表（会员配额计数）';


-- ---------------------------------------------------------------------------
-- 12. membership_codes —— 会员兑换码表（会员模块，docs/membership-plan.md §2）
--    用途：管理员批量生成、用户核销、运营作废。16 位码去除 0/O/1/I 防手抄歧义。
--    来源：docs/membership-plan.md §2.1
--    关系：membership_codes.used_by → users.id（可空，SET NULL）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `membership_codes` (
    `id`         BIGINT      NOT NULL AUTO_INCREMENT           COMMENT '主键 ID',
    `code`       CHAR(16)    NOT NULL                          COMMENT '兑换码（16 位大写字母数字，去除 0/O/1/I）',
    `days`       INT         NOT NULL                          COMMENT '兑换天数',
    `status`     TINYINT     NOT NULL DEFAULT 0                COMMENT '状态：0=未使用 1=已使用 2=已作废',
    `batch_no`   VARCHAR(32) NULL     DEFAULT NULL             COMMENT '批次号（默认生成时间戳）',
    `used_by`    BIGINT      NULL     DEFAULT NULL             COMMENT '核销用户 ID',
    `used_at`    DATETIME    NULL     DEFAULT NULL             COMMENT '核销时间',
    `created_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at` DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_membership_codes_code` (`code`),
    KEY `idx_membership_codes_status` (`status`),
    CONSTRAINT `fk_codes_user` FOREIGN KEY (`used_by`)
        REFERENCES `users` (`id`) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '会员兑换码表';


-- ---------------------------------------------------------------------------
-- 13. recharge_orders —— 充值订单表（充值模块，docs/fastapi-backend/11-充值与审批模块.md）
--    用途：套餐直购「钱 → 会员天数」的唯一凭证；状态机 0待支付/1待审批/2已支付/3已拒绝/4已取消/5超时关闭。
--    plan_name/days/amount 为下单时刻快照，套餐调价不影响历史订单；金额 DECIMAL(10,2) 禁 float。
--    关系：recharge_orders.user_id → users.id（CASCADE）
--          recharge_orders.reviewed_by → users.id（可空，SET NULL）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `recharge_orders` (
    `id`          BIGINT       NOT NULL AUTO_INCREMENT           COMMENT '主键 ID',
    `order_no`    VARCHAR(32)  NOT NULL                          COMMENT '业务订单号（RCH 前缀），回调/查询/审计的对外标识',
    `user_id`     BIGINT       NOT NULL                          COMMENT '下单用户 ID',
    `plan_id`     VARCHAR(32)  NOT NULL                          COMMENT '套餐 ID（服务端目录键快照）',
    `plan_name`   VARCHAR(64)  NOT NULL                          COMMENT '套餐名称快照',
    `days`        INT          NOT NULL                          COMMENT '会员天数快照',
    `amount`      DECIMAL(10,2) NOT NULL                         COMMENT '应收金额快照（元）；服务端定价，回调时核对',
    `status`      TINYINT      NOT NULL DEFAULT 0                COMMENT '0=待支付 1=待审批 2=已支付 3=已拒绝 4=已取消 5=超时关闭',
    `pay_method`  TINYINT      NOT NULL DEFAULT 0                COMMENT '支付方式：0=模拟支付（真实渠道需资质，本期预留）',
    `risk_flags`  VARCHAR(255) NULL     DEFAULT NULL             COMMENT '支付时命中的风控规则（逗号分隔），无命中为 NULL',
    `client_ip`   VARCHAR(45)  NULL     DEFAULT NULL             COMMENT '下单 IP（IPv6 最长 45）',
    `paid_at`     DATETIME     NULL     DEFAULT NULL             COMMENT '支付成功时间（含待审批订单，钱已收等放行）',
    `reviewed_by` BIGINT       NULL     DEFAULT NULL             COMMENT '审批管理员 ID',
    `reviewed_at` DATETIME     NULL     DEFAULT NULL             COMMENT '审批时间',
    `review_note` VARCHAR(255) NULL     DEFAULT NULL             COMMENT '审批备注（拒绝原因必填）',
    `expires_at`  DATETIME     NULL     DEFAULT NULL             COMMENT '待支付有效期，超时由读/支付路径懒关闭',
    `created_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `updated_at`  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_recharge_orders_no` (`order_no`),
    KEY `idx_recharge_orders_user` (`user_id`, `created_at`),
    KEY `idx_recharge_orders_status` (`status`, `created_at`),
    KEY `idx_recharge_user_status` (`user_id`, `status`),
    KEY `idx_recharge_status_expires` (`status`, `expires_at`),
    CONSTRAINT `fk_recharge_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT `fk_recharge_reviewer` FOREIGN KEY (`reviewed_by`)
        REFERENCES `users` (`id`) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '充值订单表（含安全审批状态机）';


-- ---------------------------------------------------------------------------
-- 14. recharge_audit_logs —— 充值审计日志表（充值模块，append-only）
--    用途：充值全链路操作留痕——每笔订单的创建/支付/风控拦截/审批/取消/超时/会员延期
--    各写一行，与状态流转同一事务提交，杜绝绕过审批不留痕。无更新/删除端点。
--    关系：recharge_audit_logs.order_id → recharge_orders.id（CASCADE）
--          recharge_audit_logs.actor_id → users.id（系统动作为 NULL，可空 SET NULL）
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `recharge_audit_logs` (
    `id`          BIGINT      NOT NULL AUTO_INCREMENT           COMMENT '主键 ID',
    `order_id`    BIGINT      NOT NULL                          COMMENT '订单 ID',
    `order_no`    VARCHAR(32) NOT NULL                          COMMENT '订单号冗余（免 JOIN 可读）',
    `actor_type`  TINYINT     NOT NULL                          COMMENT '操作方：0=用户 1=系统（风控/超时/回调） 2=管理员',
    `actor_id`    BIGINT      NULL     DEFAULT NULL             COMMENT '操作人 ID；系统动作为 NULL',
    `action`      VARCHAR(32) NOT NULL                          COMMENT '动作：CREATE/PAY_SUCCESS/PAY_FAIL/RISK_HOLD/APPROVE/REJECT/CANCEL/EXPIRE_CLOSE/EXTEND_MEMBERSHIP',
    `from_status` TINYINT     NULL     DEFAULT NULL             COMMENT '流转前状态；CREATE 时为 NULL',
    `to_status`   TINYINT     NOT NULL                          COMMENT '流转后状态',
    `detail`      VARCHAR(500) NULL    DEFAULT NULL             COMMENT '详情：命中风控规则/失败原因/审批备注等',
    `ip`          VARCHAR(45) NULL     DEFAULT NULL             COMMENT '操作 IP',
    `created_at`  DATETIME    NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '发生时间',
    PRIMARY KEY (`id`),
    KEY `idx_recharge_audit_order` (`order_id`, `id`),
    KEY `idx_recharge_audit_created` (`created_at`),
    CONSTRAINT `fk_recharge_audit_order` FOREIGN KEY (`order_id`)
        REFERENCES `recharge_orders` (`id`) ON DELETE CASCADE ON UPDATE CASCADE,
    CONSTRAINT `fk_recharge_audit_actor` FOREIGN KEY (`actor_id`)
        REFERENCES `users` (`id`) ON DELETE SET NULL ON UPDATE CASCADE
) ENGINE = InnoDB
  DEFAULT CHARSET = utf8mb4
  COLLATE = utf8mb4_general_ci
  COMMENT = '充值审计日志表（append-only 留痕）';


-- ============================================================================
--  四、初始化数据（基础字典与默认账号）
-- ============================================================================

-- ---------------------------------------------------------------------------
-- 4.1 默认管理员账号
--     用户名：admin    密码：123456
--     密码为 BCrypt 哈希（strength=10），可由 bcrypt.checkpw("123456", hash) 验证通过。
--     上线前请务必修改密码。
-- ---------------------------------------------------------------------------
INSERT INTO `users` (`username`, `password`, `nickname`, `role`, `status`)
VALUES ('admin',
        '$2b$10$rBiLbDPdRudrgpFVVcz7UekHykTr1ULhDJo24UPWYeiUPvD.pVJK6',
        '系统管理员',
        1,
        1)
ON DUPLICATE KEY UPDATE `id` = `id`;


-- ---------------------------------------------------------------------------
-- 4.2 系统预设分类（user_id 为 NULL，任何用户可见，不可被用户删除）
--     type：0=支出，1=收入
--     其中支出类的「其他」（id=10）是 AI 自然语言记账识别不出分类时的兜底归属。
--     使用显式 id（1~16）+ ON DUPLICATE KEY UPDATE，保证脚本可重复执行；
--     用户后续自建分类的 id 从 17 开始自增，不会冲突。
-- ---------------------------------------------------------------------------
INSERT INTO `categories` (`id`, `user_id`, `name`, `type`, `icon`, `sort_order`, `status`)
VALUES (1,  NULL, '餐饮',   0, 'food',      1,  1),
       (2,  NULL, '交通',   0, 'transport', 2,  1),
       (3,  NULL, '购物',   0, 'shopping',  3,  1),
       (4,  NULL, '娱乐',   0, 'entertain', 4,  1),
       (5,  NULL, '住房',   0, 'house',     5,  1),
       (6,  NULL, '医疗',   0, 'medical',   6,  1),
       (7,  NULL, '教育',   0, 'education', 7,  1),
       (8,  NULL, '通讯',   0, 'telecom',   8,  1),
       (9,  NULL, '人情',   0, 'social',    9,  1),
       (10, NULL, '其他',   0, 'other',     99, 1),
       (11, NULL, '工资',   1, 'salary',    1,  1),
       (12, NULL, '奖金',   1, 'bonus',     2,  1),
       (13, NULL, '兼职',   1, 'parttime',  3,  1),
       (14, NULL, '理财',   1, 'invest',    4,  1),
       (15, NULL, '红包',   1, 'redpack',   5,  1),
       (16, NULL, '其他',   1, 'other',     99, 1)
ON DUPLICATE KEY UPDATE
    `user_id`    = VALUES(`user_id`),
    `name`       = VALUES(`name`),
    `type`       = VALUES(`type`),
    `icon`       = VALUES(`icon`),
    `sort_order` = VALUES(`sort_order`),
    `status`     = VALUES(`status`);


-- ---------------------------------------------------------------------------
-- 4.3 FAQ 种子数据（8 条，供 AI 助手语义检索）
--     使用显式 id + ON DUPLICATE KEY UPDATE，保证脚本可重复执行。
-- ---------------------------------------------------------------------------
INSERT INTO `faq` (`id`, `question`, `answer`, `category`) VALUES
    (1, '如何添加一笔消费记录？',
        '您可以直接对我说：「帮我记录一笔餐饮消费50元」，我会自动帮您记录。也可以说「添加支出：交通，30元」等。',
        '记账操作'),
    (2, '如何查看我的账单？',
        '您可以说：「查看本月的账单」、「显示我的消费记录」、「这个月花了多少钱」等，我会为您展示相应的账单信息。',
        '账单查询'),
    (3, '系统支持哪些消费类型？',
        '我们支持多种消费类型：餐饮、交通、购物、娱乐、住房、医疗、教育、其他等。您也可以自定义消费类型。',
        '功能介绍'),
    (4, '如何设置预算？',
        '您可以在 Web 端「预算管理」页面设置每月总预算和各分类限额，系统会实时跟踪执行进度，接近超支时自动提醒。也可以对我说「帮我做一份预算规划」，我会根据您的收支情况给出建议，供您设置时参考。',
        '预算管理'),
    (5, '数据会保存多久？',
        '您的记账数据会永久保存在系统中，除非您主动删除。我们重视您的数据安全。',
        '技术支持'),
    (6, '如何导出账单？',
        '在 Web 端「账单管理」页点击「导出」按钮，即可下载当月或全部账单的 CSV 文件（Excel 可直接打开）。导出为您的本人数据，请妥善保管。',
        '数据管理'),
    (7, '什么是储蓄率？',
        '储蓄率 = (收入 - 支出) / 收入 × 100%。健康的储蓄率建议在 20% 以上，表示您有较强的财务安全垫。',
        '财务知识'),
    (8, '如何分析消费趋势？',
        '您可以说：「分析我的消费趋势」、「这个月花钱多了吗」，我会对比历史数据帮助您了解消费变化。',
        '财务分析')
ON DUPLICATE KEY UPDATE
    `question` = VALUES(`question`),
    `answer`   = VALUES(`answer`),
    `category` = VALUES(`category`);


-- ============================================================================
--  五、执行结果校验
-- ============================================================================
-- 执行完成后，预期看到 14 张业务/支撑表（业务 4 + AI 4 + 记账日志 1 + 会员 3 + 充值 2）：
--
--   SELECT TABLE_NAME, TABLE_COMMENT FROM information_schema.TABLES
--    WHERE TABLE_SCHEMA = 'bookkeeping_fastapi' ORDER BY TABLE_NAME;
--
-- 预期数据量：
--   SELECT COUNT(*) FROM `users`;                -- ≥ 1（admin）
--   SELECT COUNT(*) FROM `categories`;           -- 16（系统预设）
--   SELECT COUNT(*) FROM `faq`;                  -- 8
--
-- 外键是否建立成功：
--   SELECT TABLE_NAME, CONSTRAINT_NAME, REFERENCED_TABLE_NAME
--     FROM information_schema.KEY_COLUMN_USAGE
--    WHERE TABLE_SCHEMA = 'bookkeeping_fastapi' AND REFERENCED_TABLE_NAME IS NOT NULL;
--   预期 19 条外键约束（fk_user_token_user / fk_categories_user /
--   fk_records_user / fk_records_category / fk_sessions_user / fk_messages_session /
--   fk_feedback_message / fk_feedback_user / fk_abk_user / fk_abk_session /
--   fk_abk_message / fk_abk_parent / fk_membership_user / fk_usage_user / fk_codes_user /
--   fk_recharge_user / fk_recharge_reviewer / fk_recharge_audit_order / fk_recharge_audit_actor）。


-- ============================================================================
--  六、可选变体（按需启用，与上方主脚本二选一）
-- ============================================================================
--
-- 【变体 B】移除 records.category_id 外键，保留「删分类不级联、账单留悬空引用」的既有行为
--   适用：必须与旧 Java 行为 B7 完全一致时。
--   做法：删掉 records 表的 `fk_records_category` 约束声明，仅保留 `idx_records_category` 索引。
--
-- 【变体 C】启用 faq.embedding，将 FAQ 向量持久化
--   适用：希望避免每次启动重新计算向量。
--   做法：取消 faq 表定义中 embedding 列那一行的注释。

-- ============================================================================
--  管理助手 AI（批量发信 / 封禁 / 解封）
-- ============================================================================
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
