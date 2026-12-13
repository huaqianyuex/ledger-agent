"""财务知识 RAG 包（M3）

结构（docs/AI对话模块重构方案_画像与知识RAG.md §二 / RAG向量数据库接入方案.md §4.2）：

- :mod:`rag.types`      —— Chunk / Hit 数据结构；
- :mod:`rag.store`      —— VectorStore 协议 + memory/chroma 适配器 + 工厂；
- :mod:`rag.splitter`   —— 结构感知切分（markdown 标题 → 段落 → 句子 → 硬切重叠）；
- :mod:`rag.embedding`  —— 批量向量化（维度守卫 + L2 归一化 + 指数退避重试）；
- :mod:`rag.ingest`     —— 知识条目入库（MySQL 提交 → outbox → 向量库 upsert）；
- :mod:`rag.retriever`  —— 检索编排（闸门 → 向量 → 阈值 → 回表校验 → 去重 → 注入块）。

核心原则：**MySQL 是唯一真源，向量库是派生索引**；读路径任何一步失败都降级，
绝不阻断对话主链路。
"""
