"""目标解析 —— 条件筛选 / 粘贴 ID / CSV 名单。

安全边界：
- 所有条件都由服务端白名单字段构造，LLM 不能拼 SQL；
- 写操作强制 ``role=0``，管理员/自己由预览阶段再次排除；
- ``keyword`` 走 ``escape_like``，``%``/``_`` 不会被当成通配符；
- 筛选先 count，命中超过 ``ADMIN_ASSISTANT_MAX_SCAN_USERS`` 时不截断、直接拒绝。
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import (
    ADMIN_ASSISTANT_MAX_SCAN_USERS,
    ADMIN_ASSISTANT_MAX_UNBAN_TARGETS,
    ADMIN_ASSISTANT_MAX_BAN_TARGETS,
    ADMIN_ASSISTANT_MAX_EMAIL_TARGETS,
)
from models.admin_assistant import UserBan
from models.membership import UserMembership
from models.user import User
from utils.security import escape_like

RE_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
RE_DIGITS = re.compile(r"\d+")

_ALLOWED_FILTERS = {
    "keyword",
    "status",
    "role",
    "hasEmail",
    "membershipTier",
    "membershipExpiresAfter",
    "membershipExpiresBefore",
    "registeredFrom",
    "registeredTo",
    "lastLoginBefore",
    "bannedAfter",
    "bannedBefore",
    "banReasonKeyword",
    "banExpiresBefore",
}


@dataclass
class TargetResolution:
    users: list[User]
    matched_count: int
    scan_limited: bool = False
    exclusions: dict[str, int] = field(default_factory=dict)
    invalid_samples: list[str] = field(default_factory=list)


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_filters(raw: dict[str, Any] | None) -> dict[str, Any]:
    """只保留白名单字段并做类型归一化；未知字段静默丢弃。"""
    raw = raw or {}
    out: dict[str, Any] = {}
    for key in _ALLOWED_FILTERS:
        if key not in raw:
            continue
        value = raw[key]
        if value is None or value == "":
            continue
        if key in {
            "membershipExpiresAfter", "membershipExpiresBefore",
            "registeredFrom", "registeredTo", "lastLoginBefore",
            "bannedAfter", "bannedBefore", "banExpiresBefore",
        }:
            parsed = _as_date(value)
            if parsed is not None:
                out[key] = parsed
        elif key in {"status", "role", "membershipTier"}:
            parsed = _as_int(value)
            if parsed is not None:
                out[key] = parsed
        elif key in {"hasEmail"}:
            if isinstance(value, bool):
                out[key] = value
            elif str(value).lower() in ("true", "1", "yes"):
                out[key] = True
            elif str(value).lower() in ("false", "0", "no"):
                out[key] = False
        else:
            text = str(value).strip()
            if text:
                out[key] = text[:100]
    return out


def _start_of_day(value: date) -> datetime:
    return datetime.combine(value, time.min)


def _end_of_day(value: date) -> datetime:
    return datetime.combine(value, time.max)


def _membership_exists(*conditions):
    return exists(
        select(1).where(
            UserMembership.user_id == User.id,
            UserMembership.tier == 1,
            *conditions,
        )
    )


def _ban_exists(*conditions):
    return exists(
        select(1).where(
            UserBan.user_id == User.id,
            UserBan.status == 1,
            *conditions,
        )
    )


def build_conditions(filters: dict[str, Any], action: str) -> list[Any]:
    """按动作构造 SQL 条件。action ∈ email_send/user_ban/user_unban/query。"""
    conditions: list[Any] = []

    # 写操作永远不碰管理员；查询允许显式 role 过滤
    if action in ("email_send", "user_ban", "user_unban"):
        conditions.append(User.role == 0)
    elif "role" in filters:
        conditions.append(User.role == filters["role"])

    if action == "user_ban":
        conditions.append(User.status == 1)
    elif action == "user_unban":
        conditions.append(User.status == 0)
    elif "status" in filters:
        conditions.append(User.status == filters["status"])

    keyword = filters.get("keyword")
    if keyword:
        pattern = f"%{escape_like(keyword)}%"
        conditions.append(
            or_(
                User.username.like(pattern, escape="\\"),
                User.nickname.like(pattern, escape="\\"),
            )
        )

    if filters.get("hasEmail"):
        conditions.append(User.email.is_not(None))
        conditions.append(User.email != "")

    tier = filters.get("membershipTier")
    if tier == 1:
        conditions.append(_membership_exists(UserMembership.expires_at > func.now()))
    elif tier == 0:
        conditions.append(
            ~exists(
                select(1).where(
                    UserMembership.user_id == User.id,
                    UserMembership.tier == 1,
                    UserMembership.expires_at > func.now(),
                )
            )
        )

    if filters.get("membershipExpiresAfter"):
        conditions.append(
            _membership_exists(
                UserMembership.expires_at >= _start_of_day(filters["membershipExpiresAfter"])
            )
        )
    if filters.get("membershipExpiresBefore"):
        conditions.append(
            _membership_exists(
                UserMembership.expires_at <= _end_of_day(filters["membershipExpiresBefore"])
            )
        )

    if filters.get("registeredFrom"):
        conditions.append(User.created_at >= _start_of_day(filters["registeredFrom"]))
    if filters.get("registeredTo"):
        conditions.append(User.created_at <= _end_of_day(filters["registeredTo"]))
    if filters.get("lastLoginBefore"):
        conditions.append(
            or_(
                User.last_login_at.is_(None),
                User.last_login_at < _start_of_day(filters["lastLoginBefore"]),
            )
        )

    if filters.get("bannedAfter"):
        conditions.append(_ban_exists(UserBan.created_at >= _start_of_day(filters["bannedAfter"])))
    if filters.get("bannedBefore"):
        conditions.append(_ban_exists(UserBan.created_at <= _end_of_day(filters["bannedBefore"])))
    if filters.get("banReasonKeyword"):
        pattern = f"%{escape_like(filters['banReasonKeyword'])}%"
        conditions.append(_ban_exists(UserBan.reason.like(pattern, escape="\\")))
    if filters.get("banExpiresBefore"):
        conditions.append(
            _ban_exists(UserBan.expires_at.is_not(None),
                        UserBan.expires_at <= _end_of_day(filters["banExpiresBefore"]))
        )
    return conditions


def action_limit(action: str) -> int:
    if action == "email_send":
        return ADMIN_ASSISTANT_MAX_EMAIL_TARGETS
    if action == "user_ban":
        return ADMIN_ASSISTANT_MAX_BAN_TARGETS
    if action == "user_unban":
        return ADMIN_ASSISTANT_MAX_UNBAN_TARGETS
    return ADMIN_ASSISTANT_MAX_SCAN_USERS


async def resolve_by_filters(
    db: AsyncSession, filters: dict[str, Any], action: str
) -> TargetResolution:
    conditions = build_conditions(filters, action)
    matched = int(
        (
            await db.execute(select(func.count(User.id)).where(*conditions))
        ).scalar_one()
    )
    if matched > ADMIN_ASSISTANT_MAX_SCAN_USERS:
        return TargetResolution(users=[], matched_count=matched, scan_limited=True)

    rows = (
        await db.execute(
            select(User)
            .where(*conditions)
            .order_by(User.id.asc())
            .limit(ADMIN_ASSISTANT_MAX_SCAN_USERS)
        )
    ).scalars().all()
    return TargetResolution(users=list(rows), matched_count=matched)


async def resolve_by_ids(db: AsyncSession, user_ids: list[int]) -> TargetResolution:
    """按 ID 解析，保持输入顺序并去重。"""
    ordered = list(dict.fromkeys(int(i) for i in user_ids if int(i) > 0))
    if not ordered:
        return TargetResolution(users=[], matched_count=0)
    rows = (
        await db.execute(select(User).where(User.id.in_(ordered)))
    ).scalars().all()
    by_id = {u.id: u for u in rows}
    users = [by_id[i] for i in ordered if i in by_id]
    return TargetResolution(users=users, matched_count=len(users))


async def resolve_by_usernames(
    db: AsyncSession, usernames: list[str]
) -> TargetResolution:
    cleaned = list(dict.fromkeys(u.strip() for u in usernames if u and u.strip()))
    if not cleaned:
        return TargetResolution(users=[], matched_count=0)
    rows = (
        await db.execute(select(User).where(User.username.in_(cleaned)))
    ).scalars().all()
    by_name = {u.username: u for u in rows}
    users = [by_name[name] for name in cleaned if name in by_name]
    missing = [name for name in cleaned if name not in by_name]
    return TargetResolution(
        users=users, matched_count=len(users), invalid_samples=missing[:20]
    )


async def resolve_upload_batch(
    db: AsyncSession, admin_id: int, batch_id: str
) -> TargetResolution:
    from crud import admin_assistant as admin_crud

    batch = await admin_crud.get_upload_batch(db, batch_id)
    if batch is None or batch.admin_id != admin_id:
        return TargetResolution(users=[], matched_count=0, invalid_samples=["批次不存在"])
    if batch.expires_at < datetime.now():
        return TargetResolution(users=[], matched_count=0, invalid_samples=["批次已过期"])
    payload = dict(batch.payload_json or {})
    by_ids = await resolve_by_ids(db, [int(x) for x in payload.get("userIds") or []])
    by_names = await resolve_by_usernames(db, [str(x) for x in payload.get("usernames") or []])
    merged = {u.id: u for u in by_ids.users}
    merged.update({u.id: u for u in by_names.users})
    users = list(merged.values())
    return TargetResolution(
        users=users,
        matched_count=len(users),
        invalid_samples=(by_ids.invalid_samples + by_names.invalid_samples)[:20],
    )


def parse_ids_text(text: str) -> list[int]:
    """从自然语言/粘贴文本提取正整数 ID。"""
    return list(dict.fromkeys(int(x) for x in RE_DIGITS.findall(text or "")))


@dataclass
class UploadParseResult:
    user_ids: list[int]
    usernames: list[str]
    invalid_samples: list[str]
    duplicate_count: int
    total_rows: int


def parse_upload_bytes(content: bytes) -> UploadParseResult:
    """解析 CSV/TXT 名单。

    支持：
    - 表头 ``userId``/``user_id``/``id`` 或 ``username``/``user``；
    - 无表头：纯数字行按 ID，其他按用户名；
    - UTF-8 BOM、空行、重复行。
    """
    text = content.decode("utf-8-sig", errors="replace")
    if not text.strip():
        return UploadParseResult([], [], [], 0, 0)

    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader if row and any((c or "").strip() for c in row)]
    if not rows:
        return UploadParseResult([], [], [], 0, 0)

    header = [c.strip().lower() for c in rows[0]]
    has_header = any(
        h in {"userid", "user_id", "id", "username", "user", "name"} for h in header
    )
    id_col = next((i for i, h in enumerate(header) if h in {"userid", "user_id", "id"}), None)
    name_col = next(
        (i for i, h in enumerate(header) if h in {"username", "user", "name"}), None
    )
    data_rows = rows[1:] if has_header else rows

    ids: list[int] = []
    names: list[str] = []
    invalid: list[str] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    duplicates = 0

    for row in data_rows:
        raw = ""
        if has_header:
            if id_col is not None and id_col < len(row):
                raw = (row[id_col] or "").strip()
            elif name_col is not None and name_col < len(row):
                raw = (row[name_col] or "").strip()
        else:
            raw = (row[0] or "").strip() if row else ""
        if not raw:
            continue
        if raw.isdigit():
            value = int(raw)
            if value <= 0:
                invalid.append(raw)
            elif value in seen_ids:
                duplicates += 1
            else:
                seen_ids.add(value)
                ids.append(value)
        else:
            if len(raw) > 50 or any(ch.isspace() for ch in raw):
                invalid.append(raw[:50])
            elif raw in seen_names:
                duplicates += 1
            else:
                seen_names.add(raw)
                names.append(raw)

    return UploadParseResult(ids, names, invalid[:20], duplicates, len(data_rows))


def mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    local, domain = email.split("@", 1)
    if not domain:
        return None
    if len(local) <= 1:
        masked_local = "*"
    else:
        masked_local = local[0] + "***"
    return f"{masked_local}@{domain}"


def hash_email(email: str | None) -> str | None:
    if not email:
        return None
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()


def is_valid_email(email: str | None) -> bool:
    return bool(email and RE_EMAIL.match(email.strip()))


def dedup_by_email(users: list[User]) -> tuple[list[User], dict[int, str]]:
    """同一邮箱只保留第一个；返回 (保留用户, {被排除用户ID: 原因})。"""
    seen: dict[str, int] = {}
    kept: list[User] = []
    excluded: dict[int, str] = {}
    for user in users:
        email = (user.email or "").strip().lower()
        if not email:
            kept.append(user)
            continue
        if email in seen:
            excluded[user.id] = "DUPLICATE_EMAIL"
            continue
        seen[email] = user.id
        kept.append(user)
    return kept, excluded


def ban_expires_at(duration_days: int | None, now: datetime | None = None) -> datetime | None:
    if not duration_days:
        return None
    now = now or datetime.now()
    return now + timedelta(days=int(duration_days))
