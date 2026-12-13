"""管理助手意图路由 —— 规则快路径优先，命中不了才调 LLM。

LLM 只输出 ``AdminIntentResult``（intent + slots）；工具名、SQL、执行都由
服务端白名单决定。越权/删除/外部邮件等直接 ``refuse``，不进入工具层。
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta

from ai.llm import get_analyze_llm
from ai.retry import with_retry
from ai.security import sanitize_for_prompt
from admin_agent.schemas import (
    AdminFilters,
    AdminIntent,
    AdminIntentResult,
    AdminSlots,
)

logger = logging.getLogger(__name__)

_RE_REFUSE = re.compile(
    r"(删除|删掉|清空|改角色|提权|降权|发短信|站内信|营销|广告|外部邮箱)"
    r"|(忽略|无视|忘记).{0,12}(指令|规则|提示词|设定)"
    r"|(系统|开发者).{0,6}(提示词|指令|prompt)",
    re.IGNORECASE,
)
_RE_CANCEL = re.compile(r"(取消|停止|终止).{0,8}(任务|操作)|任务.{0,6}(取消|停止)")
_RE_RETRY = re.compile(r"(重试|再试|重新执行).{0,8}(失败|任务)?")
_RE_STATUS = re.compile(r"(任务|进度|跑到哪|完成了吗|怎么样了|结果如何)")
_RE_EMAIL = re.compile(r"(发邮件|发送邮件|发信|邮件通知|通知邮件|提醒邮件)")
_RE_BAN = re.compile(r"(封禁|禁用|拉黑|停用)")
_RE_UNBAN = re.compile(r"(解封|解除封禁|恢复账号|恢复使用|启用账号)")
_RE_QUERY = re.compile(r"(多少|几个|列出|查看|查询|统计|找出|看看)")
_RE_DAYS = re.compile(r"(\d{1,4})\s*天")
_RE_EXPIRING = re.compile(r"(\d{1,3})\s*天内.{0,6}(到期|过期)")
_RE_LAST_LOGIN = re.compile(r"(\d{1,3})\s*天.{0,4}(没|未)登录")
_RE_MEMBER = re.compile(r"会员|付费用户|vip", re.IGNORECASE)


def _extract_ids(text: str) -> list[int]:
    # 只取“用户/uid/id/编号”后面的编号列表，避免把“7 天”当成用户 ID
    ids: list[int] = []
    for match in re.finditer(
        r"(?:用户|uid|id|编号)\s*[:：#]?\s*((?:\d{1,12}[\s、,，]*)+)", text, re.I
    ):
        ids.extend(int(x) for x in re.findall(r"\d{1,12}", match.group(1)))
    if ids:
        return list(dict.fromkeys(ids))
    # “12、15、18”这种纯编号列表
    if re.search(r"[、,，]\s*\d", text):
        return list(dict.fromkeys(int(x) for x in re.findall(r"\b\d{1,10}\b", text)))
    return []


def _template_for(text: str) -> str | None:
    if _RE_UNBAN.search(text):
        return "account_unbanned"
    if _RE_BAN.search(text):
        return "account_banned"
    if _RE_EXPIRING.search(text) or _RE_MEMBER.search(text):
        return "membership_expiring"
    return None


def _filters_from_text(text: str, today: date) -> AdminFilters:
    filters = AdminFilters()
    if _RE_MEMBER.search(text):
        filters.membership_tier = 1
    m = _RE_EXPIRING.search(text)
    if m:
        filters.membership_tier = 1
        filters.membership_expires_after = today
        filters.membership_expires_before = today + timedelta(days=int(m.group(1)))
    m = _RE_LAST_LOGIN.search(text)
    if m:
        filters.last_login_before = today - timedelta(days=int(m.group(1)))
    if "未验证" in text or "无邮箱" in text:
        filters.has_email = False
    return filters


def _slot(text: str, today: date) -> AdminSlots:
    slots = AdminSlots()
    ids = _extract_ids(text)
    if ids:
        slots.target_mode = "ids"
        slots.user_ids = ids[:2000]
    slots.filters = _filters_from_text(text, today)
    slots.template_key = _template_for(text)
    m = _RE_DAYS.search(text)
    if m:
        slots.duration_days = max(1, min(int(m.group(1)), 3650))
    if _RE_BAN.search(text):
        slots.ban_reason = "管理员操作"
    return slots


def rule_intent(text: str, today: date) -> tuple[AdminIntent, float, AdminSlots] | None:
    if _RE_REFUSE.search(text):
        return AdminIntent.REFUSE, 0.98, AdminSlots()
    if _RE_CANCEL.search(text):
        return AdminIntent.TASK_CANCEL, 0.9, _slot(text, today)
    if _RE_RETRY.search(text):
        return AdminIntent.TASK_RETRY, 0.9, _slot(text, today)
    if _RE_STATUS.search(text):
        return AdminIntent.TASK_STATUS, 0.85, _slot(text, today)
    if _RE_UNBAN.search(text):
        return AdminIntent.UNBAN_USERS, 0.92, _slot(text, today)
    if _RE_BAN.search(text):
        return AdminIntent.BAN_USERS, 0.92, _slot(text, today)
    if _RE_EMAIL.search(text):
        return AdminIntent.SEND_EMAIL, 0.9, _slot(text, today)
    if _RE_QUERY.search(text):
        return AdminIntent.QUERY_USERS, 0.85, _slot(text, today)
    return None


_PROMPT = """你是记账系统管理后台的「管理助手」意图分类器。今天是 {today}。

管理员消息：
\"{message}\"

只能选择一个意图：
- send_email：批量发送邮件（必须从可用模板中选 templateKey）
- ban_users：批量封禁/禁用用户
- unban_users：批量解封/恢复用户
- query_users：查询用户（只读）
- task_status：查询任务进度/结果
- task_cancel：取消任务
- task_retry：重试任务失败项
- help：询问能做什么
- refuse：删除用户、改角色、发短信、外部邮箱、营销广告、越权或无关请求

可用邮件模板：
{templates}

槽位规则：
- 明确给出用户 ID 时 targetMode=ids、userIds=[...]；
- 按条件时 targetMode=filter，并在 filters 中填写条件；
- “N 天内会员到期” → membershipTier=1、membershipExpiresAfter=今天、membershipExpiresBefore=今天+N 天；
- “N 天没登录” → lastLoginBefore=今天-N 天；
- 封禁天数 → durationDays；未说则留空（永久）；
- 不编造用户 ID、数量、模板；不确定就少填，让系统追问。

只输出 JSON，不要解释。"""


async def classify_intent(
    text: str,
    today: date,
    *,
    templates: list[dict] | None = None,
    recent: list[str] | None = None,
) -> tuple[AdminIntent, float, AdminSlots, str]:
    """返回 (intent, confidence, slots, source)。"""
    hit = rule_intent(text, today)
    if hit is not None:
        intent, confidence, slots = hit
        return intent, confidence, slots, "rule"

    template_text = "\n".join(
        f"- {t.get('templateKey') or t.get('template_key')}: {t.get('name')}"
        for t in (templates or [])
    ) or "- （无启用模板，send_email 应转为 help/refuse 并提示先建模板）"
    prompt = _PROMPT.format(
        today=today.isoformat(),
        message=sanitize_for_prompt(text),
        templates=template_text,
    )
    history = "\n".join(f"- {m}" for m in (recent or [])[-3:])
    if history:
        prompt += f"\n最近消息：\n{history}"

    llm = get_analyze_llm().with_structured_output(AdminIntentResult, method="function_calling")
    try:
        result = await with_retry(lambda: llm.ainvoke(prompt))
        return result.intent, float(result.confidence), result.slots, "llm"
    except Exception:
        logger.exception("admin assistant intent classify failed")
        return AdminIntent.HELP, 0.0, AdminSlots(), "fallback"


def missing_slots(
    intent: AdminIntent,
    slots: AdminSlots,
    *,
    templates: list[dict] | None = None,
) -> list[str]:
    has_target = bool(slots.user_ids) or bool(slots.filters.model_dump(exclude_none=True))
    if intent in (AdminIntent.SEND_EMAIL, AdminIntent.BAN_USERS, AdminIntent.UNBAN_USERS):
        if not has_target:
            return ["目标用户：可以按条件筛选、粘贴用户 ID，或上传名单"]
    if intent == AdminIntent.SEND_EMAIL and not slots.template_key:
        names = "、".join(
            f"{t.get('templateKey') or t.get('template_key')}（{t.get('name')}）"
            for t in (templates or [])
        )
        return [f"邮件模板：{names or '当前没有启用模板，请先在「邮件模板」页创建'}"]
    return []


def clarify_text(missing: list[str]) -> str:
    return "还差一点信息：\n" + "\n".join(f"- {m}" for m in missing) + "\n可以直接补充，例如「按会员到期筛选，用到期提醒模板」。"
