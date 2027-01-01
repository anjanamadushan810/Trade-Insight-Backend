from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, Optional, Set, Tuple

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.seed import REMOVED_BOT_SLUGS
from app.models.domain import (
    BotCatalogItem,
    BotSession,
    CopySubscription,
    DerivAccount,
    SiteSetting,
    TradeLog,
)
from app.services.recovery_math import MAX_DERIV_STAKE


def is_account_reconnect_required(acc: DerivAccount) -> bool:
    """Return True if account is explicitly flagged for reconnect or its token expired."""
    if acc.needs_reconnect:
        return True
    if acc.token_expires_at is None:
        return False
    exp = (
        acc.token_expires_at.replace(tzinfo=timezone.utc)
        if acc.token_expires_at.tzinfo is None
        else acc.token_expires_at
    )
    return exp <= datetime.now(timezone.utc)


async def ensure_platform_open_and_get_max_stake(db: AsyncSession) -> float:
    """Reject trading writes during maintenance_mode and return current global max_stake."""
    rows = (
        await db.execute(
            select(SiteSetting).where(SiteSetting.key.in_(["maintenance_mode", "max_stake"]))
        )
    ).scalars().all()
    kv = {r.key: r.value for r in rows}

    if kv.get("maintenance_mode", "false").strip().lower() == "true":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Platform is currently in maintenance mode. Trading actions are temporarily paused.",
        )

    try:
        raw_max = float(kv.get("max_stake", str(MAX_DERIV_STAKE)))
        return min(MAX_DERIV_STAKE, max(0.35, raw_max))
    except (TypeError, ValueError):
        return MAX_DERIV_STAKE


def ensure_account_connected(acc: Optional[DerivAccount]) -> DerivAccount:
    """Ensure a linked Deriv account exists and does not require OAuth re-authorization."""
    if not acc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No linked Deriv account found.",
        )
    if is_account_reconnect_required(acc):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Account {acc.login_id} requires Deriv OAuth reconnect before trading.",
        )
    return acc


async def ensure_bot_enabled(db: AsyncSession, bot_slug: Optional[str]) -> None:
    """Block retired legacy slugs and any catalog bots disabled by Admin."""
    if not bot_slug:
        return
    clean_slug = bot_slug.strip().lower()
    if clean_slug in REMOVED_BOT_SLUGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bot '{clean_slug}' has been retired and cannot be launched.",
        )
    row = (
        await db.execute(select(BotCatalogItem).where(BotCatalogItem.slug == clean_slug))
    ).scalar_one_or_none()
    if row is not None and not row.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Bot '{row.name}' is currently disabled by an administrator.",
        )


async def compute_user_activity_stats(
    db: AsyncSession, user_ids: Set[int]
) -> Tuple[Dict[int, int], Dict[int, int], Dict[int, float], Dict[int, int]]:
    """Aggregate exact per-user active sessions, trade counts, net P/L, and active copy subscriptions."""
    running_counts: Dict[int, int] = defaultdict(int)
    trade_counts: Dict[int, int] = defaultdict(int)
    net_pnls: Dict[int, float] = defaultdict(float)
    sub_counts: Dict[int, int] = defaultdict(int)

    if not user_ids:
        return running_counts, trade_counts, net_pnls, sub_counts

    for uid, cnt in (
        await db.execute(
            select(BotSession.user_id, func.count(BotSession.id))
            .where(
                BotSession.user_id.in_(user_ids),
                BotSession.status.in_(("running", "analyzing", "open_trade", "paused")),
            )
            .group_by(BotSession.user_id)
        )
    ).all():
        running_counts[uid] = int(cnt)

    for uid, cnt, pnl in (
        await db.execute(
            select(
                TradeLog.user_id,
                func.count(TradeLog.id),
                func.coalesce(func.sum(TradeLog.profit), 0.0),
            )
            .where(TradeLog.user_id.in_(user_ids))
            .group_by(TradeLog.user_id)
        )
    ).all():
        trade_counts[uid] = int(cnt)
        net_pnls[uid] = round(float(pnl), 2)

    for uid, cnt in (
        await db.execute(
            select(CopySubscription.user_id, func.count(CopySubscription.id))
            .where(
                CopySubscription.user_id.in_(user_ids),
                CopySubscription.status == "active",
            )
            .group_by(CopySubscription.user_id)
        )
    ).all():
        sub_counts[uid] = int(cnt)

    return running_counts, trade_counts, net_pnls, sub_counts
