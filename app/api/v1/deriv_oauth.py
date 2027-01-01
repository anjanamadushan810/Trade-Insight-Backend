import hashlib
import hmac
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.rate_limiter import enforce_ip_rate_limit
from app.core.security import create_jwt_token, decrypt_secret, encrypt_secret, hash_fingerprint
from app.models.domain import DerivAccount, DerivApp, User
from app.schemas.auth import (
    AuthSessionOut,
    DerivAccountOut,
    DerivAppOut,
    DerivOAuthClientOut,
    DerivOAuthExchangeIn,
    DerivOAuthLinkIn,
    UserProfileOut,
)
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.deriv_server_client import authorize_deriv_token

router = APIRouter(prefix="/deriv", tags=["deriv-oauth"])
settings = get_settings()

DERIV_AUTHORIZE_URL = "https://auth.deriv.com/oauth2/auth"
DERIV_TOKEN_URL = "https://auth.deriv.com/oauth2/token"

_CONSUMED_OAUTH_TOKENS: Dict[str, float] = {}


def _prune_consumed_oauth(now: float) -> None:
    for k, exp in list(_CONSUMED_OAUTH_TOKENS.items()):
        if exp <= now:
            _CONSUMED_OAUTH_TOKENS.pop(k, None)


def issue_signed_oauth_state(ttl_seconds: int = 600) -> str:
    """Issue a short-lived HMAC-signed PKCE state token for CSRF and replay protection."""
    nonce = secrets.token_hex(16)
    exp = int(time.time()) + ttl_seconds
    payload = f"{nonce}.{exp}"
    sig = hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:24]
    return f"{payload}.{sig}"


def verify_and_consume_oauth_once(state: str, code: str) -> None:
    """Enforce single-use anti-replay on OAuth state + authorization code."""
    now = time.time()
    _prune_consumed_oauth(now)

    # Validate signed state if formatted as server-issued `nonce.exp.sig`
    parts = state.split(".")
    if len(parts) == 3:
        nonce, exp_str, sig = parts
        if not exp_str.isdigit() or int(exp_str) < int(now):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Expired OAuth PKCE state parameter.",
            )
        expected_sig = hmac.new(
            settings.JWT_SECRET_KEY.encode("utf-8"),
            f"{nonce}.{exp_str}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]
        if not hmac.compare_digest(sig, expected_sig):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid OAuth PKCE state signature.",
            )

    state_key = f"st:{hash_fingerprint(state)}"
    code_key = f"cd:{hash_fingerprint(code)}"
    if state_key in _CONSUMED_OAUTH_TOKENS or code_key in _CONSUMED_OAUTH_TOKENS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state or authorization code has already been used.",
        )
    exp_at = now + 600.0
    _CONSUMED_OAUTH_TOKENS[state_key] = exp_at
    _CONSUMED_OAUTH_TOKENS[code_key] = exp_at


def build_user_profile(user: User) -> UserProfileOut:
    now = datetime.now(timezone.utc)
    accounts_out: List[DerivAccountOut] = []
    active_acc: Optional[DerivAccountOut] = None

    for acc in user.accounts:
        expired = bool(acc.token_expires_at and acc.token_expires_at.replace(tzinfo=timezone.utc) <= now)
        needs_re = acc.needs_reconnect or expired
        item = DerivAccountOut(
            login_id=acc.login_id,
            account_type=acc.account_type,
            currency=acc.currency,
            is_active=acc.is_active,
            needs_reconnect=needs_re,
            token_expires_at=acc.token_expires_at,
        )
        accounts_out.append(item)
        if acc.is_active:
            active_acc = item

    if active_acc is None and accounts_out:
        active_acc = accounts_out[0]

    return UserProfileOut(
        id=user.id,
        deriv_user_id=user.deriv_user_id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        active_account=active_acc,
        accounts=accounts_out,
        needs_reconnect=bool(active_acc and active_acc.needs_reconnect),
    )


def issue_auth_session(user: User) -> AuthSessionOut:
    claims = {"role": user.role, "deriv_uid": user.deriv_user_id}
    access = create_jwt_token(str(user.id), token_type="access", extra_claims=claims)
    refresh = create_jwt_token(str(user.id), token_type="refresh", extra_claims=claims)
    return AuthSessionOut(
        access_token=access,
        refresh_token=refresh,
        expires_in=settings.JWT_ACCESS_EXPIRE_MINUTES * 60,
        user=build_user_profile(user),
    )


@router.get("/oauth/client", response_model=DerivOAuthClientOut)
async def get_deriv_oauth_client(db: AsyncSession = Depends(get_db)) -> DerivOAuthClientOut:
    """Return dynamic Deriv OAuth client configuration (never hardcoded in frontend)."""
    default_app = (
        await db.execute(select(DerivApp).where(DerivApp.is_default.is_(True), DerivApp.is_active.is_(True)))
    ).scalar_one_or_none()

    client_id = default_app.client_id if default_app else settings.DERIV_OAUTH_CLIENT_ID
    app_id = default_app.app_id if default_app else settings.DERIV_APP_ID
    redirect_uri = default_app.redirect_uri if default_app else settings.DERIV_OAUTH_REDIRECT_URI
    scopes = default_app.scopes if default_app else settings.DERIV_OAUTH_SCOPES

    return DerivOAuthClientOut(
        configured=bool(client_id.strip()),
        environment=settings.ENVIRONMENT,
        app_id=app_id,
        client_id=client_id,
        authorize_url=DERIV_AUTHORIZE_URL,
        redirect_uri=redirect_uri,
        scopes=scopes,
    )


@router.get("/oauth/state")
async def get_deriv_oauth_state(
    _: None = Depends(enforce_ip_rate_limit("oauth_state", 30, 60)),
) -> dict:
    """Issue a server-signed, single-use PKCE state parameter."""
    return {"state": issue_signed_oauth_state(), "expires_in": 600}


@router.get("/apps", response_model=List[DerivAppOut])
async def list_deriv_apps(db: AsyncSession = Depends(get_db)) -> List[DerivAppOut]:
    """List registered Deriv OAuth apps for multi-app / bot consent flows."""
    apps = (
        await db.execute(select(DerivApp).where(DerivApp.is_active.is_(True)).order_by(DerivApp.id.asc()))
    ).scalars().all()
    return [DerivAppOut.model_validate(a) for a in apps]


async def _exchange_code_with_deriv(
    code: str,
    code_verifier: str,
    redirect_uri: str,
    client_id: str,
    client_secret: str,
) -> dict:
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": code_verifier,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
    }
    if client_secret:
        payload["client_secret"] = client_secret

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(DERIV_TOKEN_URL, data=payload)
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Deriv OAuth token exchange failed ({resp.status_code})",
            )
        return resp.json()


@router.post("/oauth/exchange", response_model=AuthSessionOut)
async def exchange_deriv_oauth(
    body: DerivOAuthExchangeIn,
    request: Request,
    _: None = Depends(enforce_ip_rate_limit("oauth_exchange", 20, 60)),
    db: AsyncSession = Depends(get_db),
) -> AuthSessionOut:
    """Exchange Deriv PKCE auth code on backend, encrypt Deriv token, and issue Trade Insight JWT."""
    default_app = (
        await db.execute(
            select(DerivApp).where(DerivApp.is_default.is_(True), DerivApp.is_active.is_(True))
        )
    ).scalar_one_or_none()
    effective_client_id = (
        default_app.client_id.strip()
        if default_app and default_app.client_id.strip()
        else settings.DERIV_OAUTH_CLIENT_ID
    )
    effective_client_secret = (
        decrypt_secret(default_app.encrypted_client_secret)
        if default_app and default_app.encrypted_client_secret
        else settings.DERIV_OAUTH_CLIENT_SECRET
    )
    effective_app_id = (
        default_app.app_id.strip()
        if default_app and default_app.app_id.strip()
        else settings.DERIV_APP_ID
    )
    default_redirect = (
        default_app.redirect_uri.strip()
        if default_app and default_app.redirect_uri.strip()
        else settings.DERIV_OAUTH_REDIRECT_URI
    )

    if not effective_client_id:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Deriv OAuth client_id is not configured on backend yet.",
        )

    redirect_uri = body.redirect_uri or default_redirect
    allowed_uris = {settings.DERIV_OAUTH_REDIRECT_URI, default_redirect}
    db_uris = (
        await db.execute(select(DerivApp.redirect_uri).where(DerivApp.is_active.is_(True)))
    ).scalars().all()
    allowed_uris.update(db_uris)
    if redirect_uri not in allowed_uris:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Untrusted OAuth redirect_uri.",
        )

    verify_and_consume_oauth_once(body.state, body.code)

    token_data = await _exchange_code_with_deriv(
        code=body.code,
        code_verifier=body.code_verifier,
        redirect_uri=redirect_uri,
        client_id=effective_client_id,
        client_secret=effective_client_secret,
    )

    deriv_access_token = token_data.get("access_token")
    if not deriv_access_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Deriv did not return an access_token",
        )

    expires_in = int(token_data.get("expires_in", 3600))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)

    try:
        auth_info = await authorize_deriv_token(deriv_access_token, app_id=effective_app_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    deriv_uid = str(auth_info.get("user_id") or auth_info.get("loginid"))
    email = auth_info.get("email")
    fullname = auth_info.get("fullname") or deriv_uid

    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.deriv_user_id == deriv_uid)
        )
    ).scalar_one_or_none()

    if user and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is suspended",
        )

    if not user:
        user = User(deriv_user_id=deriv_uid, email=email, display_name=fullname)
        db.add(user)
        await db.flush()
    else:
        user.email = email or user.email
        user.display_name = fullname or user.display_name
        user.last_login_at = datetime.now(timezone.utc)

    enc_token = encrypt_secret(deriv_access_token)
    account_list = auth_info.get("account_list") or [
        {
            "loginid": auth_info.get("loginid"),
            "currency": auth_info.get("currency", "USD"),
            "is_virtual": auth_info.get("is_virtual", 1),
        }
    ]

    existing_by_login = {acc.login_id: acc for acc in user.accounts}
    current_login_id = str(auth_info.get("loginid") or account_list[0].get("loginid"))

    for item in account_list:
        lid = str(item.get("loginid"))
        if not lid or item.get("is_disabled"):
            continue
        acc_type = "demo" if item.get("is_virtual") else "real"
        ccy = str(item.get("currency") or "USD")
        if lid in existing_by_login:
            acc = existing_by_login[lid]
            acc.account_type = acc_type
            acc.currency = ccy
            acc.encrypted_oauth_token = enc_token
            acc.token_expires_at = expires_at
            acc.needs_reconnect = False
            acc.is_active = lid == current_login_id
        else:
            db.add(
                DerivAccount(
                    user_id=user.id,
                    login_id=lid,
                    account_type=acc_type,
                    currency=ccy,
                    encrypted_oauth_token=enc_token,
                    token_expires_at=expires_at,
                    needs_reconnect=False,
                    is_active=lid == current_login_id,
                )
            )

    await record_audit_event(
        db,
        user_id=user.id,
        action="oauth.exchange",
        resource_type="user",
        resource_id=str(user.id),
        account_login_id=current_login_id,
        detail={"linked_accounts": len(account_list)},
    )
    await db.commit()
    user = (
        await db.execute(select(User).options(selectinload(User.accounts)).where(User.id == user.id))
    ).scalar_one()
    return issue_auth_session(user)


@router.post("/oauth/link", response_model=UserProfileOut)
async def link_active_deriv_account(
    body: DerivOAuthLinkIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserProfileOut:
    """Select which linked Deriv Demo or Real account is active for the user."""
    target = next((acc for acc in user.accounts if acc.login_id == body.login_id), None)
    if not target:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Account {body.login_id} is not linked to this user",
        )
    for acc in user.accounts:
        acc.is_active = acc.login_id == body.login_id
    await record_audit_event(
        db,
        user_id=user.id,
        action="oauth.link_account",
        resource_type="deriv_account",
        resource_id=target.login_id,
        account_login_id=target.login_id,
        ip_address=extract_client_ip(request),
        detail={"account_type": target.account_type},
    )
    await db.commit()
    refreshed = (
        await db.execute(select(User).options(selectinload(User.accounts)).where(User.id == user.id))
    ).scalar_one()
    return build_user_profile(refreshed)


@router.post("/oauth/demo-session", response_model=AuthSessionOut)
async def create_dev_sandbox_session(
    request: Request,
    _: None = Depends(enforce_ip_rate_limit("demo_session", 40, 60)),
    db: AsyncSession = Depends(get_db),
) -> AuthSessionOut:
    """
    Development-only sandbox session so UI, account switching, and Tier-B WebSockets
    can be tested end-to-end before a real Deriv App ID / OAuth Client ID is configured.
    """
    if settings.ENVIRONMENT.strip().lower() != "development":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sandbox demo session is disabled outside development",
        )

    sandbox_uid = "SANDBOX_TRADER_01"
    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.deriv_user_id == sandbox_uid)
        )
    ).scalar_one_or_none()

    if user and not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Sandbox account is suspended",
        )

    expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    if not user:
        user = User(
            deriv_user_id=sandbox_uid,
            email="sandbox@tradeinsight.local",
            display_name="Sandbox Trader",
            role="user",
        )
        db.add(user)
        await db.flush()
        db.add(
            DerivAccount(
                user_id=user.id,
                login_id="VRTC9001245",
                account_type="demo",
                currency="USD",
                encrypted_oauth_token=encrypt_secret("sandbox-demo-token"),
                token_expires_at=expires_at,
                needs_reconnect=False,
                is_active=True,
                sandbox_balance=10000.00,
            )
        )
        db.add(
            DerivAccount(
                user_id=user.id,
                login_id="CR4408812",
                account_type="real",
                currency="USD",
                encrypted_oauth_token=encrypt_secret("sandbox-real-token"),
                token_expires_at=expires_at,
                needs_reconnect=False,
                is_active=False,
                sandbox_balance=250.00,
            )
        )
    await record_audit_event(
        db,
        user_id=user.id,
        action="auth.demo_session",
        resource_type="user",
        resource_id=str(user.id),
        ip_address=extract_client_ip(request),
        detail={"environment": settings.ENVIRONMENT},
    )
    await db.commit()
    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.id == user.id)
        )
    ).scalar_one()

    return issue_auth_session(user)
