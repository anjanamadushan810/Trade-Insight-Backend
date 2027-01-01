from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.domain import CopyStrategy, CopySubscription, DerivAccount, User
from app.schemas.ecosystem import CopyStrategyOut, CopySubscribeIn, CopySubscriptionOut
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.governance_guards import (
    ensure_account_connected,
    ensure_platform_open_and_get_max_stake,
)
from app.ws.connection_manager import ws_manager

router = APIRouter(prefix="/copy-trading", tags=["copy-trading"])

SPARKLINES = {
    "quantum-trend-alpha": [100, 112, 109, 125, 141, 136, 152, 168, 174, 190, 205, 224],
    "digit-shield-conservative": [100, 104, 108, 112, 115, 121, 125, 130, 134, 140, 144, 150],
    "volatility-scalper-pro": [100, 118, 97, 129, 145, 131, 168, 195, 179, 218, 241, 271],
    "evening-parity-pulse": [100, 106, 114, 108, 121, 129, 124, 139, 148, 156, 162, 175],
}


def _active_account(user: User) -> DerivAccount | None:
    for acc in user.accounts:
        if acc.is_active:
            return acc
    return user.accounts[0] if user.accounts else None


@router.get("/strategies", response_model=List[CopyStrategyOut])
async def list_copy_strategies(db: AsyncSession = Depends(get_db)) -> List[CopyStrategyOut]:
    rows = (
        await db.execute(
            select(CopyStrategy)
            .where(CopyStrategy.is_active.is_(True))
            .order_by(CopyStrategy.is_featured.desc(), CopyStrategy.total_pnl.desc())
        )
    ).scalars().all()
    return [
        CopyStrategyOut(
            id=r.id,
            slug=r.slug,
            name=r.name,
            description=r.description,
            risk_level=r.risk_level,
            win_rate=r.win_rate,
            total_pnl=r.total_pnl,
            drawdown=r.drawdown,
            is_featured=r.is_featured,
            sparkline=SPARKLINES.get(r.slug, [100, 105, 110, 114, 120]),
        )
        for r in rows
    ]


@router.get("/subscriptions", response_model=List[CopySubscriptionOut])
async def list_my_subscriptions(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[CopySubscriptionOut]:
    subs = (
        await db.execute(
            select(CopySubscription)
            .where(CopySubscription.user_id == user.id)
            .order_by(CopySubscription.id.desc())
        )
    ).scalars().all()
    strategies = {
        s.id: s.name
        for s in (await db.execute(select(CopyStrategy))).scalars().all()
    }
    return [
        CopySubscriptionOut(
            id=sub.id,
            strategy_id=sub.strategy_id,
            strategy_name=strategies.get(sub.strategy_id, "Strategy"),
            account_login_id=sub.account_login_id,
            stake_override=sub.stake_override,
            take_profit=sub.take_profit,
            stop_loss=sub.stop_loss,
            status=sub.status,
            net_pnl=sub.net_pnl,
        )
        for sub in subs
    ]


@router.post("/subscribe", response_model=CopySubscriptionOut)
async def subscribe_copy_strategy(
    payload: CopySubscribeIn,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CopySubscriptionOut:
    max_stake = await ensure_platform_open_and_get_max_stake(db)
    acc = ensure_account_connected(_active_account(user))
    if payload.stake_override > max_stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stake override exceeds platform max_stake (${max_stake:.2f})",
        )
    if acc.account_type == "real" and not payload.confirm_real:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Real-account confirmation required to follow a copy strategy",
        )
    if payload.stop_loss < payload.stake_override:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stop loss must be >= Stake override",
        )

    strategy = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.id == payload.strategy_id))
    ).scalar_one_or_none()
    if not strategy or not strategy.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy not found")

    sub = CopySubscription(
        user_id=user.id,
        strategy_id=strategy.id,
        account_login_id=acc.login_id,
        stake_override=payload.stake_override,
        take_profit=payload.take_profit,
        stop_loss=payload.stop_loss,
        status="active",
        net_pnl=0.0,
    )
    db.add(sub)
    await db.flush()
    await record_audit_event(
        db,
        user_id=user.id,
        action="copy_trading.subscribe",
        resource_type="copy_subscription",
        resource_id=str(sub.id),
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={
            "strategy_id": strategy.id,
            "stake_override": payload.stake_override,
            "account_type": acc.account_type,
        },
    )
    await db.commit()
    await db.refresh(sub)

    await ws_manager.emit_console_log(
        user.id,
        f"Subscribed to Copy Strategy '{strategy.name}' on {acc.login_id} (${payload.stake_override:.2f}/trade)",
        level="success",
        category="trades",
    )

    return CopySubscriptionOut(
        id=sub.id,
        strategy_id=sub.strategy_id,
        strategy_name=strategy.name,
        account_login_id=sub.account_login_id,
        stake_override=sub.stake_override,
        take_profit=sub.take_profit,
        stop_loss=sub.stop_loss,
        status=sub.status,
        net_pnl=sub.net_pnl,
    )


@router.post("/subscriptions/{sub_id}/toggle", response_model=CopySubscriptionOut)
async def toggle_copy_subscription(
    sub_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CopySubscriptionOut:
    sub = (
        await db.execute(
            select(CopySubscription).where(
                CopySubscription.id == sub_id, CopySubscription.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")

    next_status = "paused" if sub.status == "active" else "active"
    if next_status == "active":
        await ensure_platform_open_and_get_max_stake(db)
        strat = (
            await db.execute(select(CopyStrategy).where(CopyStrategy.id == sub.strategy_id))
        ).scalar_one_or_none()
        if not strat or not strat.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Copy strategy is currently disabled",
            )
        linked_acc = next((a for a in user.accounts if a.login_id == sub.account_login_id), None)
        ensure_account_connected(linked_acc)
        if sub.status in ("paused_tp", "paused_sl"):
            sub.net_pnl = 0.0
    sub.status = next_status
    await record_audit_event(
        db,
        user_id=user.id,
        action="copy_trading.toggle",
        resource_type="copy_subscription",
        resource_id=str(sub.id),
        account_login_id=sub.account_login_id,
        ip_address=extract_client_ip(request),
        detail={"status": sub.status},
    )
    await db.commit()
    await db.refresh(sub)
    strategy = (
        await db.execute(select(CopyStrategy).where(CopyStrategy.id == sub.strategy_id))
    ).scalar_one_or_none()
    return CopySubscriptionOut(
        id=sub.id,
        strategy_id=sub.strategy_id,
        strategy_name=strategy.name if strategy else "Strategy",
        account_login_id=sub.account_login_id,
        stake_override=sub.stake_override,
        take_profit=sub.take_profit,
        stop_loss=sub.stop_loss,
        status=sub.status,
        net_pnl=sub.net_pnl,
    )


@router.delete("/subscriptions/{sub_id}")
async def unsubscribe_copy_strategy(
    sub_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    sub = (
        await db.execute(
            select(CopySubscription).where(
                CopySubscription.id == sub_id, CopySubscription.user_id == user.id
            )
        )
    ).scalar_one_or_none()
    if not sub:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Subscription not found")
    await record_audit_event(
        db,
        user_id=user.id,
        action="copy_trading.unsubscribe",
        resource_type="copy_subscription",
        resource_id=str(sub.id),
        account_login_id=sub.account_login_id,
        ip_address=extract_client_ip(request),
    )
    await db.delete(sub)
    await db.commit()
    return {"status": "unsubscribed", "id": sub_id}
