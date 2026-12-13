-- ============================================================================
-- 存量库升级：recharge_orders 补两条读路径索引（P0-4 行锁放大）
--   对应代码：fast_backend -fwature-expansion-version/models/recharge.py::RechargeOrder
--   依据：docs/后端接口实现问题清单.md P0-4
--
-- 背景（为什么要加）：
--   crud/recharge.py::_close_expired_orders 在**读路径**上执行
--     SELECT ... WHERE status=0 AND expires_at<=NOW() [AND user_id=?] FOR UPDATE
--   （下单前、我的订单列表、订单详情、管理端订单列表都会调它）。
--   InnoDB 在无可用索引时只能全表扫描，并把**扫过的每一行**都加上行锁：
--   表越大，锁范围越大，正常下单/支付被拖成锁等待超时。
--     * idx_recharge_user_status    (user_id, status)
--         → 「我的订单」分页、进行中订单数统计按 用户+状态 过滤
--     * idx_recharge_status_expires (status, expires_at)
--         → 懒关闭按 状态+到期时间 过滤（含管理端全量懒关闭）
--
-- 幂等性：
--   MySQL 不支持 `ADD INDEX IF NOT EXISTS`。重复执行会报
--   ERROR 1061 (Duplicate key name)，属预期——请先查询是否已存在：
--     SHOW INDEX FROM `recharge_orders` WHERE Key_name IN
--       ('idx_recharge_user_status','idx_recharge_status_expires');
--   已在升级脚本执行过一次的库，无需再次执行。
--
-- 回滚：
--   ALTER TABLE `recharge_orders` DROP INDEX `idx_recharge_user_status`;
--   ALTER TABLE `recharge_orders` DROP INDEX `idx_recharge_status_expires`;
--
-- 适用范围：
--   **仅供已存在的存量库升级使用**。新库直接执行 init_mysql.sql /
--   create_tables_from_models.sql 即可（两处建表语句已内置这两个 KEY），
--   无需本脚本。
-- ============================================================================

USE `bookkeeping_fastapi`;

ALTER TABLE `recharge_orders`
  ADD INDEX `idx_recharge_user_status` (`user_id`, `status`);

ALTER TABLE `recharge_orders`
  ADD INDEX `idx_recharge_status_expires` (`status`, `expires_at`);
