"""RAG 对账脚本 — MySQL chunk 真源 vs 向量库派生索引（RAG 方案 §5.9）

用法（项目根目录）：
    python scripts/rag_reconcile.py                  # 只报告
    python scripts/rag_reconcile.py --fix            # 删除向量库中的孤儿向量

输出：
    mysql_chunks=120, store_points=118, faq_vectors=8
    missing_in_store: entry:3:0, entry:7:1      ← MySQL 有、向量库没有（索引缺口）
    orphan_in_store:  entry:9:0                 ← 向量库有、MySQL 没有（幽灵，读路径
                                                  已被回表校验兜住，但应清理）

faq_vectors 是 faq 双写产生的派生向量（faq 表即真源，不参与 kb 对账）。
"""
import argparse
import asyncio
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
sys.stdout.reconfigure(encoding="utf-8")


async def main(fix: bool) -> int:
    from config.db_config import AsyncSessionLocal
    from crud import kb as kb_crud
    from rag.store import get_store

    async with AsyncSessionLocal() as db:
        mysql_ids = await kb_crud.all_chunk_ids(db)

    store = get_store()
    store_ids = await store.list_ids()

    # faq 双写（P1）的向量以 faq: 开头，MySQL 侧没有 kb_chunk 行（faq 表即真源），
    # 必须从 kb 对账集合里排除，否则每次都会被误判成孤儿并删除。
    faq_store_ids = {i for i in store_ids if i.startswith("faq:")}
    kb_store_ids = store_ids - faq_store_ids

    missing = sorted(mysql_ids - kb_store_ids)
    orphan = sorted(kb_store_ids - mysql_ids)

    print(f"mysql_chunks={len(mysql_ids)}, store_points={len(kb_store_ids)}, "
          f"faq_vectors={len(faq_store_ids)}")
    print(f"missing_in_store: {', '.join(missing) if missing else '（无）'}")
    print(f"orphan_in_store:  {', '.join(orphan) if orphan else '（无）'}")

    if fix and orphan:
        await store.delete(ids=orphan)
        print(f"fixed: 已删除 {len(orphan)} 个孤儿向量")

    # 缺口修复：把对应条目重新入队，由 sync worker 补齐
    if fix and missing:
        from crud import kb as kb_tasks

        entry_ids = sorted({int(i.split(":")[1]) for i in missing
                            if i.startswith("entry:") and i.split(":")[1].isdigit()})
        async with AsyncSessionLocal() as db:
            for eid in entry_ids:
                await kb_tasks.enqueue_task(db, "upsert", "kb_entry", str(eid))
            await db.commit()
        print(f"fixed: {len(entry_ids)} 个条目已重新入队，等待 sync worker 补齐")

    return 1 if (missing or orphan) else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="RAG 向量库对账")
    parser.add_argument("--fix", action="store_true", help="删除孤儿向量并重新入队缺口")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.fix)))
