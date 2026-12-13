"""演示数据种子脚本 — 为指定用户生成一个月的丰富账单 + 近几月走势数据

用法（在 fast_backend -fwature-expansion-version 目录下）：
    python scripts/seed_demo_records.py [用户名]     # 缺省 dql

行为（可重复执行，每次先清空该用户的演示数据再插入）：
1. 清空该用户全部 records（含软删）与 budgets/budget_items（若预算表已建）；
2. 生成 2026-08 ~ 2026-11 四个月的收支记录：
   - 11 月为「主月」：日常餐饮/交通 + 购物大额单（演示分类超支预警）+
     房租/人情/医疗等固定场景，支出节奏设计为「环比明显上升、总额接近预算上限」；
   - 8/9/10 月为走势背景月（工资 + 房租 + 常规开销）；
3. 若预算表存在，创建 11 月预算（总额 6000 + 5 个分类限额），供预算条/预警演示。

数据库连接读 .env 的 DATABASE_URL（aiomysql 驱动替换为 pymysql 同步执行）。
只操作演示用户的自有数据，不触碰其他账号。
"""

import random
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

# 从 scripts/ 直接运行时补项目根到 sys.path（config 包在根目录）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pymysql

from config.db_config import DATABASE_URL

DEFAULT_USER = "dql"
RANDOM_SEED = 20261121


def _connect() -> pymysql.connections.Connection:
    """aiomysql:// → pymysql://，同步驱动直连"""
    url = DATABASE_URL.replace("+aiomysql", "+pymysql", 1)
    # 手工解析 URL（避免引入 SQLAlchemy 引擎依赖，脚本保持轻量）
    from urllib.parse import urlparse, unquote

    parsed = urlparse(url)
    return pymysql.connect(
        host=parsed.hostname or "127.0.0.1",
        port=parsed.port or 3306,
        user=unquote(parsed.username or "root"),
        password=unquote(parsed.password or ""),
        database=(parsed.path or "/").lstrip("/") or "bookkeeping_fastapi",
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )


def _category_id_map(conn) -> dict[str, int]:
    """分类名 → id（系统预设 + 用户私有同名时优先用户私有，与预算映射口径一致）"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, name, type, user_id FROM categories WHERE status=1 ORDER BY id"
        )
        rows = cur.fetchall()
    name_map: dict[str, int] = {}
    for row in rows:
        # 后写覆盖先写：查询按 id 升序，系统预设（user_id NULL）在前，
        # 用户私有的同名列会覆盖系统预设——与 adopt 映射口径一致
        name_map[row["name"]] = row["id"]
    return name_map


def _reset(conn, user_id: int) -> None:
    """清空该用户的旧数据（账单 + 预算），保证脚本可重复执行"""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM records WHERE user_id=%s", (user_id,))
        try:
            cur.execute(
                "DELETE bi, b FROM budget_items bi JOIN budgets b ON bi.budget_id=b.id "
                "WHERE b.user_id=%s",
                (user_id,),
            )
            cur.execute("DELETE FROM budget_alert_logs WHERE user_id=%s", (user_id,))
            cur.execute("DELETE FROM budgets WHERE user_id=%s", (user_id,))
        except pymysql.err.ProgrammingError:
            # 预算迁移未执行：跳过预算演示（脚本末尾会提示）
            conn.rollback()
    conn.commit()


def _insert_records(conn, user_id: int, rows: list[dict]) -> int:
    """rows: {category_id, type, amount(Decimal), date, remark}"""
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO records (user_id, category_id, type, amount, date, remark, status) "
            "VALUES (%(user_id)s, %(category_id)s, %(type)s, %(amount)s, %(date)s, %(remark)s, 1)",
            [{"user_id": user_id, **row} for row in rows],
        )
    conn.commit()
    return len(rows)


def _build_month(
    year: int, month: int, last_day: int, cat: dict[str, int], rng: random.Random,
    *, scale: float = 1.0, include_income: bool = True,
) -> list[dict]:
    """一个月的收支记录：工资/房租/话费固定 + 日常消费随机"""
    rows: list[dict] = []
    if include_income:
        rows.append(dict(category_id=cat["工资"], type=1, amount=Decimal("12000.00"),
                         date=date(year, month, 1), remark="工资"))

    rows.append(dict(category_id=cat["住房"], type=0, amount=Decimal("1800.00"),
                     date=date(year, month, 1), remark="房租水电"))
    rows.append(dict(category_id=cat["通讯"], type=0, amount=Decimal("59.00"),
                     date=date(year, month, 11), remark="话费"))

    # 日常餐饮：几乎每天 1-2 笔（外卖 + 偶尔聚餐）
    for d in range(1, last_day + 1):
        if rng.random() < 0.85:
            rows.append(dict(
                category_id=cat["餐饮"], type=0,
                amount=Decimal(f"{rng.uniform(12, 38):.2f}"),
                date=date(year, month, d), remark=rng.choice(["外卖", "早餐", "工作餐"]),
            ))
        if rng.random() < 0.25:
            rows.append(dict(
                category_id=cat["餐饮"], type=0,
                amount=Decimal(f"{rng.uniform(20, 55):.2f}"),
                date=date(year, month, d), remark="晚餐",
            ))
    # 通勤
    for d in range(1, last_day + 1):
        if date(year, month, d).weekday() < 5 and rng.random() < 0.7:
            rows.append(dict(
                category_id=cat["交通"], type=0,
                amount=Decimal(f"{rng.uniform(6, 22):.2f}"),
                date=date(year, month, d), remark="通勤",
            ))
    # 周末娱乐/购物小单
    for d in range(1, last_day + 1):
        if date(year, month, d).weekday() >= 5 and rng.random() < 0.5:
            rows.append(dict(
                category_id=cat["娱乐"], type=0,
                amount=Decimal(f"{rng.uniform(30, 120):.2f}") * Decimal(str(scale)),
                date=date(year, month, d), remark=rng.choice(["电影", "聚会", "休闲"]),
            ))
    # 日用
    for d in (6, 15, 24):
        if d <= last_day:
            rows.append(dict(
                category_id=cat["其他"], type=0,
                amount=Decimal(f"{rng.uniform(35, 90):.2f}") * Decimal(str(scale)),
                date=date(year, month, d), remark="日用品补货",
            ))
    # 购物（主月专门放两笔大额 + 一笔小额，合计 ~1210 > 限额 1200，演示超支红色预警）
    for d, amt in ((5, 320.00), (15, 890.00), (18, 60.00)):
        if d <= last_day:
            rows.append(dict(
                category_id=cat["购物"], type=0,
                amount=Decimal(f"{amt * scale:.2f}"),
                date=date(year, month, d), remark="网购",
            ))

    if scale >= 1.0:
        rows.append(dict(category_id=cat["医疗"], type=0, amount=Decimal("260.00"),
                         date=date(year, month, 10), remark="感冒药品"))
        rows.append(dict(category_id=cat["人情"], type=0, amount=Decimal("500.00"),
                         date=date(year, month, 13), remark="朋友婚礼"))
        rows.append(dict(category_id=cat["教育"], type=0, amount=Decimal("99.00"),
                         date=date(year, month, 9), remark="线上课程"))
    return rows


def _create_budget(conn, user_id: int, cat: dict[str, int]) -> bool:
    """创建 2026-11 预算：总额 6000 + 五个分类限额（购物 1200 会被 1210 的实际支出顶爆，演示预警）"""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO budgets (user_id, year, month, total_amount, note, status) "
                "VALUES (%s, 2026, 11, %s, %s, 1) "
                "ON DUPLICATE KEY UPDATE total_amount=VALUES(total_amount), note=VALUES(note), status=1",
                (user_id, Decimal("6000.00"), "演示预算：看一下执行进度和超支提醒"),
            )
            cur.execute(
                "SELECT id FROM budgets WHERE user_id=%s AND year=2026 AND month=11",
                (user_id,),
            )
            budget_id = cur.fetchone()["id"]
            limits = [
                (cat["餐饮"], Decimal("1500.00")),
                (cat["购物"], Decimal("1200.00")),
                (cat["交通"], Decimal("400.00")),
                (cat["娱乐"], Decimal("500.00")),
                (cat["住房"], Decimal("2000.00")),
            ]
            for category_id, amount in limits:
                cur.execute(
                    "INSERT INTO budget_items (budget_id, category_id, amount, status) "
                    "VALUES (%s, %s, %s, 1) "
                    "ON DUPLICATE KEY UPDATE amount=VALUES(amount), status=1",
                    (budget_id, category_id, amount),
                )
        conn.commit()
        return True
    except pymysql.err.ProgrammingError:
        conn.rollback()
        return False


def main() -> None:
    username = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_USER
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, status FROM users WHERE username=%s", (username,))
            user = cur.fetchone()
        if user is None:
            print(f"[ERROR] 用户 {username!r} 不存在，请先在 App 内注册")
            sys.exit(1)
        if user["status"] != 1:
            print(f"[ERROR] 用户 {username!r} 已被禁用，无法生成演示数据")
            sys.exit(1)
        user_id = user["id"]

        cat = _category_id_map(conn)
        for required in ("餐饮", "交通", "购物", "娱乐", "住房", "医疗", "教育", "通讯", "人情", "其他", "工资"):
            if required not in cat:
                print(f"[ERROR] 缺少分类「{required}」，请确认已执行 sql/init_mysql.sql")
                sys.exit(1)

        rng = random.Random(RANDOM_SEED)
        _reset(conn, user_id)

        total = 0
        # 背景月：8/9/10 月（量级递减 → 11 月环比明显上升）
        total += _insert_records(conn, user_id, _build_month(2026, 8, 31, cat, rng, scale=0.7))
        total += _insert_records(conn, user_id, _build_month(2026, 9, 30, cat, rng, scale=0.8))
        total += _insert_records(conn, user_id, _build_month(2026, 10, 31, cat, rng, scale=0.9))
        # 主月：11 月 1 日 ~ 今天（21 日）
        total += _insert_records(conn, user_id, _build_month(2026, 11, 21, cat, rng, scale=1.0))

        budget_ok = _create_budget(conn, user_id, cat)

        with conn.cursor() as cur:
            cur.execute(
                "SELECT type, SUM(amount) AS total, COUNT(*) AS cnt FROM records "
                "WHERE user_id=%s AND status=1 AND date BETWEEN '2026-11-01' AND '2026-11-30' "
                "GROUP BY type",
                (user_id,),
            )
            nov = {row["type"]: row for row in cur.fetchall()}

        print(f"[OK] 已为用户 {username}（id={user_id}）插入 {total} 条记录")
        if nov:
            income = nov.get(1, {"total": Decimal("0")})["total"]
            expense = nov.get(0, {"total": Decimal("0")})["total"]
            print(f"     11 月收入 ¥{income} · 支出 ¥{expense} · 结余 ¥{income - expense}")
        print(f"     11 月预算：{'已创建（总额 6000 + 5 项分类限额）' if budget_ok else '⚠️ 预算表不存在，请先执行 scripts/migrate_budget.sql'}")
        print("     打开 uni-app 概览页即可看到：结余/环比/六月走势/预算进度条（购物分类为超支红色演示）")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
