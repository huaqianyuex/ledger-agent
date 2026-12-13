"""计划模板 —— 写操作只走固定步骤，不让模型自由 ReAct。

计划只表达"要调用哪些工具"，动态参数由编排器按上一步结果填充；任何计划
在执行前都会做静态校验（工具已登记、步数不超限）。
"""

from __future__ import annotations

from agent.registry import TOOLS
from agent.schemas import Intent
from config.settings import AGENT_MAX_STEPS, AGENT_MAX_TOOL_CALLS

PLANS: dict[Intent, list[str]] = {
    Intent.RECORD: ["bookkeeping.parse", "category.resolve", "ledger.create_transactions"],
    Intent.QUERY: ["stats.monthly_summary"],
    Intent.AMEND: ["ledger.query_transactions", "ledger.update_transaction"],
    Intent.DELETE: ["ledger.query_transactions", "ledger.delete_transaction"],
    Intent.BUDGET_CHECK: ["budget.get_status"],
    Intent.BUDGET_SET: ["budget.get_status", "budget.upsert_monthly"],
    Intent.ALERT_SET: ["budget.get_status"],
    Intent.KNOWLEDGE: [],
    Intent.CHITCHAT: [],
    Intent.REFUSE: [],
}


def build(intent: Intent | str) -> list[str]:
    intent = Intent(intent) if not isinstance(intent, Intent) else intent
    return list(PLANS.get(intent, []))


def validate(steps: list[str]) -> None:
    if len(steps) > AGENT_MAX_STEPS:
        raise ValueError(f"plan has {len(steps)} steps, limit {AGENT_MAX_STEPS}")
    if len(steps) > AGENT_MAX_TOOL_CALLS:
        raise ValueError("plan exceeds tool call budget")
    unknown = [s for s in steps if s not in TOOLS]
    if unknown:
        raise ValueError(f"plan references unregistered tools: {unknown}")