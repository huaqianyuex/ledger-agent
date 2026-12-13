"""VectorStore 协议 — 向量库的统一抽象（方案 §4.3）

约定：
- ``search`` 返回的 ``Hit.score`` 一律是**原始余弦**，各适配器负责换算
  （Chroma 的 cosine distance = 1 - cosine，需取反；Qdrant cosine score 直接透传）；
- ``ensure(dim)`` 在首次写入/启动时调用：collection 不存在则创建；维度与
  已有 collection 不一致时抛 ``VectorStoreError``（调用方禁用向量后端并降级）；
- 适配器内部对第三方 SDK **懒加载**——缺依赖只影响对应后端，不影响
  ``RAG_BACKEND=memory`` 的启动；
- 所有方法都应是异步的：同步 SDK（Chroma）用 ``asyncio.to_thread`` 包装。
"""


class VectorStoreError(RuntimeError):
    """向量库不可用/超时/写入失败——调用方降级或重试，不应导致对话 5xx"""


class EnsureDimMismatch(VectorStoreError):
    """向量维度与 collection 已有维度不一致（典型：换 Embedding 模型未重建）"""
