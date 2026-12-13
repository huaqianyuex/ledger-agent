"""批量邮件 —— 模板渲染、变量白名单、SMTP 发送与错误分类。

安全口径：
- 模板只允许固定变量；未知变量在保存/预览阶段拒绝；
- 主题严禁 CR/LF（防邮件头注入），正文允许换行；
- 未配置 SMTP 或显式 dry-run 时只返回模拟 messageId，不声称真实送达；
- 邮箱明文只在发送瞬间从 ``users.email`` 读取，落库只存脱敏/哈希。
"""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
import uuid
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    ADMIN_EMAIL_DRY_RUN,
    SMTP_FROM,
    SMTP_FROM_NAME,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_TIMEOUT_SECONDS,
    SMTP_USE_SSL,
    SMTP_USE_TLS,
    SMTP_USER,
)
from crud import admin_assistant as admin_crud
from models.admin_assistant import AdminEmailTemplate
from models.membership import UserMembership
from models.user import User

logger = logging.getLogger(__name__)

RE_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# 全局白名单：服务端能提供的变量 + 管理员可填的业务变量
ALLOWED_VARIABLES = {
    "username",
    "nickname",
    "email",
    "reason",
    "banUntil",
    "membershipExpiresAt",
    "daysLeft",
    "operator",
    "appName",
}
ADMIN_EDITABLE_VARIABLES = {"reason"}

DEFAULT_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_key": "account_banned",
        "name": "封禁通知",
        "subject": "你的账号已被封禁",
        "body": (
            "你好 {username}：\n\n"
            "你的账号因「{reason}」已被封禁，解封时间：{banUntil}。\n"
            "如有疑问，请联系{appName}管理员。\n\n"
            "—— {appName}"
        ),
        "variables": ["username", "reason", "banUntil", "appName"],
    },
    {
        "template_key": "account_unbanned",
        "name": "解封通知",
        "subject": "你的账号已恢复使用",
        "body": (
            "你好 {username}：\n\n"
            "你的账号已解除封禁，可以重新登录{appName}。\n"
            "请遵守平台规则，避免再次被限制。\n\n"
            "—— {appName}"
        ),
        "variables": ["username", "appName"],
    },
    {
        "template_key": "membership_expiring",
        "name": "会员到期提醒",
        "subject": "你的会员即将到期",
        "body": (
            "你好 {username}：\n\n"
            "你的会员将于 {membershipExpiresAt} 到期，剩余 {daysLeft} 天。\n"
            "如需继续使用会员权益，请及时续费。\n\n"
            "—— {appName}"
        ),
        "variables": ["username", "membershipExpiresAt", "daysLeft", "appName"],
    },
]


class TemplateError(Exception):
    def __init__(self, message: str, *, code: str = "TEMPLATE_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class EmailSendError(Exception):
    def __init__(self, message: str, *, code: str, retryable: bool) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = retryable


@dataclass
class RenderResult:
    subject: str
    body: str
    missing: list[str]


def template_variables(text: str) -> list[str]:
    return sorted(set(RE_VAR.findall(text or "")))


def validate_template_text(subject: str, body: str, declared: list[str] | None = None) -> list[str]:
    """返回模板使用的变量；未知变量直接抛 TemplateError。"""
    used = template_variables(subject) + template_variables(body)
    unknown = sorted(set(used) - ALLOWED_VARIABLES)
    if unknown:
        raise TemplateError(
            f"模板包含未知变量：{', '.join(unknown)}；允许变量：{', '.join(sorted(ALLOWED_VARIABLES))}",
            code="TEMPLATE_INVALID_VARIABLE",
        )
    if declared:
        undeclared = sorted(set(used) - set(declared))
        if undeclared:
            raise TemplateError(
                f"模板使用了未声明变量：{', '.join(undeclared)}",
                code="TEMPLATE_INVALID_VARIABLE",
            )
    return sorted(set(used))


def _format_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)


def build_context(
    user: User,
    membership: UserMembership | None,
    *,
    extra: dict[str, Any] | None = None,
    operator: str | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    now = now or datetime.now()
    context: dict[str, str] = {
        "username": user.username or "",
        "nickname": user.nickname or user.username or "",
        "email": user.email or "",
        "reason": "管理员操作",
        "banUntil": "永久",
        "membershipExpiresAt": "",
        "daysLeft": "",
        "operator": operator or "管理员",
        "appName": SMTP_FROM_NAME,
    }
    if membership and membership.expires_at:
        context["membershipExpiresAt"] = membership.expires_at.strftime("%Y-%m-%d")
        delta = membership.expires_at - now
        context["daysLeft"] = str(max(0, delta.days))
    for key, value in (extra or {}).items():
        if key in ALLOWED_VARIABLES:
            context[key] = _format_value(value)
    return context


def render_template(
    subject_tpl: str,
    body_tpl: str,
    context: dict[str, str],
) -> RenderResult:
    """严格替换；缺失变量不抛错，返回 missing 供预览提示。"""
    used = set(template_variables(subject_tpl) + template_variables(body_tpl))
    missing = sorted(v for v in used if v not in context or context[v] == "")

    def _sub(text: str, *, header: bool) -> str:
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in ALLOWED_VARIABLES:
                raise TemplateError(f"未知模板变量：{key}", code="TEMPLATE_INVALID_VARIABLE")
            value = context.get(key, "")
            if header:
                value = value.replace("\r", " ").replace("\n", " ")
            return value

        return RE_VAR.sub(repl, text)

    subject = _sub(subject_tpl, header=True).strip()
    body = _sub(body_tpl, header=False)
    if "\r" in subject or "\n" in subject:
        raise TemplateError("邮件主题不能包含换行", code="TEMPLATE_INVALID_VARIABLE")
    if len(subject) > 200:
        raise TemplateError("邮件主题超过 200 字", code="TEMPLATE_INVALID_VARIABLE")
    if len(body) > 5000:
        raise TemplateError("邮件正文超过 5000 字", code="TEMPLATE_INVALID_VARIABLE")
    return RenderResult(subject=subject, body=body, missing=missing)


def _build_message(to_email: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((SMTP_FROM_NAME, SMTP_FROM))
    msg["To"] = to_email
    msg["Message-ID"] = make_msgid(domain="admin-assistant.local")
    msg.set_content(body)
    return msg


def _smtp_connect():
    if SMTP_USE_SSL:
        client = smtplib.SMTP_SSL(
            SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS,
            context=ssl.create_default_context(),
        )
    else:
        client = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS)
        if SMTP_USE_TLS:
            client.starttls(context=ssl.create_default_context())
    if SMTP_USER:
        client.login(SMTP_USER, SMTP_PASSWORD)
    return client


def _send_sync(to_email: str, subject: str, body: str) -> dict[str, Any]:
    msg = _build_message(to_email, subject, body)
    try:
        with _smtp_connect() as client:
            client.send_message(msg)
        return {"messageId": msg["Message-ID"], "dryRun": False}
    except smtplib.SMTPRecipientsRefused as exc:
        raise EmailSendError("收件人被 SMTP 拒绝", code="SMTP_PERMANENT", retryable=False) from exc
    except smtplib.SMTPAuthenticationError as exc:
        raise EmailSendError("SMTP 认证失败，请检查配置", code="SMTP_AUTH", retryable=False) from exc
    except smtplib.SMTPDataError as exc:
        code = getattr(exc, "smtp_code", 0) or 0
        retryable = 400 <= int(code) < 500
        raise EmailSendError(
            f"SMTP 数据错误（{code}）", code="SMTP_TEMPORARY" if retryable else "SMTP_PERMANENT",
            retryable=retryable,
        ) from exc
    except (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, TimeoutError, OSError) as exc:
        raise EmailSendError("SMTP 连接失败", code="SMTP_TEMPORARY", retryable=True) from exc


async def send_one(to_email: str, subject: str, body: str) -> dict[str, Any]:
    """异步发送单封；dry-run 返回模拟 messageId，调用方必须把 dryRun 透出。"""
    if ADMIN_EMAIL_DRY_RUN or not SMTP_HOST:
        return {"messageId": f"dry-run-{uuid.uuid4().hex}", "dryRun": True}
    return await asyncio.to_thread(_send_sync, to_email, subject, body)


def smtp_configured() -> bool:
    return bool(SMTP_HOST) and not ADMIN_EMAIL_DRY_RUN


async def ensure_seed_templates(db: AsyncSession) -> None:
    """幂等写入内置模板；已存在（含被编辑/停用）不覆盖。"""
    for item in DEFAULT_TEMPLATES:
        exists = await admin_crud.get_template_by_key(db, item["template_key"])
        if exists is not None:
            continue
        await admin_crud.create_template(
            db,
            admin_id=0,
            template_key=item["template_key"],
            name=item["name"],
            subject=item["subject"],
            body=item["body"],
            variables_json=item["variables"],
            is_system=1,
            status=1,
        )
