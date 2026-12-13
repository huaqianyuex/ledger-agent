"""VectorStore 工厂 + 进程内单例（RAG_BACKEND 切换）

- ``memory``：默认，进程内（不持久化，回滚/开发用）；
- ``chroma``：持久化，仅单进程（多实例禁止，见 chroma_store 模块注释）；
- ``qdrant``：P2 预留（未实现时抛 VectorStoreError，不影响其它后端）。

单例在进程生命周期内复用；``reset_store()`` 供测试与「换 collection 重建」使用。
"""

import logging

from rag.store.base import VectorStoreError

logger = logging.getLogger(__name__)

_store = None


def get_store():
    """按 RAG_BACKEND 返回向量后端单例。未配置/未知后端回落 memory 并告警。"""
    global _store
    if _store is not None:
        return _store
    from config.settings import RAG_BACKEND

    if RAG_BACKEND == "chroma":
        from config.settings import RAG_COLLECTION
        from config.settings import _BASE_DIR  # 复用项目根锚定，避免 CWD 漂移
        import os

        persist_dir = os.getenv("CHROMA_PERSIST_DIR",
                                str(_BASE_DIR / "data" / "chroma"))
        from rag.store.chroma_store import ChromaVectorStore

        _store = ChromaVectorStore(path=persist_dir, collection=RAG_COLLECTION)
    elif RAG_BACKEND == "qdrant":
        raise VectorStoreError("qdrant 后端为 P2 预留，尚未实现")
    else:
        if RAG_BACKEND != "memory":
            logger.warning("未知 RAG_BACKEND=%s，回落 memory", RAG_BACKEND)
        from rag.store.memory_store import MemoryVectorStore

        _store = MemoryVectorStore()
    return _store


def reset_store() -> None:
    """丢弃单例（测试/重建后使用）。下次 get_store() 按当前配置重建。"""
    global _store
    _store = None
