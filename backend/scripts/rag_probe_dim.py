"""C4 实测：EMBEDDING_MODEL 真实返回维度（方案 §〇 C4 / §六）

用法（项目根目录）：
    python scripts/rag_probe_dim.py

只调一次 Embedding（成本可忽略），打印模型名与维度。RAG_EMBEDDING_DIM 必须
与实测值一致——collection 的 size 与向量维度强绑定，不一致时启动会禁用向量
后端并降级关键词检索。
"""
import asyncio
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
sys.stdout.reconfigure(encoding="utf-8")


async def main() -> None:
    from ai.llm import get_embeddings
    from config.settings import EMBEDDING_MODEL, LLM_TIMEOUT_SECONDS

    emb = get_embeddings()
    print(f"EMBEDDING_MODEL = {EMBEDDING_MODEL}")
    print(f"base_url        = {emb.openai_api_base}")
    print(f"timeout         = {LLM_TIMEOUT_SECONDS}s")
    vec = await emb.aembed_query("维度实测：预算怎么设置")
    print(f"实际维度        = {len(vec)}")
    print(f"前 5 维         = {vec[:5]}")

    # 批量入口才是 rag/embedding.py 实际走的路径（RAG_EMBED_BATCH 默认 32 条一批）。
    # 部分兼容网关只接受单条 input，批量会 400 —— 那种情况必须把 RAG_EMBED_BATCH
    # 降到 1，否则知识库入库会在第一批就整批失败。
    batch = ["预算怎么设置", "本月超支了怎么办", "怎么导出账单"]
    vecs = await emb.aembed_documents(batch)
    dims = {len(v) for v in vecs}
    print(f"批量调用        = {len(batch)} 条 → 返回 {len(vecs)} 条，维度集合 {sorted(dims)}")

    print(f"\n→ 请将 .env 中 RAG_EMBEDDING_DIM 设为 {len(vec)}")


if __name__ == "__main__":
    asyncio.run(main())
