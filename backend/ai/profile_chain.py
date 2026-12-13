"""画像描述生成链 — LLM 只写一段叙述文字，数字全部来自系统快照（方案 §5.1）

职责边界（这是画像「不幻觉」的关键）：
- stats_snapshot 里的每一个数字（金额/占比/结余率）都由
  ``crud/statistics.get_range_*`` 计算并随行落库；
- LLM 的唯一职责是把快照翻译成一段友好的中文叙述，prompt 明令禁止
  新增/推算/修改任何数字；
- **本模块永不抛异常**：LLM 失败、输出为空、输出超长，一律降级为
  ``_template_description`` 模板文案（description_source=0），画像永不因
  LLM 故障缺席——称号与统计数字本来就是规则引擎产出的，与 LLM 无关。

复用 analyze 链的既有口径：``get_analyze_llm()``（temperature=0）+
``with_structured_output`` + ``ai/retry.with_retry``（指数退避）+
``record_call(KIND_PROFILE)`` 观测。模式同 ai/analyze_chain.py。
"""

import json
import logging

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ai import security as ai_security
from ai.llm import get_analyze_llm
from ai.observability import KIND_PROFILE, Timer, record_call
from ai.retry import with_retry

logger = logging.getLogger(__name__)

# 描述落库上限（列宽 VARCHAR(500)，200 字对前端展示足够且约束 LLM 发挥）
DESCRIPTION_MAX_CHARS = 200
PROMPT_VERSION = 1

PROFILE_SYSTEM = (
    "你是个人记账管理系统「小记」的财务分析师。基于系统提供的画像统计快照，"
    "写一段友好、平实的中文描述（2~3 句，不超过 120 字），概括用户的消费习惯、"
    "亮点或需要注意的地方。\n"
    "铁律：\n"
    "1. 只能引用快照中出现的数字与百分比，禁止新增、推算、约等于任何数字；\n"
    "2. 不提供投资、理财、借贷、保险建议；\n"
    "3. 不使用夸张或贬义标签（如「月光族」「剁手」），语气鼓励为主；\n"
    "4. 快照数据不足时如实说「记账数据还不多」，不要硬编。\n"
    "只输出 JSON。"
)


class _ProfileDescription(BaseModel):
    """LLM 负责的文本子集（数值字段一律由系统计算，不让模型碰）"""

    description: str = Field(description="2~3 句中文描述，不超过 120 字")


def _template_description(snapshot: dict, title_label: str) -> str:
    """模板兜底文案：全部由快照数字拼装，LLM 不可用时画像依然完整可信"""
    parts = [f"近 {snapshot['recordedDays']} 天记账 {snapshot['recordCount']} 笔"]
    if float(snapshot["totalExpense"]) > 0:
        parts.append(f"总支出 ¥{snapshot['totalExpense']}")
        top = snapshot["topCategories"]
        if top:
            parts.append(f"{top[0]['name']}占比最高（{top[0]['share']}%）")
    if snapshot["savingsRate"] is not None:
        parts.append(f"结余率 {snapshot['savingsRate']}%")
    body = "，".join(parts)
    return (f"你是「{title_label}」：{body}。"
            "记账数据还不够多，继续记录，画像会更准。")[:DESCRIPTION_MAX_CHARS]


async def generate_description(
    snapshot: dict, title_label: str, *, risk_level: str = "",
    user_id: int | None = None,
) -> tuple[str, int, str | None]:
    """生成画像描述。返回 ``(description, description_source, model)``：

    - description_source：1=LLM 生成（已 sanitize + 截断）、0=模板兜底；
    - model：LLM 成功时记录实际模型名（审计），兜底为 None；
    - **永不抛异常**——构造客户端、调用、解析任何一步失败都走模板兜底，
      调用方无需 try/except。

    ``risk_level`` 由规则引擎算出（services/profile.decide_risk），仅供模型
    行文参考，不允许它改写数字。
    """
    timer = Timer()
    try:
        base_llm = get_analyze_llm()
        model_name = getattr(base_llm, "model_name", "?")
        # method="function_calling"：glm 系模型对 json_schema/json_mode 的响应偶发
        # 包 ```` ```json ```` 围栏，langchain 的 pydantic 直解会 ValidationError
        # （实测 100% 复现）；function_calling 走 tool_calls 解析，glm-4.5 实测稳定。
        llm = base_llm.with_structured_output(_ProfileDescription, method="function_calling")
        payload = {
            "title": title_label,
            "recordedDays": snapshot["recordedDays"],
            "recordCount": snapshot["recordCount"],
            "totalIncome": snapshot["totalIncome"],
            "totalExpense": snapshot["totalExpense"],
            "savingsRate": snapshot["savingsRate"],
            "topCategories": snapshot["topCategories"][:3],
            "expenseConcentration": snapshot["expenseConcentration"],
            "riskLevel": risk_level,
        }
        _msgs = [SystemMessage(content=PROFILE_SYSTEM),
                 HumanMessage(content=json.dumps(payload, ensure_ascii=False))]
        part: _ProfileDescription = await with_retry(lambda: llm.ainvoke(_msgs))
    except Exception as e:
        record_call(KIND_PROFILE, "?", user_id,
                    timer=timer, ok=False, error=type(e).__name__)
        return _template_description(snapshot, title_label), 0, None
    record_call(KIND_PROFILE, model_name, user_id, response=part, timer=timer)

    # 落库前统一 sanitize（脱敏 + 注入过滤）并截断；空/全空白输出视为失败
    text = ai_security.sanitize(part.description).strip()[:DESCRIPTION_MAX_CHARS]
    if not text:
        return _template_description(snapshot, title_label), 0, None
    return text, 1, model_name
