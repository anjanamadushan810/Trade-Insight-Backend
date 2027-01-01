from collections import defaultdict
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.copy_trading import SPARKLINES
from app.api.v1.deriv_oauth import issue_auth_session
from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import require_admin_user
from app.core.rate_limiter import enforce_ip_rate_limit
from app.core.security import encrypt_secret, verify_password
from app.core.seed import REMOVED_BOT_SLUGS
from app.models.domain import (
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
    AdminBotCatalogOut,
    AdminBotCatalogReorderIn,
    AdminBotCatalogUpdateIn,
    AdminBotMetricOut,
    AdminBotPresetCreateIn,
    AdminBotPresetOut,
    AdminBotPresetUpdateIn,
    AdminCopyStrategyCreateIn,
    AdminCopyStrategyOut,
    AdminCopyStrategyUpdateIn,
    AdminCopySubscriptionOut,
    AdminDerivAppCreateIn,
    AdminDerivAppOut,
    AdminDerivAppUpdateIn,
    AdminGuardrailsOut,
    AdminGuardrailsUpdateIn,
    AdminLoginIn,
    AdminMaintenanceToggleIn,
    AdminOverviewOut,
)
from app.schemas.auth import AuthSessionOut
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.bot_names import get_bot_display_name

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

    prev_status = sub.status
    if sub.status in ("paused_tp", "paused_sl"):
        sub.net_pnl = 0.0
    sub.status = "paused" if sub.status == "active" else "active"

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

    if body.name is not None:
        row.name = body.name.strip()
    if body.app_id is not None:
        row.app_id = body.app_id.strip()
    if body.client_id is not None:
        row.client_id = body.client_id.strip()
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

    prev_status = sub.status
    if sub.status in ("paused_tp", "paused_sl"):
        sub.net_pnl = 0.0
    sub.status = "paused" if sub.status == "active" else "active"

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
