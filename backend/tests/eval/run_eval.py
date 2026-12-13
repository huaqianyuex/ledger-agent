"""离线评测：知识库检索命中率 + 记账抽取准确率（AI模块优化实施方案 P0）。

用法（在 `fast_backend -fwature-expansion-version` 目录下执行，用项目指定的
conda 环境 fast_backend）：
    python tests/eval/run_eval.py --suite faq
    python tests/eval/run_eval.py --suite bookkeeping
    python tests/eval/run_eval.py --suite all --out tests/eval/baseline.json

注意：
- 会真实调用 Embedding / LLM，单次全量成本约 0.01 元量级，**不进 pytest**
  （文件名不以 test_ 开头，pytest 不会收集）。
- faq_cases.jsonl 的 expect_ids 按当前库 faq 表的真实 id 写（1~8），
  换环境/改过种子数据后需先核对 SELECT id, question FROM faq。
- today 必须写死在用例里，不能取 date.today()，否则「昨天」的期望值
  会随运行日期漂移，评测结果不可比。
"""
import argparse
import asyncio
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))
sys.stdout.reconfigure(encoding="utf-8")

EVAL_DIR = Path(__file__).resolve().parent


def load_jsonl(name: str) -> list[dict]:
    path = EVAL_DIR / name
    if not path.exists():
        raise SystemExit(f"缺少数据集：{path}")
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def pct(x: float) -> str:
    return f"{x * 100:.1f}%"


async def eval_faq(cases: list[dict]) -> dict:
    from ai import faq_retriever as fr
    from config.db_config import AsyncSessionLocal
    from crud import ai as ai_crud

    async with AsyncSessionLocal() as db:
        rows = await ai_crud.list_faq(db)
        await fr.rebuild(rows)
    print(f"[faq] 索引已重建：{fr.index_size()} 条")

    hit1 = hit3 = 0.0
    rr = 0.0
    neg_total = neg_false = 0
    details = []

    for case in cases:
        results, mode = await fr.search_faq_detailed(case["query"])
        ids = [r["id"] for r in results]
        expect = case.get("expect_ids") or []

        if expect:
            rank = next((i + 1 for i, rid in enumerate(ids) if rid in expect), None)
            hit1 += 1.0 if rank == 1 else 0.0
            hit3 += 1.0 if rank and rank <= 3 else 0.0
            rr += (1.0 / rank) if rank else 0.0
        else:
            neg_total += 1
            neg_false += 1 if ids else 0

        details.append({
            "query": case["query"], "mode": mode,
            "got": ids, "expect": expect, "note": case.get("note", ""),
        })

    pos = sum(1 for c in cases if c.get("expect_ids")) or 1
    metrics = {
        "cases": len(cases),
        "hit@1": hit1 / pos,
        "hit@3": hit3 / pos,
        "mrr": rr / pos,
        "negative_false_hit": (neg_false / neg_total) if neg_total else 0.0,
    }
    return {"metrics": metrics, "details": details}


async def eval_bookkeeping(cases: list[dict]) -> dict:
    from sqlalchemy import select

    from ai.bookkeeping_chain import parse_bookkeeping
    from config.db_config import AsyncSessionLocal
    from models.category import Category

    # 直接取全库分类名去重：按 user_id 取会依赖「那个用户恰好建过分类」，
    # 换台机器跑就空了，模型会开始瞎编分类名。
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(Category.name).distinct())).all()
    names = sorted({r[0] for r in rows if r[0]})
    print(f"[bookkeeping] 分类词表：{len(names)} 个")

    n = len(cases)
    amount_ok = date_ok = type_ok = cat_ok = full_ok = 0
    amount_n = date_n = type_n = cat_n = 0   # 各字段「实际比较过」的次数
    details = []

    for case in cases:
        try:
            parsed = await parse_bookkeeping(case["message"], case["today"], names)
        except Exception as e:
            details.append({"message": case["message"], "error": f"{type(e).__name__}: {e}"})
            continue

        exp = case["expect"]
        got_items = [it.model_dump() for it in parsed.items]
        exp_items = exp.get("items") or []

        intent_ok = parsed.intent == exp.get("intent", "bookkeeping")
        if len(got_items) != len(exp_items):
            details.append({"message": case["message"], "intent": parsed.intent,
                            "got": got_items, "expect": exp_items,
                            "note": f"条目数不一致 {len(got_items)}≠{len(exp_items)}"})
            continue

        item_all_ok = True
        for got, want in zip(got_items, exp_items):
            if "amount" in want:
                amount_n += 1
                a_ok = got["amount"] is not None and abs(got["amount"] - want["amount"]) < 0.01
                amount_ok += a_ok
                item_all_ok &= a_ok
            if "date" in want:
                date_n += 1
                d_ok = got["date"] == want["date"]
                date_ok += d_ok
                item_all_ok &= d_ok
            if "type" in want:
                type_n += 1
                t_ok = got["type"] == want["type"]
                type_ok += t_ok
                item_all_ok &= t_ok
            if "category_name" in want:
                cat_n += 1
                c_ok = got["category_name"] == want["category_name"]
                cat_ok += c_ok
                item_all_ok &= c_ok

        ok = intent_ok and item_all_ok
        full_ok += ok
        details.append({"message": case["message"], "intent": parsed.intent,
                        "got": got_items, "expect": exp_items, "pass": ok})

    # 分子分母都只按「实际比较过的字段」算：条目数不一致的用例在上方已 continue，
    # 若分母仍按全量期望字段统计，准确率会被稀释成假低。
    metrics = {
        "cases": n,
        "amount_acc": amount_ok / (amount_n or 1),
        "date_acc": date_ok / (date_n or 1),
        "type_acc": type_ok / (type_n or 1),
        "category_acc": cat_ok / (cat_n or 1),
        "overall_acc": full_ok / (n or 1),
    }
    return {"metrics": metrics, "details": details}


async def eval_kb(cases: list[dict]) -> dict:
    """L1 知识层评测（kb）：真实调用 Embedding，纯检索层打分（不走 MySQL 回表——
    回表是正确性兜底，不影响 hit@1 的检索质量评估）。

    流程：kb_corpus.jsonl → splitter 切分 → 批量 embed → memory store；
    每条用例：embed query → 向量检索 → 原始余弦阈值 → 同条目去重 → top 命中
    与 expect_titles 对比。
    """
    from config.settings import RAG_EMBEDDING_DIM, RAG_SCORE_THRESHOLD
    from rag import embedding as rag_embedding
    from rag.splitter import split_entry
    from rag.store.memory_store import MemoryVectorStore
    from rag.types import Chunk

    corpus = load_jsonl("kb_corpus.jsonl")
    store = MemoryVectorStore()
    await store.ensure(RAG_EMBEDDING_DIM)

    chunks, vectors = [], []
    for e in corpus:
        fallback = f"# {e['title']}" + chr(10) * 2 + (e.get("summary") or "")
        content = e.get("content") or fallback
        for p in split_entry(content, title=e["title"]):
            chunks.append(Chunk(
                id=f"entry:{e['id']}:{p['chunk_index']}", doc_type="kb",
                doc_id=f"entry:{e['id']}", entry_id=int(e["id"]),
                chunk_index=p["chunk_index"], content=p["content"],
                metadata={"entry_id": int(e["id"]), "title": e["title"],
                          "category": e.get("category", ""), "status": "active",
                          "chunk_index": p["chunk_index"]},
            ))
    vectors = await rag_embedding.embed_texts([c.content for c in chunks])
    await store.upsert(chunks, vectors)
    print(f"[kb] 语料已索引：{len(corpus)} 条 → {len(chunks)} chunks")

    hit1 = hit3 = 0.0
    rr = 0.0
    neg_total = neg_false = 0
    details = []

    for case in cases:
        q_vec = await rag_embedding.embed_query(case["query"])
        hits = await store.search(q_vec, top_k=10, where={"status": "active"})
        # 阈值 + 同条目去重（与 rag.retriever.search_knowledge 同口径）
        best: dict[int, float] = {}
        for h in hits:
            if h.score < RAG_SCORE_THRESHOLD:
                continue
            cur = best.get(h.entry_id)
            if cur is None or h.score > cur:
                best[h.entry_id] = h.score
        ranked_ids = [k for k, _ in sorted(best.items(), key=lambda x: x[1], reverse=True)]
        title_by_id = {int(e["id"]): e["title"] for e in corpus}
        got_titles = [title_by_id[i] for i in ranked_ids]
        expect = case.get("expect_titles") or []

        if expect:
            rank = next((i + 1 for i, t in enumerate(got_titles)
                         if t in expect), None)
            hit1 += 1.0 if rank == 1 else 0.0
            hit3 += 1.0 if rank and rank <= 3 else 0.0
            rr += (1.0 / rank) if rank else 0.0
        else:
            neg_total += 1
            neg_false += 1 if got_titles else 0

        details.append({"query": case["query"], "got": got_titles,
                        "expect": expect, "note": case.get("note", "")})

    pos = sum(1 for c in cases if c.get("expect_titles")) or 1
    metrics = {
        "cases": len(cases),
        "hit@1": hit1 / pos,
        "hit@3": hit3 / pos,
        "mrr": rr / pos,
        "negative_false_hit": (neg_false / neg_total) if neg_total else 0.0,
    }
    return {"metrics": metrics, "details": details}


def print_report(title: str, metrics: dict) -> None:
    print(f"\n=== {title} ===")
    for k, v in metrics.items():
        print(f"  {k:<22} {pct(v) if isinstance(v, float) else v}")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=["faq", "bookkeeping", "kb", "all"], default="all")
    ap.add_argument("--out", default="", help="结果写入 JSON，便于与基线对比")
    args = ap.parse_args()

    payload = {}
    if args.suite in ("faq", "all"):
        res = await eval_faq(load_jsonl("faq_cases.jsonl"))
        print_report("L1 检索", res["metrics"])
        payload["faq"] = res
    if args.suite in ("bookkeeping", "all"):
        res = await eval_bookkeeping(load_jsonl("bookkeeping_cases.jsonl"))
        print_report("L2 抽取", res["metrics"])
        payload["bookkeeping"] = res
    if args.suite in ("kb", "all"):
        res = await eval_kb(load_jsonl("kb_cases.jsonl"))
        print_report("L1 知识（kb）", res["metrics"])
        payload["kb"] = res

    if args.out:
        out = Path(args.out)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {out}")


if __name__ == "__main__":
    asyncio.run(main())
