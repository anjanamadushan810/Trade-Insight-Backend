import json
from typing import Any, Dict, Optional

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import AuditLog


def extract_client_ip(request: Optional[Request]) -> Optional[str]:
    """Extract client IP while handling optional reverse-proxy X-Forwarded-For cleanly."""
    if not request:
        return None
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host[:64] if request.client else None


async def record_audit_event(
    db: AsyncSession,
    *,
    action: str,
    resource_type: str,
    user_id: Optional[int] = None,
    resource_id: Optional[str] = None,
    account_login_id: Optional[str] = None,
    ip_address: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    commit: bool = False,
) -> AuditLog:
    """Append an immutable security/financial audit entry without leaking raw secrets."""
    row = AuditLog(
        user_id=user_id,
        action=action[:64],
        resource_type=resource_type[:48],
        resource_id=str(resource_id)[:64] if resource_id is not None else None,
        account_login_id=account_login_id[:64] if account_login_id else None,
        ip_address=ip_address[:64] if ip_address else None,
        detail_json=json.dumps(detail or {}, separators=(",", ":"), default=str),
    )
    db.add(row)
    if commit:
        await db.commit()
    return row
