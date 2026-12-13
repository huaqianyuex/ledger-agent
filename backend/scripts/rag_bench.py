"""RAG 检索延迟基准 — 向量库 p50/p95（方案 §10.4「性能与故障」）

用法（项目根目录）：
    python scripts/rag_bench.py                    # memory 后端：2k chunk / 20 查询
    python scripts/rag_bench.py --n 500 --queries 10
    python scripts/rag_bench.py --backend chroma --n 10000 --queries 100
                                                   # 装了 chromadb（requirements-rag.txt）后测持久化后端

⚠️ 两个后端的复杂度不同，默认参数刻意分开：
- **memory 是纯 Python 全量余弦（O(N·dim)）**，2048 维下每查询约 N×2048 次乘加：
  1 万 chunk 单查询即数秒级，只适合开发/回滚，**不能作为生产后端**；
  本脚本默认用 2k/20 查询给出可跑的参考值，并打印外推说明。
- **chroma 走 HNSW 索引（亚线性）**，方案 §10.4 的验收线
  （1 万 chunk、p95 < 150ms、不含 Embedding）以 chroma 为准。

指标口径：只测 store.search 本身，不含 Embedding（上游网络耗时与后端无关）；
写路径耗时（入库）单独打印。
"""
import argparse
import asyncio
import random
import statistics
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
sys.stdout.reconfigure(encoding="utf-8")


def _unit_vec(dim: int, rnd: random.Random) -> list[float]:
    v = [rnd.gauss(0, 1) for _ in range(dim)]
    norm = sum(x * x for x in v) ** 0.5 or 1.0
    return [x / norm for x in v]


async def main() -> int:
    ap = argparse.ArgumentParser(description="RAG 检索延迟基准")
    ap.add_argument("--n", type=int, default=2_000, help="chunk 数（memory 默认 2k；chroma 可上万）")
    ap.add_argument("--queries", type=int, default=20, help="查询次数")
    ap.add_argument("--top-k", type=int, default=12, help="候选数（top_k*multiplier）")
    ap.add_argument("--backend", default="", help="覆盖 RAG_BACKEND（memory/chroma）")
    args = ap.parse_args()

    import os

    if args.backend:
        os.environ["RAG_BACKEND"] = args.backend
    from config import settings
    from rag.store import get_store, reset_store
    from rag.types import Chunk

    reset_store()
    store = get_store()
    dim = settings.RAG_EMBEDDING_DIM
    rnd = random.Random(42)

    print(f"backend={store.name} dim={dim} chunks={args.n} queries={args.queries} "
          f"top_k={args.top_k}")

    chunks = [
        Chunk(id=f"bench:{i}:0", doc_type="kb", doc_id=f"bench:{i}", entry_id=i,
              chunk_index=0, content=f"基准文本 {i}",
              metadata={"doc_id": f"bench:{i}", "entry_id": i, "status": "active"})
        for i in range(args.n)
    ]
    t0 = time.perf_counter()
    # 分批写：既避免单次超大请求，也让入库耗时口径更真实（批 500）
    for start in range(0, len(chunks), 500):
        batch = chunks[start:start + 500]
        await store.upsert(batch, [_unit_vec(dim, rnd) for _ in batch])
    write_s = time.perf_counter() - t0
    print(f"入库：{args.n} chunk 用时 {write_s:.2f}s（{args.n / write_s:.0f} chunk/s，写路径）")

    latencies: list[float] = []
    for _ in range(args.queries):
        q = _unit_vec(dim, rnd)
        t = time.perf_counter()
        hits = await store.search(q, top_k=args.top_k, where={"status": "active"})
        latencies.append((time.perf_counter() - t) * 1000)
        assert len(hits) == args.top_k, "命中数应等于 top_k（语料远大于 top_k）"

    latencies.sort()

    def pct(p: float) -> float:
        idx = min(int(len(latencies) * p), len(latencies) - 1)
        return latencies[idx]

    print(f"检索延迟：p50={pct(0.50):.2f}ms p95={pct(0.95):.2f}ms "
          f"max={latencies[-1]:.2f}ms mean={statistics.mean(latencies):.2f}ms")

    if store.name == "memory":
        per_1k = pct(0.95) / max(args.n / 1000, 0.001)
        print(f"⚠️ memory 为 O(N·dim) 全量扫描：每 1k chunk 约 {per_1k:.1f}ms（p95 线性外推），"
              f"1 万 chunk 约 {per_1k * 10:.0f}ms —— 生产必须切 chroma（见模块 docstring）")
        return 0
    ok = pct(0.95) < 150
    print(f"验收线 p95 < 150ms（chroma 本地）：{'达标' if ok else '不达标'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
