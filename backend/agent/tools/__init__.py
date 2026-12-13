"""工具包 —— import 即注册。

编排器只按名字调用 registry 里登记过的工具；任何新增工具都必须在这里
被 import 到，否则 planner 的静态校验会直接拒绝计划。
"""

from agent.tools import analysis, bookkeeping, budget, ledger, stats  # noqa: F401

__all__ = ["analysis", "bookkeeping", "budget", "ledger", "stats"]