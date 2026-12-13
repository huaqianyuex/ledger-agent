"""工具注册表契约：白名单、身份字段守卫、入参校验。"""

import pytest
from pydantic import BaseModel, ValidationError

from agent import tools  # noqa: F401  （import 即注册）
from agent.registry import TOOLS, tool
from agent.tools.schemas import CreateTransactionsIn

P0 = {
    "bookkeeping.parse",
    "category.resolve",
    "ledger.create_transactions",
    "ledger.update_transaction",
    "ledger.delete_transaction",
    "ledger.query_transactions",
    "stats.monthly_summary",
    "stats.category_breakdown",
    "budget.get_status",
    "budget.upsert_monthly",
}


def test_p0_tools_registered():
    assert P0 <= set(TOOLS)


def test_no_identity_fields_in_any_schema():
    """user_id/ledger_id 只能由 RunContext 注入，不能出现在工具 Schema 里。"""
    for spec in TOOLS.values():
        fields = set(spec.input_model.model_fields)
        leaked = fields & {"user_id", "ledger_id", "userId", "ledgerId"}
        assert not leaked, f"{spec.name} leaks {leaked}"


def test_duplicate_tool_name_rejected():
    class _Args(BaseModel):
        x: int = 1

    with pytest.raises(ValueError):
        @tool("bookkeeping.parse", _Args)
        async def _dup(ctx, args):  # pragma: no cover - 注册期就失败
            return None


def test_amount_must_be_two_decimal_string():
    with pytest.raises(ValidationError):
        CreateTransactionsIn(
            items=[{"amount": "35.123", "type": 0, "categoryId": 1, "date": "2026-12-10"}],
            idempotencyKey="k1",
        )


def test_category_required():
    with pytest.raises(ValidationError):
        CreateTransactionsIn(
            items=[{"amount": "35.00", "type": 0, "date": "2026-12-10"}],
            idempotencyKey="k1",
        )