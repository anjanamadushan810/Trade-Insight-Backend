import json
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.rate_limiter import enforce_user_rate_limit
from app.models.domain import BotSession, DerivAccount, SiteSetting, User
from app.schemas.trading import BotSessionOut, BotStartIn
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.bot_engine import bot_engine
from app.services.governance_guards import (
    ensure_account_connected,
    ensure_bot_enabled,
    ensure_platform_open_and_get_max_stake,
)
from app.services.risk_guard import validate_bot_launch

router = APIRouter(prefix="/bots", tags=["bots"])


def _to_session_out(row: BotSession) -> BotSessionOut:
    try:
        cfg = json.loads(row.config_json or "{}")
    except json.JSONDecodeError:
        cfg = {}
    rt = bot_engine.get_runtime_snapshot(row.id)
    if rt:
        current_stake = float(rt["current_stake"])
        step = int(rt["step"])
        cum_loss = float(rt["cum_loss"])
    else:
        try:
            rec = json.loads(row.recovery_state_json or "{}")
        except json.JSONDecodeError:
            rec = {}
        current_stake = float(rec.get("current_stake", row.stake))
        step = int(rec.get("step", 0))
        cum_loss = float(rec.get("cum_loss", 0.0))

    return BotSessionOut(
        id=row.id,
        account_login_id=row.account_login_id,
        bot_slug=row.bot_slug,
        mode=row.mode,
        market=row.market,
        status=row.status,
        stake=row.stake,
        current_stake=current_stake,
        step=step,
        cum_loss=cum_loss,
        take_profit=row.take_profit,
        stop_loss=row.stop_loss,
        net_pnl=round(row.net_pnl, 2),
        trades_count=row.trades_count,
        wins_count=row.wins_count,
        started_at=row.started_at,
        ended_at=row.ended_at,
        config=cfg,
    )


def _get_active_account(user: User) -> Optional[DerivAccount]:
    for acc in user.accounts:
        if acc.is_active:
            return acc
    return user.accounts[0] if user.accounts else None


@router.post("/start", response_model=BotSessionOut)
async def start_bot(
    payload: BotStartIn,
    request: Request,
    user: User = Depends(enforce_user_rate_limit("bot_start", 25, 60)),
    db: AsyncSession = Depends(get_db),
) -> BotSessionOut:
    max_stake = await ensure_platform_open_and_get_max_stake(db)
    await ensure_bot_enabled(db, payload.bot_slug)
    acc = ensure_account_connected(_get_active_account(user))

    validate_bot_launch(payload, account_type=acc.account_type, max_stake=max_stake)

    try:
        row = await bot_engine.start_session(user=user, account=acc, config=payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    await record_audit_event(
        db,
        user_id=user.id,
        action="bot.start",
        resource_type="bot_session",
        resource_id=str(row.id),
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={
            "bot_slug": payload.bot_slug,
            "market": payload.market,
            "contract_type": payload.contract_type,
            "stake": payload.stake,
            "multiplier": payload.multiplier,
            "max_steps": payload.max_steps,
            "account_type": acc.account_type,
        },
        commit=True,
    )
    return _to_session_out(row)


@router.post("/{session_id}/stop", response_model=BotSessionOut)
async def stop_bot(
    session_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BotSessionOut:
    row = await bot_engine.stop_session(session_id=session_id, user_id=user.id)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bot session not found",
        )
    await record_audit_event(
        db,
        user_id=user.id,
        action="bot.stop",
        resource_type="bot_session",
        resource_id=str(row.id),
        account_login_id=row.account_login_id,
        ip_address=extract_client_ip(request),
        detail={"bot_slug": row.bot_slug, "status": row.status, "net_pnl": row.net_pnl},
        commit=True,
    )
    return _to_session_out(row)


@router.post("/{session_id}/pause", response_model=BotSessionOut)
async def pause_bot(
    session_id: int,
    user: User = Depends(get_current_user),
) -> BotSessionOut:
    row = await bot_engine.pause_session(session_id=session_id, user_id=user.id)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active bot session not found",
        )
    return _to_session_out(row)


@router.post("/{session_id}/resume", response_model=BotSessionOut)
async def resume_bot(
    session_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BotSessionOut:
    await ensure_platform_open_and_get_max_stake(db)
    sess_row = (
        await db.execute(
            select(BotSession).where(BotSession.id == session_id, BotSession.user_id == user.id)
        )
    ).scalar_one_or_none()
    if sess_row:
        await ensure_bot_enabled(db, sess_row.bot_slug)
        acc = next((a for a in user.accounts if a.login_id == sess_row.account_login_id), None)
        ensure_account_connected(acc)

    row = await bot_engine.resume_session(session_id=session_id, user_id=user.id)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Paused bot session not found",
        )
    return _to_session_out(row)


@router.get("/active", response_model=Optional[BotSessionOut])
async def get_active_bot(
    bot_slug: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Optional[BotSessionOut]:
    sid = bot_engine.get_active_session_id(user.id, bot_slug=bot_slug)
    if sid is None:
        return None
    row = (
        await db.execute(
            select(BotSession).where(BotSession.id == sid, BotSession.user_id == user.id)
        )
    ).scalar_one_or_none()
    return _to_session_out(row) if row else None


@router.get("/active-all", response_model=List[BotSessionOut])
async def list_all_active_bots(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[BotSessionOut]:
    sids = bot_engine.get_active_session_ids(user.id)
    if not sids:
        return []
    rows = (
        await db.execute(
            select(BotSession)
            .where(BotSession.id.in_(sids), BotSession.user_id == user.id)
            .order_by(BotSession.id.desc())
        )
    ).scalars().all()
    return [_to_session_out(r) for r in rows]


@router.get("/sessions", response_model=List[BotSessionOut])
async def list_bot_sessions(
    limit: int = 15,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> List[BotSessionOut]:
    rows = (
        await db.execute(
            select(BotSession)
            .where(BotSession.user_id == user.id)
            .order_by(BotSession.id.desc())
            .limit(min(50, max(1, limit)))
        )
    ).scalars().all()
    return [_to_session_out(r) for r in rows]
