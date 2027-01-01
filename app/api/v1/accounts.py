from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.deriv_oauth import build_user_profile
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.security import decrypt_secret
from app.models.domain import User
from app.schemas.auth import DerivAccountOut, DerivOAuthLinkIn, UserProfileOut
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.bot_engine import bot_engine
from app.services.deriv_server_client import DerivAuthError, fetch_deriv_balance_snapshot
from app.ws.connection_manager import ws_manager

router = APIRouter(prefix="/accounts", tags=["accounts"])


@router.get("", response_model=List[DerivAccountOut])
async def list_accounts(user: User = Depends(get_current_user)) -> List[DerivAccountOut]:
    return build_user_profile(user).accounts


@router.post("/switch", response_model=UserProfileOut)
async def switch_account(
    body: DerivOAuthLinkIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserProfileOut:
    target = next((acc for acc in user.accounts if acc.login_id == body.login_id), None)
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account {body.login_id} not found",
        )
    for acc in user.accounts:
        acc.is_active = acc.login_id == body.login_id
    await record_audit_event(
        db,
        user_id=user.id,
        action="account.switch",
        resource_type="deriv_account",
        resource_id=target.login_id,
        account_login_id=target.login_id,
        ip_address=extract_client_ip(request),
        detail={"account_type": target.account_type, "currency": target.currency},
    )
    await db.commit()
    refreshed = (
        await db.execute(select(User).options(selectinload(User.accounts)).where(User.id == user.id))
    ).scalar_one()

    token_plain = decrypt_secret(target.encrypted_oauth_token) if target.encrypted_oauth_token else ""
    is_sandbox = token_plain.startswith("sandbox-")
    if is_sandbox:
        balance_val = await bot_engine.get_sandbox_balance_db(db, target)
        needs_re = target.needs_reconnect
    elif not token_plain:
        balance_val = 0.0
        needs_re = True
        if not target.needs_reconnect:
            target.needs_reconnect = True
            await db.commit()
    else:
        try:
            snap = await fetch_deriv_balance_snapshot(token_plain)
            balance_val = float(snap.get("balance", 0.0))
            needs_re = False
            if target.needs_reconnect:
                target.needs_reconnect = False
                await db.commit()
        except DerivAuthError:
            balance_val = 0.0
            needs_re = True
            target.needs_reconnect = True
            await db.commit()
        except ValueError:
            balance_val = 0.0
            needs_re = target.needs_reconnect

    await ws_manager.send_user_event(
        "positions",
        user.id,
        {
            "type": "account_snapshot",
            "login_id": target.login_id,
            "account_type": target.account_type,
            "currency": target.currency,
            "balance": balance_val,
            "needs_reconnect": needs_re,
            "sandbox": is_sandbox,
        },
    )
    await ws_manager.emit_console_log(
        user.id,
        f"Switched active account to {target.login_id} ({target.account_type.upper()} · {target.currency})",
        level="info",
        category="system",
    )
    return build_user_profile(refreshed)
