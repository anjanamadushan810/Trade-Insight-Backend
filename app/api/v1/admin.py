import csv
import io
import json
from collections import defaultdict
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.bots import _to_session_out
from app.api.v1.copy_trading import SPARKLINES
from app.api.v1.deriv_oauth import issue_auth_session
from app.api.v1.trades import _to_trade_out
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_admin_user
from app.core.rate_limiter import enforce_ip_rate_limit
from app.core.security import decrypt_secret, encrypt_secret, verify_password
from app.core.seed import REMOVED_BOT_SLUGS
from app.models.domain import (
    AuditLog,
    BotCatalogItem,
    BotPreset,
    BotSession,
    CopyStrategy,
    CopySubscription,
    DerivAccount,
    DerivApp,
    PlatformAnnouncement,
    SiteSetting,
    TradeLog,
    User,
)
from app.schemas.admin import (
    AdminActionReasonIn,
    AdminAnnouncementCreateIn,
    AdminAnnouncementOut,
    AdminAnnouncementUpdateIn,
    AdminAuditLogOut,
    AdminAuditLogsListOut,
    AdminBotCatalogOut,
    AdminBotCatalogReorderIn,
    AdminBotCatalogUpdateIn,
    AdminBotMetricOut,
    AdminBotPresetCreateIn,
    AdminBotPresetOut,
    AdminBotPresetUpdateIn,
    AdminBotSessionOut,
    AdminCopyStrategyCreateIn,
    AdminCopyStrategyOut,
    AdminCopyStrategyUpdateIn,
    AdminCopySubscriptionOut,
    AdminDerivAccountOut,
    AdminDerivAppCreateIn,
    AdminDerivAppOut,
    AdminDerivAppUpdateIn,
    AdminGuardrailsOut,
    AdminGuardrailsUpdateIn,
    AdminKillSwitchIn,
    AdminKillSwitchOut,
    AdminLoginIn,
    AdminMaintenanceToggleIn,
    AdminOverviewOut,
    AdminSandboxBalancePatchIn,
    AdminTradeLogOut,
    AdminTradesListOut,
    AdminUser360Out,
    AdminUserRolePatchIn,
    AdminUsersListOut,
    AdminUserStatusPatchIn,
    AdminUserSummaryOut,
)
from app.schemas.auth import AuthSessionOut
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.bot_engine import bot_engine
from app.services.bot_names import get_bot_display_name
from app.services.governance_guards import (
    compute_user_activity_stats,
    is_account_reconnect_required,
)
from app.services.risk_guard import ALLOWED_MARKETS
from app.services.signal_engine import signal_engine
from app.ws.connection_manager import ws_manager

router = APIRouter(prefix="/admin", tags=["admin"])
settings = get_settings()


async def _load_settings_kv(db: AsyncSession) -> dict[str, str]:
    rows = (await db.execute(select(SiteSetting))).scalars().all()
    return {r.key: r.value for r in rows}


async def _upsert_setting(db: AsyncSession, key: str, value: str) -> None:
    row = (await db.execute(select(SiteSetting).where(SiteSetting.key == key))).scalar_one_or_none()
    if row:
        row.value = value
    else:
        db.add(SiteSetting(key=key, value=value))


def _to_deriv_app_out(row: DerivApp) -> AdminDerivAppOut:
    return AdminDerivAppOut(
        app_key=row.app_key,
        name=row.name,
        app_id=row.app_id,
        client_id=row.client_id,
        redirect_uri=row.redirect_uri,
        scopes=row.scopes,
        is_default=row.is_default,
        is_active=row.is_active,
        has_client_secret=bool(row.encrypted_client_secret),
    )


@router.post("/auth/login", response_model=AuthSessionOut)
async def admin_password_login(
    body: AdminLoginIn,
    request: Request,
    _: None = Depends(enforce_ip_rate_limit("admin_login", 10, 60)),
    db: AsyncSession = Depends(get_db),
) -> AuthSessionOut:
    """Authenticate an Admin user via email + PBKDF2 password hash and enforce role=='admin'."""
    clean_email = body.email.strip().lower()
    user = (
        await db.execute(
            select(User)
            .options(selectinload(User.accounts))
            .where(User.email == clean_email)
        )
    ).scalar_one_or_none()

    if not user or not verify_password(body.password, user.password_hash):
        await record_audit_event(
            db,
            action="admin_login_failed",
            resource_type="auth",
            resource_id=clean_email[:64],
            ip_address=extract_client_ip(request),
            detail={"reason": "invalid_credentials"},
            commit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin email or password",
        )

    if not user.is_active:
        await record_audit_event(
            db,
            user_id=user.id,
            action="admin_login_denied_suspended",
            resource_type="auth",
            resource_id=str(user.id),
            ip_address=extract_client_ip(request),
            detail={"email": clean_email},
            commit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin account is suspended",
        )
    if user.role != "admin":
        await record_audit_event(
            db,
            user_id=user.id,
            action="admin_login_denied_role",
            resource_type="auth",
            resource_id=str(user.id),
            ip_address=extract_client_ip(request),
            detail={"role": user.role},
            commit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )

    user.last_login_at = datetime.now(timezone.utc)
    await record_audit_event(
        db,
        user_id=user.id,
        action="admin_login",
        resource_type="auth",
        resource_id=str(user.id),
        ip_address=extract_client_ip(request),
        detail={"email": clean_email},
    )
    await db.commit()
    return issue_auth_session(user)


@router.get("/overview", response_model=AdminOverviewOut)
async def get_admin_overview(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminOverviewOut:
    """Return real DB-computed operational KPIs and 9-bot trade/session metrics."""
    users = (await db.execute(select(User))).scalars().all()
    accounts = (await db.execute(select(DerivAccount))).scalars().all()
    sessions = (await db.execute(select(BotSession))).scalars().all()
    trades = (await db.execute(select(TradeLog))).scalars().all()
    strategies = (await db.execute(select(CopyStrategy))).scalars().all()
    subs = (await db.execute(select(CopySubscription))).scalars().all()
    catalog = (await db.execute(select(BotCatalogItem))).scalars().all()
    announcements = (await db.execute(select(PlatformAnnouncement))).scalars().all()
    kv = await _load_settings_kv(db)

    active_by_bot: dict[str, int] = defaultdict(int)
    for s in sessions:
        if s.status in {"running", "paused"}:
            active_by_bot[s.bot_slug] += 1

    trade_buckets: dict[str, dict] = defaultdict(
        lambda: {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0}
    )
    for t in trades:
        slug = t.bot_slug or "terminal"
        b = trade_buckets[slug]
        b["trades"] += 1
        if t.status == "won":
            b["wins"] += 1
        elif t.status == "lost":
            b["losses"] += 1
        b["pnl"] = round(b["pnl"] + float(t.profit), 2)

    all_slugs = sorted({c.slug for c in catalog} | set(trade_buckets.keys()) | set(active_by_bot.keys()))
    bot_metrics = []
    for slug in all_slugs:
        tb = trade_buckets[slug]
        cnt = tb["trades"]
        wins = tb["wins"]
        bot_metrics.append(
            AdminBotMetricOut(
                bot_slug=slug,
                bot_name=get_bot_display_name(slug) or slug.replace("-", " ").title(),
                trades_count=cnt,
                wins_count=wins,
                losses_count=tb["losses"],
                win_rate=round((wins / cnt) * 100, 1) if cnt > 0 else 0.0,
                net_pnl=tb["pnl"],
                active_sessions=active_by_bot[slug],
            )
        )

    return AdminOverviewOut(
        total_users=len(users),
        active_users=sum(1 for u in users if u.is_active),
        suspended_users=sum(1 for u in users if not u.is_active),
        total_accounts=len(accounts),
        real_accounts=sum(1 for a in accounts if a.account_type == "real"),
        demo_accounts=sum(1 for a in accounts if a.account_type != "real"),
        reconnect_flagged_accounts=sum(1 for a in accounts if a.needs_reconnect),
        running_sessions=sum(1 for s in sessions if s.status == "running"),
        paused_sessions=sum(1 for s in sessions if s.status == "paused"),
        total_trades=len(trades),
        won_trades=sum(1 for t in trades if t.status == "won"),
        platform_net_pnl=round(sum(float(t.profit) for t in trades), 2),
        copy_strategies_count=sum(1 for c in strategies if c.is_active),
        active_copy_subscriptions=sum(1 for s in subs if s.status == "active"),
        enabled_bots_count=sum(1 for c in catalog if c.is_enabled),
        active_announcements_count=sum(1 for a in announcements if a.is_active),
        maintenance_mode=kv.get("maintenance_mode", "false").lower() == "true",
        max_stake=float(kv.get("max_stake", "5000.0")),
        bot_metrics=bot_metrics,
    )


@router.put("/guardrails", response_model=AdminGuardrailsOut)
async def update_platform_guardrails(
    body: AdminGuardrailsUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminGuardrailsOut:
    """Update global SiteSetting risk guardrails and persist an AuditLog entry."""
    await _upsert_setting(db, "platform_name", body.platform_name.strip())
    await _upsert_setting(db, "default_stake", str(round(body.default_stake, 2)))
    await _upsert_setting(db, "max_stake", str(round(body.max_stake, 2)))
    await _upsert_setting(db, "default_take_profit", str(round(body.default_take_profit, 2)))
    await _upsert_setting(db, "default_stop_loss", str(round(body.default_stop_loss, 2)))

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_guardrails",
        resource_type="site_settings",
        resource_id="global",
        ip_address=extract_client_ip(request),
        detail=body.model_dump(),
    )
    await db.commit()
    kv = await _load_settings_kv(db)
    return AdminGuardrailsOut(
        platform_name=kv.get("platform_name", body.platform_name.strip()),
        maintenance_mode=kv.get("maintenance_mode", "false").lower() == "true",
        default_stake=float(kv.get("default_stake", str(body.default_stake))),
        max_stake=float(kv.get("max_stake", str(body.max_stake))),
        default_take_profit=float(kv.get("default_take_profit", str(body.default_take_profit))),
        default_stop_loss=float(kv.get("default_stop_loss", str(body.default_stop_loss))),
        deriv_public_ws_url=f"{settings.DERIV_WS_V3_URL}?app_id={settings.DERIV_APP_ID}",
    )


@router.post("/maintenance")
async def toggle_maintenance_mode(
    body: AdminMaintenanceToggleIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Toggle maintenance_mode requiring explicit typed confirmation 'MAINTENANCE'."""
    if body.confirm_phrase.strip().upper() != "MAINTENANCE":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="confirm_phrase must equal 'MAINTENANCE'",
        )

    await _upsert_setting(db, "maintenance_mode", "true" if body.enabled else "false")
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_toggle_maintenance",
        resource_type="site_settings",
        resource_id="maintenance_mode",
        ip_address=extract_client_ip(request),
        detail={"enabled": body.enabled, "reason": body.reason.strip()},
    )
    await db.commit()
    return {"maintenance_mode": body.enabled}


@router.get("/announcements", response_model=List[AdminAnnouncementOut])
async def list_all_announcements(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminAnnouncementOut]:
    rows = (
        await db.execute(select(PlatformAnnouncement).order_by(PlatformAnnouncement.id.desc()))
    ).scalars().all()
    return [AdminAnnouncementOut.model_validate(r) for r in rows]


@router.post("/announcements", response_model=AdminAnnouncementOut, status_code=status.HTTP_201_CREATED)
async def create_announcement(
    body: AdminAnnouncementCreateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminAnnouncementOut:
    row = PlatformAnnouncement(
        title=body.title.strip(),
        summary=body.summary.strip(),
        tag=body.tag.strip().upper(),
        target_route=body.target_route.strip() or "/",
        is_active=body.is_active,
    )
    db.add(row)
    await db.flush()
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_create_announcement",
        resource_type="platform_announcement",
        resource_id=str(row.id),
        ip_address=extract_client_ip(request),
        detail={"title": row.title, "tag": row.tag},
    )
    await db.commit()
    await db.refresh(row)
    return AdminAnnouncementOut.model_validate(row)


@router.put("/announcements/{ann_id}", response_model=AdminAnnouncementOut)
async def update_announcement(
    ann_id: int,
    body: AdminAnnouncementUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminAnnouncementOut:
    row = (
        await db.execute(select(PlatformAnnouncement).where(PlatformAnnouncement.id == ann_id))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Announcement not found")

    if body.title is not None:
        row.title = body.title.strip()
    if body.summary is not None:
        row.summary = body.summary.strip()
    if body.tag is not None:
        row.tag = body.tag.strip().upper()
    if body.target_route is not None:
        row.target_route = body.target_route.strip() or "/"
    if body.is_active is not None:
        row.is_active = body.is_active

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_announcement",
        resource_type="platform_announcement",
        resource_id=str(row.id),
        ip_address=extract_client_ip(request),
        detail={"is_active": row.is_active, "tag": row.tag},
    )
    await db.commit()
    await db.refresh(row)
    return AdminAnnouncementOut.model_validate(row)


@router.delete("/announcements/{ann_id}")
async def delete_announcement(
    ann_id: int,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = (
        await db.execute(select(PlatformAnnouncement).where(PlatformAnnouncement.id == ann_id))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Announcement not found")

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_delete_announcement",
        resource_type="platform_announcement",
        resource_id=str(row.id),
        ip_address=extract_client_ip(request),
        detail={"title": row.title},
    )
    await db.delete(row)
    await db.commit()
    return {"deleted": ann_id}


@router.get("/deriv-apps", response_model=List[AdminDerivAppOut])
async def list_admin_deriv_apps(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminDerivAppOut]:
    rows = (await db.execute(select(DerivApp).order_by(DerivApp.id.asc()))).scalars().all()
    return [_to_deriv_app_out(r) for r in rows]


@router.post("/deriv-apps", response_model=AdminDerivAppOut, status_code=status.HTTP_201_CREATED)
async def create_admin_deriv_app(
    body: AdminDerivAppCreateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminDerivAppOut:
    existing = (
        await db.execute(select(DerivApp).where(DerivApp.app_key == body.app_key))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Deriv app '{body.app_key}' already exists",
        )

    if body.is_default:
        others = (await db.execute(select(DerivApp))).scalars().all()
        for other in others:
            other.is_default = False

    row = DerivApp(
        app_key=body.app_key,
        name=body.name.strip(),
        app_id=body.app_id.strip(),
        client_id=body.client_id.strip(),
        encrypted_client_secret=encrypt_secret(body.client_secret.strip())
        if body.client_secret and body.client_secret.strip()
        else "",
        redirect_uri=body.redirect_uri.strip(),
        scopes=body.scopes.strip(),
        is_default=body.is_default,
        is_active=body.is_active,
    )
    db.add(row)
    await db.flush()
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_create_deriv_app",
        resource_type="deriv_app",
        resource_id=row.app_key,
        ip_address=extract_client_ip(request),
        detail={"app_id": row.app_id, "is_default": row.is_default},
    )
    await db.commit()
    await db.refresh(row)
    return _to_deriv_app_out(row)



@router.put("/deriv-apps/{app_key}", response_model=AdminDerivAppOut)
async def update_admin_deriv_app(
    app_key: str,
    body: AdminDerivAppUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminDerivAppOut:
    row = (
        await db.execute(select(DerivApp).where(DerivApp.app_key == app_key))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deriv app not found")

    if body.is_default is True:
        others = (await db.execute(select(DerivApp))).scalars().all()
        for other in others:
            other.is_default = other.app_key == app_key

    effective_default = body.is_default if body.is_default is not None else row.is_default
    if body.is_active is False and effective_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot disable the default Deriv OAuth app; assign another default first.",
        )

    if body.name is not None:
        row.name = body.name.strip()
    if body.app_id is not None:
        row.app_id = body.app_id.strip()
    if body.client_id is not None:
        clean_cid = body.client_id.strip()
        if not clean_cid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="client_id cannot be empty.",
            )
        row.client_id = clean_cid
    if body.client_secret is not None and body.client_secret.strip():
        row.encrypted_client_secret = encrypt_secret(body.client_secret.strip())
    if body.redirect_uri is not None:
        row.redirect_uri = body.redirect_uri.strip()
    if body.scopes is not None:
        row.scopes = body.scopes.strip()
    if body.is_default is not None:
        row.is_default = body.is_default
    if body.is_active is not None:
        row.is_active = body.is_active

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_deriv_app",
        resource_type="deriv_app",
        resource_id=row.app_key,
        ip_address=extract_client_ip(request),
        detail={
            "app_id": row.app_id,
            "is_default": row.is_default,
            "is_active": row.is_active,
            "secret_rotated": bool(body.client_secret and body.client_secret.strip()),
        },
    )
    await db.commit()
    await db.refresh(row)
    return _to_deriv_app_out(row)


@router.delete("/deriv-apps/{app_key}")
async def delete_admin_deriv_app(
    app_key: str,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Delete a non-default registered Deriv OAuth app."""
    row = (
        await db.execute(select(DerivApp).where(DerivApp.app_key == app_key))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deriv app not found")
    if row.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete the default Deriv OAuth app.",
        )

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_delete_deriv_app",
        resource_type="deriv_app",
        resource_id=row.app_key,
        ip_address=extract_client_ip(request),
        detail={"app_id": row.app_id},
    )
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "app_key": app_key}


# ---------------------------------------------------------------------------
# Phase AB2: Bot Catalog CMS, DB-Backed Store Presets & Copy-Trading Admin
# ---------------------------------------------------------------------------

REMOVED_BOT_ROUTES = {f"/bots/{slug}" for slug in REMOVED_BOT_SLUGS}


async def _validate_active_bot_route(db: AsyncSession, route: str) -> str:
    clean_route = route.strip()
    if clean_route in REMOVED_BOT_ROUTES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Legacy removed route '{clean_route}' cannot be referenced",
        )
    catalog_row = (
        await db.execute(
            select(BotCatalogItem).where(
                BotCatalogItem.route == clean_route,
                BotCatalogItem.is_enabled.is_(True),
            )
        )
    ).scalar_one_or_none()
    if not catalog_row:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"bot_route '{clean_route}' does not match an enabled catalog bot",
        )
    return clean_route


def _to_copy_strategy_out(
    strategy: CopyStrategy,
    subs: List[CopySubscription],
) -> AdminCopyStrategyOut:
    total_subs = len(subs)
    active_subs = sum(1 for s in subs if s.status == "active")
    return AdminCopyStrategyOut(
        id=strategy.id,
        slug=strategy.slug,
        name=strategy.name,
        description=strategy.description,
        risk_level=strategy.risk_level,
        win_rate=strategy.win_rate,
        total_pnl=strategy.total_pnl,
        drawdown=strategy.drawdown,
        is_featured=strategy.is_featured,
        is_active=strategy.is_active,
        subscribers_count=total_subs,
        active_subscribers_count=active_subs,
        sparkline=SPARKLINES.get(strategy.slug, [100, 105, 110, 114, 120]),
    )


@router.get("/catalog", response_model=List[AdminBotCatalogOut])
async def list_admin_bot_catalog(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminBotCatalogOut]:
    """Return all catalog bots including disabled rows for CMS management."""
    rows = (
        await db.execute(
            select(BotCatalogItem).order_by(BotCatalogItem.sort_order.asc(), BotCatalogItem.id.asc())
        )
    ).scalars().all()
    return [AdminBotCatalogOut.model_validate(row) for row in rows]


@router.post("/catalog/reorder", response_model=List[AdminBotCatalogOut])
async def reorder_admin_bot_catalog(
    body: AdminBotCatalogReorderIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminBotCatalogOut]:
    """Persist display sort_order for catalog bots; rejects retired slugs and duplicates."""
    seen: set[str] = set()
    cleaned_slugs: list[str] = []
    for raw_slug in body.slugs:
        slug = raw_slug.strip().lower()
        if slug in REMOVED_BOT_SLUGS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Legacy bot '{slug}' is retired and cannot be ordered",
            )
        if slug in seen:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Duplicate slug '{slug}' in reorder payload",
            )
        seen.add(slug)
        cleaned_slugs.append(slug)

    rows = (
        await db.execute(
            select(BotCatalogItem).order_by(BotCatalogItem.sort_order.asc(), BotCatalogItem.id.asc())
        )
    ).scalars().all()
    by_slug = {r.slug: r for r in rows}

    missing = [s for s in cleaned_slugs if s not in by_slug]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown catalog slug(s): {', '.join(missing)}",
        )

    order_idx = 1
    for slug in cleaned_slugs:
        by_slug[slug].sort_order = order_idx
        order_idx += 1
    for row in rows:
        if row.slug not in seen:
            row.sort_order = order_idx
            order_idx += 1

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_reorder_catalog",
        resource_type="bot_catalog",
        resource_id=",".join(cleaned_slugs[:5]),
        ip_address=extract_client_ip(request),
        detail={"slugs": cleaned_slugs},
    )
    await db.commit()

    refreshed = (
        await db.execute(
            select(BotCatalogItem).order_by(BotCatalogItem.sort_order.asc(), BotCatalogItem.id.asc())
        )
    ).scalars().all()
    return [AdminBotCatalogOut.model_validate(row) for row in refreshed]


@router.put("/catalog/{slug}", response_model=AdminBotCatalogOut)
async def update_admin_bot_catalog_item(
    slug: str,
    body: AdminBotCatalogUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotCatalogOut:
    """Update bot catalog metadata or visibility; blocks re-enabling legacy removed slugs."""
    clean_slug = slug.strip().lower()
    if clean_slug in REMOVED_BOT_SLUGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Legacy bot '{clean_slug}' has been permanently removed and cannot be re-enabled",
        )

    row = (
        await db.execute(select(BotCatalogItem).where(BotCatalogItem.slug == clean_slug))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Catalog bot not found")

    if body.name is not None:
        row.name = body.name.strip()
    if body.tagline is not None:
        row.tagline = body.tagline.strip()
    if "badge" in body.model_fields_set:
        row.badge = body.badge.strip() if body.badge and body.badge.strip() else None
    if body.risk_level is not None:
        row.risk_level = body.risk_level
    if body.sort_order is not None:
        row.sort_order = body.sort_order
    if body.is_enabled is not None:
        row.is_enabled = body.is_enabled

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_catalog",
        resource_type="bot_catalog",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={
            "name": row.name,
            "badge": row.badge,
            "risk_level": row.risk_level,
            "sort_order": row.sort_order,
            "is_enabled": row.is_enabled,
        },
    )
    await db.commit()
    await db.refresh(row)
    return AdminBotCatalogOut.model_validate(row)


@router.get("/presets", response_model=List[AdminBotPresetOut])
async def list_admin_presets(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminBotPresetOut]:
    rows = (await db.execute(select(BotPreset).order_by(BotPreset.id.asc()))).scalars().all()
    return [AdminBotPresetOut.model_validate(row) for row in rows]


@router.post("/presets", response_model=AdminBotPresetOut, status_code=status.HTTP_201_CREATED)
async def create_admin_preset(
    body: AdminBotPresetCreateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotPresetOut:
    existing = (
        await db.execute(select(BotPreset).where(BotPreset.slug == body.slug))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Preset '{body.slug}' already exists",
        )

    valid_route = await _validate_active_bot_route(db, body.bot_route)
    row = BotPreset(
        slug=body.slug,
        name=body.name.strip(),
        tier=body.tier,
        category=body.category.strip(),
        market=body.market.strip(),
        contract_type=body.contract_type.strip(),
        strategy=body.strategy.strip(),
        stake=round(float(body.stake), 2),
        take_profit=round(float(body.take_profit), 2),
        stop_loss=round(float(body.stop_loss), 2),
        multiplier=round(float(body.multiplier), 2),
        max_steps=body.max_steps,
        barrier=body.barrier.strip() if body.barrier and body.barrier.strip() else None,
        description=body.description.strip(),
        bot_route=valid_route,
        is_active=body.is_active,
    )
    db.add(row)
    await db.flush()
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_create_preset",
        resource_type="bot_preset",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={"bot_route": row.bot_route, "stake": row.stake, "tier": row.tier},
    )
    await db.commit()
    await db.refresh(row)
    return AdminBotPresetOut.model_validate(row)


@router.put("/presets/{slug}", response_model=AdminBotPresetOut)
async def update_admin_preset(
    slug: str,
    body: AdminBotPresetUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotPresetOut:
    row = (
        await db.execute(select(BotPreset).where(BotPreset.slug == slug.strip().lower()))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found")

    if body.bot_route is not None:
        row.bot_route = await _validate_active_bot_route(db, body.bot_route)
    if body.name is not None:
        row.name = body.name.strip()
    if body.tier is not None:
        row.tier = body.tier
    if body.category is not None:
        row.category = body.category.strip()
    if body.market is not None:
        row.market = body.market.strip()
    if body.contract_type is not None:
        row.contract_type = body.contract_type.strip()
    if body.strategy is not None:
        row.strategy = body.strategy.strip()
    if body.stake is not None:
        row.stake = round(float(body.stake), 2)
    if body.take_profit is not None:
        row.take_profit = round(float(body.take_profit), 2)
    if body.stop_loss is not None:
        row.stop_loss = round(float(body.stop_loss), 2)
    if body.multiplier is not None:
        row.multiplier = round(float(body.multiplier), 2)
    if body.max_steps is not None:
        row.max_steps = body.max_steps
    if "barrier" in body.model_fields_set:
        row.barrier = body.barrier.strip() if body.barrier and body.barrier.strip() else None
    if body.description is not None:
        row.description = body.description.strip()
    if body.is_active is not None:
        row.is_active = body.is_active

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_preset",
        resource_type="bot_preset",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={"bot_route": row.bot_route, "stake": row.stake, "is_active": row.is_active},
    )
    await db.commit()
    await db.refresh(row)
    return AdminBotPresetOut.model_validate(row)


@router.delete("/presets/{slug}")
async def delete_admin_preset(
    slug: str,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    row = (
        await db.execute(select(BotPreset).where(BotPreset.slug == slug.strip().lower()))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preset not found")

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_delete_preset",
        resource_type="bot_preset",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={"name": row.name},
    )
    await db.delete(row)
    await db.commit()
    return {"status": "deleted", "slug": row.slug}


@router.get("/copy-strategies", response_model=List[AdminCopyStrategyOut])
async def list_admin_copy_strategies(
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminCopyStrategyOut]:
    strategies = (
        await db.execute(
            select(CopyStrategy).order_by(CopyStrategy.is_featured.desc(), CopyStrategy.id.asc())
        )
    ).scalars().all()
    subs = (await db.execute(select(CopySubscription))).scalars().all()
    subs_by_strategy: dict[int, List[CopySubscription]] = defaultdict(list)
    for sub in subs:
        subs_by_strategy[sub.strategy_id].append(sub)

    return [_to_copy_strategy_out(s, subs_by_strategy[s.id]) for s in strategies]


@router.post("/copy-strategies", response_model=AdminCopyStrategyOut, status_code=status.HTTP_201_CREATED)
async def create_admin_copy_strategy(
    body: AdminCopyStrategyCreateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminCopyStrategyOut:
    existing = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.slug == body.slug))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Copy strategy '{body.slug}' already exists",
        )

    row = CopyStrategy(
        slug=body.slug,
        name=body.name.strip(),
        description=body.description.strip(),
        risk_level=body.risk_level,
        win_rate=round(float(body.win_rate), 1),
        total_pnl=round(float(body.total_pnl), 2),
        drawdown=round(float(body.drawdown), 1),
        is_featured=body.is_featured,
        is_active=body.is_active,
    )
    db.add(row)
    await db.flush()
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_create_copy_strategy",
        resource_type="copy_strategy",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={"name": row.name, "risk_level": row.risk_level, "is_featured": row.is_featured},
    )
    await db.commit()
    await db.refresh(row)
    return _to_copy_strategy_out(row, [])


@router.put("/copy-strategies/{slug}", response_model=AdminCopyStrategyOut)
async def update_admin_copy_strategy(
    slug: str,
    body: AdminCopyStrategyUpdateIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminCopyStrategyOut:
    row = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.slug == slug.strip().lower()))
    ).scalar_one_or_none()
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Copy strategy not found")

    if body.name is not None:
        row.name = body.name.strip()
    if body.description is not None:
        row.description = body.description.strip()
    if body.risk_level is not None:
        row.risk_level = body.risk_level
    if body.win_rate is not None:
        row.win_rate = round(float(body.win_rate), 1)
    if body.total_pnl is not None:
        row.total_pnl = round(float(body.total_pnl), 2)
    if body.drawdown is not None:
        row.drawdown = round(float(body.drawdown), 1)
    if body.is_featured is not None:
        row.is_featured = body.is_featured
    if body.is_active is not None:
        row.is_active = body.is_active

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_update_copy_strategy",
        resource_type="copy_strategy",
        resource_id=row.slug,
        ip_address=extract_client_ip(request),
        detail={
            "is_featured": row.is_featured,
            "is_active": row.is_active,
            "risk_level": row.risk_level,
        },
    )
    await db.commit()
    await db.refresh(row)
    subs = (
        await db.execute(select(CopySubscription).where(CopySubscription.strategy_id == row.id))
    ).scalars().all()
    return _to_copy_strategy_out(row, list(subs))


@router.get("/copy-subscriptions", response_model=List[AdminCopySubscriptionOut])
async def list_admin_copy_subscriptions(
    status_filter: Optional[str] = Query(default=None, alias="status"),
    strategy_id: Optional[int] = Query(default=None),
    user_id: Optional[int] = Query(default=None),
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminCopySubscriptionOut]:
    """List cross-user copy trading subscriptions with owner & strategy metadata."""
    stmt = select(CopySubscription).order_by(CopySubscription.id.desc())
    if status_filter:
        stmt = stmt.where(CopySubscription.status == status_filter.strip())
    if strategy_id is not None:
        stmt = stmt.where(CopySubscription.strategy_id == strategy_id)
    if user_id is not None:
        stmt = stmt.where(CopySubscription.user_id == user_id)

    subs = (await db.execute(stmt)).scalars().all()
    strategies = {s.id: s for s in (await db.execute(select(CopyStrategy))).scalars().all()}
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}

    out: List[AdminCopySubscriptionOut] = []
    for sub in subs:
        strat = strategies.get(sub.strategy_id)
        owner = users.get(sub.user_id)
        out.append(
            AdminCopySubscriptionOut(
                id=sub.id,
                user_id=sub.user_id,
                user_display_name=owner.display_name if owner else None,
                user_deriv_id=owner.deriv_user_id if owner else None,
                strategy_id=sub.strategy_id,
                strategy_slug=strat.slug if strat else "unknown",
                strategy_name=strat.name if strat else "Strategy",
                account_login_id=sub.account_login_id,
                stake_override=sub.stake_override,
                take_profit=sub.take_profit,
                stop_loss=sub.stop_loss,
                status=sub.status,
                net_pnl=sub.net_pnl,
            )
        )
    return out


@router.post("/copy-subscriptions/{sub_id}/toggle", response_model=AdminCopySubscriptionOut)
async def admin_toggle_copy_subscription(
    sub_id: int,
    request: Request,
    body: Optional[AdminActionReasonIn] = Body(default=None),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminCopySubscriptionOut:
    """Admin override to pause or reactivate any user's copy-trading subscription."""
    sub = (
        await db.execute(select(CopySubscription).where(CopySubscription.id == sub_id))
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")

    strat = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.id == sub.strategy_id))
    ).scalar_one_or_none()
    owner = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.id == sub.user_id)
        )
    ).scalar_one_or_none()

    prev_status = sub.status
    target_status = "paused" if sub.status == "active" else "active"
    if target_status == "active":
        if not strat or not strat.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot activate subscription for a disabled copy strategy",
            )
        if not owner or not owner.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot activate copy subscription for a suspended user",
            )
        linked_acc = next((a for a in owner.accounts if a.login_id == sub.account_login_id), None)
        if not linked_acc or is_account_reconnect_required(linked_acc):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Linked Deriv account requires OAuth reconnect before activating copy trading",
            )
        if sub.status in ("paused_tp", "paused_sl"):
            sub.net_pnl = 0.0

    sub.status = target_status

    reason = body.reason.strip() if body and body.reason and body.reason.strip() else "admin_override"
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_toggle_copy_subscription",
        resource_type="copy_subscription",
        resource_id=str(sub.id),
        account_login_id=sub.account_login_id,
        ip_address=extract_client_ip(request),
        detail={
            "target_user_id": sub.user_id,
            "previous_status": prev_status,
            "status": sub.status,
            "reason": reason,
        },
    )
    await db.commit()
    await db.refresh(sub)

    strat = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.id == sub.strategy_id))
    ).scalar_one_or_none()
    owner = (await db.execute(select(User).where(User.id == sub.user_id))).scalar_one_or_none()
    return AdminCopySubscriptionOut(
        id=sub.id,
        user_id=sub.user_id,
        user_display_name=owner.display_name if owner else None,
        user_deriv_id=owner.deriv_user_id if owner else None,
        strategy_id=sub.strategy_id,
        strategy_slug=strat.slug if strat else "unknown",
        strategy_name=strat.name if strat else "Strategy",
        account_login_id=sub.account_login_id,
        stake_override=sub.stake_override,
        take_profit=sub.take_profit,
        stop_loss=sub.stop_loss,
        status=sub.status,
        net_pnl=sub.net_pnl,
    )


# ---------------------------------------------------------------------------
# Phase AB3: Traders Directory, 360° Inspector & Account Moderation APIs
# ---------------------------------------------------------------------------


def _mask_login_id(login_id: str) -> str:
    clean = login_id.strip()
    if len(clean) <= 5:
        return f"{clean[:2]}•••"
    return f"{clean[:4]}••••{clean[-3:]}"


def _to_admin_account_out(acc: DerivAccount) -> AdminDerivAccountOut:
    return AdminDerivAccountOut(
        login_id=acc.login_id,
        masked_login_id=_mask_login_id(acc.login_id),
        account_type=acc.account_type,
        currency=acc.currency,
        is_active=acc.is_active,
        needs_reconnect=is_account_reconnect_required(acc),
        token_expires_at=acc.token_expires_at,
        sandbox_balance=acc.sandbox_balance,
        updated_at=acc.updated_at,
    )


def _to_admin_user_summary(
    user: User,
    running_sessions_count: int = 0,
    trades_count: int = 0,
    net_pnl: float = 0.0,
    active_subscriptions_count: int = 0,
) -> AdminUserSummaryOut:
    accounts_out = [_to_admin_account_out(acc) for acc in user.accounts]
    active_acc = next((a for a in accounts_out if a.is_active), None)
    if active_acc is None and accounts_out:
        active_acc = accounts_out[0]
    return AdminUserSummaryOut(
        id=user.id,
        deriv_user_id=user.deriv_user_id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        is_active=user.is_active,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        needs_reconnect=any(a.needs_reconnect for a in accounts_out),
        active_account=active_acc,
        accounts=accounts_out,
        running_sessions_count=running_sessions_count,
        trades_count=trades_count,
        net_pnl=round(net_pnl, 2),
        active_subscriptions_count=active_subscriptions_count,
    )


def _to_admin_session_out(
    row: BotSession,
    owner: Optional[User] = None,
) -> AdminBotSessionOut:
    base = _to_session_out(row)
    return AdminBotSessionOut(
        **base.model_dump(),
        user_id=row.user_id,
        user_display_name=owner.display_name if owner else None,
        user_deriv_id=owner.deriv_user_id if owner else None,
        bot_name=get_bot_display_name(row.bot_slug) or row.bot_slug.replace("-", " ").title(),
    )


def _to_admin_trade_out(
    row: TradeLog,
    owner: Optional[User] = None,
) -> AdminTradeLogOut:
    base = _to_trade_out(row)
    is_loss_alert = float(row.profit) <= -1000.0
    is_stake_alert = float(row.buy_price) >= 1000.0
    risk_alert: Optional[str] = None
    if is_loss_alert:
        risk_alert = "LARGE_LOSS"
    elif is_stake_alert:
        risk_alert = "HIGH_STAKE"
    return AdminTradeLogOut(
        **base.model_dump(),
        user_id=row.user_id,
        user_display_name=owner.display_name if owner else None,
        user_deriv_id=owner.deriv_user_id if owner else None,
        high_risk_flag=is_loss_alert or is_stake_alert,
        risk_alert=risk_alert,
    )


@router.get("/users", response_model=AdminUsersListOut)
async def list_admin_users(
    search: Optional[str] = Query(default=None, max_length=120),
    role: Optional[Literal["user", "admin"]] = Query(default=None),
    is_active: Optional[bool] = Query(default=None),
    account_type: Optional[Literal["demo", "real"]] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminUsersListOut:
    """Search, filter, and paginate platform users with masked Deriv account badges."""
    stmt = select(User).options(selectinload(User.accounts)).order_by(User.id.asc())
    if role is not None:
        stmt = stmt.where(User.role == role)
    if is_active is not None:
        stmt = stmt.where(User.is_active.is_(is_active))

    all_users = (await db.execute(stmt)).scalars().all()
    q = search.strip().lower() if search and search.strip() else None

    filtered: List[User] = []
    for u in all_users:
        if account_type is not None and not any(a.account_type == account_type for a in u.accounts):
            continue
        if q:
            matches_user = (
                q in (u.deriv_user_id or "").lower()
                or q in (u.email or "").lower()
                or q in (u.display_name or "").lower()
                or any(q in (a.login_id or "").lower() for a in u.accounts)
            )
            if not matches_user:
                continue
        filtered.append(u)

    total = len(filtered)
    page_users = filtered[offset : offset + limit]
    page_ids = {u.id for u in page_users}
    running_counts, trade_counts, net_pnls, sub_counts = await compute_user_activity_stats(
        db, page_ids
    )

    items = [
        _to_admin_user_summary(
            u,
            running_sessions_count=running_counts[u.id],
            trades_count=trade_counts[u.id],
            net_pnl=net_pnls[u.id],
            active_subscriptions_count=sub_counts[u.id],
        )
        for u in page_users
    ]
    return AdminUsersListOut(items=items, total=total, limit=limit, offset=offset)


@router.get("/users/{user_id}", response_model=AdminUser360Out)
async def get_admin_user_360(
    user_id: int,
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminUser360Out:
    """Return full 360-degree profile for a user: accounts, sessions, trades, subscriptions, and audit logs."""
    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.id == user_id)
        )
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    sessions = (
        await db.execute(
            select(BotSession)
            .where(BotSession.user_id == user.id)
            .order_by(BotSession.id.desc())
            .limit(50)
        )
    ).scalars().all()
    trades = (
        await db.execute(
            select(TradeLog)
            .where(TradeLog.user_id == user.id)
            .order_by(TradeLog.id.desc())
            .limit(100)
        )
    ).scalars().all()
    subs = (
        await db.execute(
            select(CopySubscription)
            .where(CopySubscription.user_id == user.id)
            .order_by(CopySubscription.id.desc())
        )
    ).scalars().all()
    strategies = {s.id: s for s in (await db.execute(select(CopyStrategy))).scalars().all()}
    audits = (
        await db.execute(
            select(AuditLog)
            .where(AuditLog.user_id == user.id)
            .order_by(AuditLog.id.desc())
            .limit(100)
        )
    ).scalars().all()

    running_counts, trade_counts, net_pnls, sub_counts = await compute_user_activity_stats(
        db, {user.id}
    )

    summary = _to_admin_user_summary(
        user,
        running_sessions_count=running_counts[user.id],
        trades_count=trade_counts[user.id],
        net_pnl=net_pnls[user.id],
        active_subscriptions_count=sub_counts[user.id],
    )
    subs_out = [
        AdminCopySubscriptionOut(
            id=sub.id,
            user_id=sub.user_id,
            user_display_name=user.display_name,
            user_deriv_id=user.deriv_user_id,
            strategy_id=sub.strategy_id,
            strategy_slug=strategies[sub.strategy_id].slug if sub.strategy_id in strategies else "unknown",
            strategy_name=strategies[sub.strategy_id].name if sub.strategy_id in strategies else "Strategy",
            account_login_id=sub.account_login_id,
            stake_override=sub.stake_override,
            take_profit=sub.take_profit,
            stop_loss=sub.stop_loss,
            status=sub.status,
            net_pnl=sub.net_pnl,
        )
        for sub in subs
    ]

    return AdminUser360Out(
        user=summary,
        accounts=summary.accounts,
        sessions=[_to_admin_session_out(s) for s in sessions],
        trades=[_to_admin_trade_out(t) for t in trades],
        subscriptions=subs_out,
        audit_logs=[AdminAuditLogOut.model_validate(a) for a in audits],
    )


@router.patch("/users/{user_id}/status", response_model=AdminUserSummaryOut)
async def patch_admin_user_status(
    user_id: int,
    body: AdminUserStatusPatchIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminUserSummaryOut:
    """Suspend or reactivate a user account with mandatory audit reason; prevents self-suspension."""
    if user_id == admin.id and not body.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admins cannot suspend their own account",
        )

    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.id == user_id)
        )
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    prev_active = user.is_active
    user.is_active = body.is_active
    stopped_bots = 0
    paused_subs = 0

    if not body.is_active:
        for sid in list(bot_engine.get_active_session_ids(user.id)):
            stopped_row = await bot_engine.stop_session(
                session_id=sid,
                user_id=user.id,
                reason="stopped_user_suspended",
                admin_override=True,
            )
            if stopped_row:
                stopped_bots += 1

        now = datetime.now(timezone.utc)
        for orphan in (
            await db.execute(
                select(BotSession).where(
                    BotSession.user_id == user.id,
                    BotSession.status.in_(("running", "analyzing", "open_trade", "paused")),
                )
            )
        ).scalars().all():
            orphan.status = "stopped_user_suspended"
            orphan.ended_at = now
            stopped_bots += 1

        for active_sub in (
            await db.execute(
                select(CopySubscription).where(
                    CopySubscription.user_id == user.id,
                    CopySubscription.status == "active",
                )
            )
        ).scalars().all():
            active_sub.status = "paused"
            paused_subs += 1

    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_suspend_user" if not body.is_active else "admin_reactivate_user",
        resource_type="user",
        resource_id=str(user.id),
        ip_address=extract_client_ip(request),
        detail={
            "target_user_id": user.id,
            "previous_is_active": prev_active,
            "is_active": user.is_active,
            "stopped_bots": stopped_bots,
            "paused_subscriptions": paused_subs,
            "reason": body.reason.strip(),
        },
    )
    await db.commit()
    await db.refresh(user)
    if not body.is_active:
        await ws_manager.disconnect_user(user.id)

    running_counts, trade_counts, net_pnls, sub_counts = await compute_user_activity_stats(
        db, {user.id}
    )
    return _to_admin_user_summary(
        user,
        running_sessions_count=running_counts[user.id],
        trades_count=trade_counts[user.id],
        net_pnl=net_pnls[user.id],
        active_subscriptions_count=sub_counts[user.id],
    )


@router.patch("/users/{user_id}/role", response_model=AdminUserSummaryOut)
async def patch_admin_user_role(
    user_id: int,
    body: AdminUserRolePatchIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminUserSummaryOut:
    """Promote or demote user role with mandatory audit reason; prevents admin self-demotion."""
    if user_id == admin.id and body.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admins cannot demote their own role",
        )

    user = (
        await db.execute(
            select(User).options(selectinload(User.accounts)).where(User.id == user_id)
        )
    ).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    prev_role = user.role
    user.role = body.role
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_change_user_role",
        resource_type="user",
        resource_id=str(user.id),
        ip_address=extract_client_ip(request),
        detail={
            "target_user_id": user.id,
            "previous_role": prev_role,
            "role": user.role,
            "reason": body.reason.strip(),
        },
    )
    await db.commit()
    await db.refresh(user)
    running_counts, trade_counts, net_pnls, sub_counts = await compute_user_activity_stats(
        db, {user.id}
    )
    return _to_admin_user_summary(
        user,
        running_sessions_count=running_counts[user.id],
        trades_count=trade_counts[user.id],
        net_pnl=net_pnls[user.id],
        active_subscriptions_count=sub_counts[user.id],
    )


@router.post("/accounts/{login_id}/force-reconnect", response_model=AdminDerivAccountOut)
async def admin_force_account_reconnect(
    login_id: str,
    request: Request,
    body: Optional[AdminActionReasonIn] = Body(default=None),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminDerivAccountOut:
    """Flag a linked Deriv account as needs_reconnect, revoke non-sandbox tokens, and push WS alert."""
    acc = (
        await db.execute(select(DerivAccount).where(DerivAccount.login_id == login_id.strip()))
    ).scalar_one_or_none()
    if not acc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deriv account not found")

    acc.needs_reconnect = True
    plain_tok = decrypt_secret(acc.encrypted_oauth_token) if acc.encrypted_oauth_token else ""
    is_sandbox = plain_tok.startswith("sandbox-")
    if not is_sandbox:
        acc.encrypted_oauth_token = ""
        acc.token_expires_at = None

    reason = body.reason.strip() if body and body.reason and body.reason.strip() else "admin_forced_reconnect"
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_force_reconnect_account",
        resource_type="deriv_account",
        resource_id=acc.login_id,
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={"target_user_id": acc.user_id, "reason": reason, "token_revoked": not is_sandbox},
    )
    await db.commit()
    await db.refresh(acc)
    await ws_manager.send_user_event(
        "positions",
        acc.user_id,
        {
            "type": "account_snapshot",
            "login_id": acc.login_id,
            "account_type": acc.account_type,
            "currency": acc.currency,
            "balance": acc.sandbox_balance if is_sandbox and acc.sandbox_balance is not None else 0.0,
            "needs_reconnect": True,
            "sandbox": is_sandbox,
        },
    )
    await ws_manager.emit_console_log(
        acc.user_id,
        f"Deriv OAuth reconnect required for {acc.login_id} (Admin notice: {reason}).",
        level="warn",
        category="system",
    )
    return _to_admin_account_out(acc)



@router.patch("/accounts/{login_id}/sandbox-balance", response_model=AdminDerivAccountOut)
async def admin_patch_sandbox_balance(
    login_id: str,
    body: AdminSandboxBalancePatchIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminDerivAccountOut:
    """Reset or adjust virtual sandbox_balance ($0-$100,000); strictly rejects real accounts."""
    acc = (
        await db.execute(select(DerivAccount).where(DerivAccount.login_id == login_id.strip()))
    ).scalar_one_or_none()
    if not acc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Deriv account not found")

    if acc.account_type != "demo":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Sandbox balance can only be modified on demo accounts",
        )

    prev_balance = acc.sandbox_balance
    acc.sandbox_balance = round(float(body.sandbox_balance), 2)
    reason = body.reason.strip() if body.reason and body.reason.strip() else "admin_sandbox_reset"
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_set_sandbox_balance",
        resource_type="deriv_account",
        resource_id=acc.login_id,
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={
            "target_user_id": acc.user_id,
            "previous_balance": prev_balance,
            "sandbox_balance": acc.sandbox_balance,
            "reason": reason,
        },
    )
    await db.commit()
    await db.refresh(acc)
    return _to_admin_account_out(acc)


# ---------------------------------------------------------------------------
# Phase AB4: Bot Fleet Control, Kill-Switch, Trade Surveillance & Audit Logs
# ---------------------------------------------------------------------------


@router.get("/bots/sessions", response_model=List[AdminBotSessionOut])
async def list_admin_bot_fleet_sessions(
    bot_slug: Optional[str] = Query(default=None),
    market: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    user_id: Optional[int] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> List[AdminBotSessionOut]:
    """List cross-user bot sessions merged with live bot_engine runtime recovery telemetry."""
    stmt = select(BotSession).order_by(BotSession.id.desc())
    if bot_slug:
        stmt = stmt.where(BotSession.bot_slug == bot_slug.strip().lower())
    if market:
        stmt = stmt.where(BotSession.market == market.strip())
    if status_filter:
        stmt = stmt.where(BotSession.status == status_filter.strip())
    if user_id is not None:
        stmt = stmt.where(BotSession.user_id == user_id)

    rows = (await db.execute(stmt.offset(offset).limit(limit))).scalars().all()
    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    return [_to_admin_session_out(r, owner=users.get(r.user_id)) for r in rows]


@router.post("/bots/kill-switch", response_model=AdminKillSwitchOut)
async def trigger_admin_bot_kill_switch(
    body: AdminKillSwitchIn,
    request: Request,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminKillSwitchOut:
    """Emergency global kill-switch: requires typed 'KILLSWITCH' phrase and halts all active bots."""
    if body.confirm_phrase.strip() != "KILLSWITCH":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Confirmation phrase must equal 'KILLSWITCH'",
        )

    stopped_count = await bot_engine.admin_kill_all_sessions(reason="stopped_admin_killswitch")
    clean_reason = body.reason.strip()
    now = datetime.now(timezone.utc)
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_bot_kill_switch",
        resource_type="bot_fleet",
        resource_id=str(stopped_count),
        ip_address=extract_client_ip(request),
        detail={"stopped_count": stopped_count, "reason": clean_reason},
        commit=True,
    )
    return AdminKillSwitchOut(
        status="executed",
        stopped_count=stopped_count,
        reason=clean_reason,
        executed_at=now,
    )


async def _admin_control_bot_session(
    session_id: int,
    action: Literal["pause", "resume", "stop"],
    request: Request,
    body: Optional[AdminActionReasonIn],
    admin: User,
    db: AsyncSession,
) -> AdminBotSessionOut:
    reason = body.reason.strip() if body and body.reason and body.reason.strip() else f"admin_{action}"
    if action == "pause":
        row = await bot_engine.pause_session(session_id=session_id, user_id=None, admin_override=True)
        audit_action = "admin_pause_bot"
    elif action == "resume":
        row = await bot_engine.resume_session(session_id=session_id, user_id=None, admin_override=True)
        audit_action = "admin_resume_bot"
    else:
        row = await bot_engine.stop_session(
            session_id=session_id, user_id=None, reason="stopped_admin", admin_override=True
        )
        audit_action = "admin_stop_bot"

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Bot session #{session_id} not available for '{action}'",
        )

    await record_audit_event(
        db,
        user_id=admin.id,
        action=audit_action,
        resource_type="bot_session",
        resource_id=str(row.id),
        account_login_id=row.account_login_id,
        ip_address=extract_client_ip(request),
        detail={
            "target_user_id": row.user_id,
            "bot_slug": row.bot_slug,
            "status": row.status,
            "reason": reason,
        },
        commit=True,
    )
    owner = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
    return _to_admin_session_out(row, owner=owner)


@router.post("/bots/{session_id}/pause", response_model=AdminBotSessionOut)
async def admin_pause_bot_session(
    session_id: int,
    request: Request,
    body: Optional[AdminActionReasonIn] = Body(default=None),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotSessionOut:
    return await _admin_control_bot_session(session_id, "pause", request, body, admin, db)


@router.post("/bots/{session_id}/resume", response_model=AdminBotSessionOut)
async def admin_resume_bot_session(
    session_id: int,
    request: Request,
    body: Optional[AdminActionReasonIn] = Body(default=None),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotSessionOut:
    return await _admin_control_bot_session(session_id, "resume", request, body, admin, db)


@router.post("/bots/{session_id}/stop", response_model=AdminBotSessionOut)
async def admin_stop_bot_session(
    session_id: int,
    request: Request,
    body: Optional[AdminActionReasonIn] = Body(default=None),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminBotSessionOut:
    return await _admin_control_bot_session(session_id, "stop", request, body, admin, db)


async def _query_admin_trades(
    db: AsyncSession,
    *,
    user_id: Optional[int],
    bot_slug: Optional[str],
    market: Optional[str],
    status_filter: Optional[str],
    min_stake: Optional[float],
    high_risk_only: bool,
) -> tuple[List[TradeLog], dict[int, User]]:
    stmt = select(TradeLog).order_by(TradeLog.id.desc())
    if user_id is not None:
        stmt = stmt.where(TradeLog.user_id == user_id)
    if bot_slug:
        stmt = stmt.where(TradeLog.bot_slug == bot_slug.strip().lower())
    if market:
        stmt = stmt.where(TradeLog.market == market.strip())
    if status_filter:
        stmt = stmt.where(TradeLog.status == status_filter.strip())
    if min_stake is not None:
        stmt = stmt.where(TradeLog.buy_price >= float(min_stake))

    rows = (await db.execute(stmt)).scalars().all()
    if high_risk_only:
        rows = [r for r in rows if float(r.buy_price) >= 1000.0 or float(r.profit) <= -1000.0]

    users = {u.id: u for u in (await db.execute(select(User))).scalars().all()}
    return list(rows), users


@router.get("/trades", response_model=AdminTradesListOut)
async def list_admin_trades(
    user_id: Optional[int] = Query(default=None),
    bot_slug: Optional[str] = Query(default=None),
    market: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    min_stake: Optional[float] = Query(default=None, ge=0.0, le=5000.0),
    high_risk_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminTradesListOut:
    """Return platform-wide trade ledger with exposure totals and risk flags."""
    rows, users = await _query_admin_trades(
        db,
        user_id=user_id,
        bot_slug=bot_slug,
        market=market,
        status_filter=status_filter,
        min_stake=min_stake,
        high_risk_only=high_risk_only,
    )
    total_volume = round(sum(float(r.buy_price) for r in rows), 2)
    net_pnl = round(sum(float(r.profit) for r in rows), 2)
    flagged_count = sum(
        1 for r in rows if float(r.buy_price) >= 1000.0 or float(r.profit) <= -1000.0
    )
    page = rows[offset : offset + limit]
    return AdminTradesListOut(
        items=[_to_admin_trade_out(r, owner=users.get(r.user_id)) for r in page],
        total=len(rows),
        total_volume=total_volume,
        net_pnl=net_pnl,
        flagged_count=flagged_count,
        limit=limit,
        offset=offset,
    )


@router.get("/trades/export")
async def export_admin_trades_csv(
    request: Request,
    user_id: Optional[int] = Query(default=None),
    bot_slug: Optional[str] = Query(default=None),
    market: Optional[str] = Query(default=None),
    status_filter: Optional[str] = Query(default=None, alias="status"),
    min_stake: Optional[float] = Query(default=None, ge=0.0, le=5000.0),
    high_risk_only: bool = Query(default=False),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Export platform-wide surveillance trades CSV and record immutable export audit event."""
    rows, users = await _query_admin_trades(
        db,
        user_id=user_id,
        bot_slug=bot_slug,
        market=market,
        status_filter=status_filter,
        min_stake=min_stake,
        high_risk_only=high_risk_only,
    )
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_export_trades",
        resource_type="trade_surveillance",
        resource_id=str(len(rows)),
        ip_address=extract_client_ip(request),
        detail={"rows": len(rows), "high_risk_only": high_risk_only, "min_stake": min_stake},
        commit=True,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ID",
            "User ID",
            "Trader",
            "Bot",
            "Account",
            "Contract ID",
            "Market",
            "Contract Type",
            "Barrier",
            "Stake",
            "Payout",
            "Profit",
            "Status",
            "Risk Alert",
            "Executed At",
        ]
    )
    for r in rows:
        item = _to_admin_trade_out(r, owner=users.get(r.user_id))
        writer.writerow(
            [
                item.id,
                item.user_id,
                item.user_display_name or item.user_deriv_id or f"User#{item.user_id}",
                item.bot_name or item.bot_slug or "Terminal",
                item.account_login_id or "",
                item.deriv_contract_id or "",
                item.market,
                item.contract_type,
                item.barrier or "",
                f"{item.buy_price:.2f}",
                f"{item.payout:.2f}",
                f"{item.profit:.2f}",
                item.status,
                item.risk_alert or "",
                item.executed_at.isoformat(),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_insight_admin_trades.csv"},
    )


def _match_audit_category(row: AuditLog, category: str) -> bool:
    act = (row.action or "").lower()
    res = (row.resource_type or "").lower()
    if category == "admin":
        return act.startswith("admin_")
    if category == "auth":
        return act.startswith("auth.") or act.startswith("oauth.") or "login" in act or res == "auth"
    if category == "bot":
        return act.startswith("bot.") or "bot" in res
    if category == "trade":
        return act.startswith("trade.") or "trade" in res
    if category == "account":
        return act.startswith("account.") or res == "deriv_account"
    if category == "copy_trading":
        return act.startswith("copy_trading.") or "copy_" in res
    return True


async def _query_admin_audit_logs(
    db: AsyncSession,
    *,
    category: Optional[str],
    user_id: Optional[int],
    action: Optional[str],
    date_from: Optional[datetime],
    date_to: Optional[datetime],
    search: Optional[str],
) -> List[AuditLog]:
    stmt = select(AuditLog).order_by(AuditLog.id.desc())
    if user_id is not None:
        stmt = stmt.where(AuditLog.user_id == user_id)
    if action:
        stmt = stmt.where(AuditLog.action == action.strip())
    if date_from is not None:
        dt_from = date_from if date_from.tzinfo else date_from.replace(tzinfo=timezone.utc)
        stmt = stmt.where(AuditLog.created_at >= dt_from)
    if date_to is not None:
        dt_to = date_to if date_to.tzinfo else date_to.replace(tzinfo=timezone.utc)
        stmt = stmt.where(AuditLog.created_at <= dt_to)

    rows = (await db.execute(stmt)).scalars().all()
    if category:
        rows = [r for r in rows if _match_audit_category(r, category)]
    if search and search.strip():
        q = search.strip().lower()
        rows = [
            r
            for r in rows
            if q in (r.action or "").lower()
            or q in (r.resource_type or "").lower()
            or q in (r.resource_id or "").lower()
            or q in (r.account_login_id or "").lower()
            or q in (r.detail_json or "").lower()
        ]
    return list(rows)


@router.get("/audit-logs", response_model=AdminAuditLogsListOut)
async def list_admin_audit_logs(
    category: Optional[Literal["auth", "admin", "bot", "trade", "account", "copy_trading"]] = Query(
        default=None
    ),
    user_id: Optional[int] = Query(default=None),
    action: Optional[str] = Query(default=None),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    search: Optional[str] = Query(default=None, max_length=120),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> AdminAuditLogsListOut:
    """Query immutable compliance audit logs with category, actor, action, and date range filters."""
    rows = await _query_admin_audit_logs(
        db,
        category=category,
        user_id=user_id,
        action=action,
        date_from=date_from,
        date_to=date_to,
        search=search,
    )
    page = rows[offset : offset + limit]
    return AdminAuditLogsListOut(
        items=[AdminAuditLogOut.model_validate(r) for r in page],
        total=len(rows),
        limit=limit,
        offset=offset,
    )


@router.get("/audit-logs/export")
async def export_admin_audit_logs(
    request: Request,
    export_format: Literal["csv", "json"] = Query(default="csv", alias="format"),
    category: Optional[Literal["auth", "admin", "bot", "trade", "account", "copy_trading"]] = Query(
        default=None
    ),
    user_id: Optional[int] = Query(default=None),
    action: Optional[str] = Query(default=None),
    date_from: Optional[datetime] = Query(default=None),
    date_to: Optional[datetime] = Query(default=None),
    search: Optional[str] = Query(default=None, max_length=120),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Export filtered audit logs as CSV or JSON and log the compliance export event."""
    rows = await _query_admin_audit_logs(
        db,
        category=category,
        user_id=user_id,
        action=action,
        date_from=date_from,
        date_to=date_to,
        search=search,
    )
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_export_audit_logs",
        resource_type="audit_log",
        resource_id=str(len(rows)),
        ip_address=extract_client_ip(request),
        detail={"format": export_format, "rows": len(rows), "category": category},
        commit=True,
    )

    if export_format == "json":
        payload = json.dumps(
            [AdminAuditLogOut.model_validate(r).model_dump(mode="json") for r in rows],
            indent=2,
        )
        return StreamingResponse(
            iter([payload]),
            media_type="application/json",
            headers={"Content-Disposition": "attachment; filename=trade_insight_audit_logs.json"},
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "User ID", "Action", "Resource Type", "Resource ID", "Account", "IP Address", "Detail JSON", "Created At"]
    )
    for r in rows:
        writer.writerow(
            [
                r.id,
                r.user_id if r.user_id is not None else "",
                r.action,
                r.resource_type,
                r.resource_id or "",
                r.account_login_id or "",
                r.ip_address or "",
                r.detail_json,
                r.created_at.isoformat(),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_insight_audit_logs.csv"},
    )


@router.post("/signals/broadcast")
async def admin_broadcast_live_signals(
    request: Request,
    market: Optional[str] = Query(default=None),
    window: int = Query(default=100, ge=15, le=1000),
    min_confidence: int = Query(default=80, ge=50, le=99),
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Admin-only global AI Signal broadcast to all connected WS consoles."""
    if market is not None and market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{market}'.",
        )
    sent, recipients = await signal_engine.broadcast_signals_global(
        market=market,
        window=window,
        min_confidence=min_confidence,
        fallback_user_id=admin.id,
    )
    await record_audit_event(
        db,
        user_id=admin.id,
        action="admin_broadcast_signals",
        resource_type="signals",
        resource_id=market or "ALL",
        ip_address=extract_client_ip(request),
        detail={"market": market or "ALL", "window": window, "min_confidence": min_confidence, "sent": sent, "recipients": recipients},
        commit=True,
    )
    return {"broadcasted": sent, "recipients": recipients}
