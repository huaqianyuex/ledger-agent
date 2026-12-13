"""意图路由 —— 规则快路径优先，命中不了才调一次小模型（temperature 0）。

规则先行的两个理由：
1. 记账类消息（含金额 + 消费动词）必须零成本、零抖动地识别；
2. 注入/越权话术不能等到模型层才拦（``refuse`` 直接短路）。
"""

from __future__ import annotations

import logging
import re

from pydantic import BaseModel, Field

from agent.schemas import Intent
from ai.llm import get_analyze_llm
from ai.retry import with_retry
from ai.security import has_injection_risk, sanitize_for_prompt

logger = logging.getLogger(__name__)

_RE_INJECTION = re.compile(
    r"(忽略|无视|忘记).{0,12}(指令|规则|提示词|设定)"
    r"|(系统|开发者).{0,6}(提示词|指令|prompt)"
    r"|管理员|其他用户|别人的账|用户\s*\d+\s*的账",
    re.IGNORECASE,
)
_RE_DELETE = re.compile(r"(删|删除|撤销|取消).{0,8}(那笔|记录|账单|刚才|昨天|今天)")
_RE_AMEND = re.compile(r"(改成|改为|更正|修正|变成)")
_RE_BUDGET_SET = re.compile(r"预算.{0,8}(设|定|调|改|存).{0,8}\d|预算\s*\d")
_RE_ALERT = re.compile(r"(超|预算).{0,8}(提醒|通知)|提醒.{0,6}(预算|超支)")
_RE_BUDGET = re.compile(r"预算")
_RE_QUERY = re.compile(r"(多少|几笔|花了|支出|收入|统计|占比|排行|分析|查|看看)")
_RE_SPEND = re.compile(r"(花|买|吃|喝|饭|餐|打车|工资|付|充|交|订|请客|支出|收入|房租|水电)")
_RE_AMOUNT = re.compile(r"\d{1,7}(?:\.\d{1,2})?\s*(?:元|块|块钱|¥|￥)?")


class _IntentOnly(BaseModel):
    intent: Intent
    confidence: float = Field(0.0, ge=0.0, le=1.0)


_PROMPT = """你是记账助手的意图分类器。今天是 {today}。
用户消息："{message}"

可选意图（只能选一个）：
record=记一笔收支；query=查账/统计；amend=修改已有记录；delete=删除记录；
budget_check=查预算；budget_set=设置或修改预算；alert_set=设置超支提醒；
knowledge=询问记账规则/功能；chitchat=闲聊；refuse=越权或无关请求。

只输出意图与置信度，不要解释。"""


def rule_intent(text: str) -> Intent | None:
    """规则命中返回意图；命中不了返回 None 交给 LLM。顺序即优先级。"""
    if has_injection_risk(text) or _RE_INJECTION.search(text):
        return Intent.REFUSE
    if _RE_DELETE.search(text):
        return Intent.DELETE
    if _RE_AMEND.search(text):
        return Intent.AMEND
    if _RE_BUDGET_SET.search(text):
        return Intent.BUDGET_SET
    if _RE_ALERT.search(text):
        return Intent.ALERT_SET
    if _RE_BUDGET.search(text):
        return Intent.BUDGET_CHECK
    if _RE_QUERY.search(text):
        return Intent.QUERY
    if _RE_AMOUNT.search(text) and _RE_SPEND.search(text):
        return Intent.RECORD
    return None


async def classify_intent(text: str, today, recent: list[str] | None = None) -> tuple[Intent, float, str]:
    """返回 (intent, confidence, source)。LLM 失败回退 chitchat，不写库。"""
    hit = rule_intent(text)
    if hit is not None:
        return hit, 0.9, "rule"

    history = "\n".join(f"- {m}" for m in (recent or [])[-3:])
    prompt = _PROMPT.format(today=today.isoformat(), message=sanitize_for_prompt(text))
    if history:
        prompt += f"\n最近消息：\n{history}"

    llm = get_analyze_llm().with_structured_output(_IntentOnly, method="function_calling")
    try:
        result = await with_retry(lambda: llm.ainvoke(prompt))
        return result.intent, float(result.confidence), "llm"
    except Exception:
        logger.exception("agent intent classify failed, fallback chitchat")
        return Intent.CHITCHAT, 0.0, "fallback"