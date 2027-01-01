import asyncio
import csv
import io
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.rate_limiter import enforce_user_rate_limit
from app.core.security import decrypt_secret
from app.models.domain import DerivAccount, SiteSetting, TradeLog, User
from app.schemas.trading import (
    BatchTradeIn,
    BatchTradeOut,
    BotStatsBucketOut,
    BotStatsSummaryOut,
    InstantTradeIn,
    TradeLogOut,
    TradeSummaryOut,
)
from app.services.audit_service import extract_client_ip, record_audit_event
from app.services.bot_engine import bot_engine
from app.services.bot_names import get_bot_display_name
from app.services.deriv_server_client import DerivAuthError, execute_deriv_contract
from app.services.governance_guards import (
    ensure_account_connected,
    ensure_bot_enabled,
    ensure_platform_open_and_get_max_stake,
)
from app.services.risk_guard import validate_instant_trade
from app.services.strategies.accumulator_runner import execute_accumulator_with_target
from app.ws.connection_manager import ws_manager

router = APIRouter(prefix="/trades", tags=["trades"])


def _to_trade_out(row: TradeLog) -> TradeLogOut:
    return TradeLogOut(
        id=row.id,
        session_id=row.session_id,
        bot_slug=row.bot_slug,
        bot_name=get_bot_display_name(row.bot_slug),
        account_login_id=row.account_login_id,
        deriv_contract_id=row.deriv_contract_id,
        market=row.market,
        contract_type=row.contract_type,
        barrier=row.barrier,
        duration=row.duration,
        duration_unit=row.duration_unit,
        buy_price=row.buy_price,
        payout=row.payout,
        profit=row.profit,
        status=row.status,
        executed_at=row.executed_at,
        settled_at=row.settled_at,
    )


def _active_account(user: User) -> DerivAccount | None:
    for acc in user.accounts:
        if acc.is_active:
            return acc
    return user.accounts[0] if user.accounts else None


@router.post("/execute", response_model=TradeLogOut)
async def execute_instant_trade(
    payload: InstantTradeIn,
    request: Request,
    user: User = Depends(enforce_user_rate_limit("trade_execute", 60, 60)),
    db: AsyncSession = Depends(get_db),
) -> TradeLogOut:
    """Execute a single instant trade from Digit Pulse, Quick Digit Pad, or manual pads."""
    max_stake = await ensure_platform_open_and_get_max_stake(db)
    await ensure_bot_enabled(db, payload.bot_slug)
    acc = ensure_account_connected(_active_account(user))
    validate_instant_trade(payload, account_type=acc.account_type, max_stake=max_stake)

    token_plain = decrypt_secret(acc.encrypted_oauth_token)
    is_sandbox = token_plain.startswith("sandbox-")

    if is_sandbox:
        await asyncio.sleep(0.35)
        if payload.contract_type == "ACCU":
            result = await execute_accumulator_with_target(
                is_sandbox=True,
                oauth_token=token_plain,
                symbol=payload.market,
                stake=payload.stake,
                currency=acc.currency,
                growth_rate=payload.growth_rate or 0.03,
                target_profit=payload.accu_target_profit,
                target_ticks=payload.accu_target_ticks or 4,
            )
        else:
            result = bot_engine.simulate_contract_outcome(
                contract_type=payload.contract_type,
                stake=payload.stake,
                barrier=payload.barrier,
                growth_rate=payload.growth_rate,
            )
    else:
        try:
            result = await execute_deriv_contract(
                oauth_token=token_plain,
                symbol=payload.market,
                contract_type=payload.contract_type,
                amount=payload.stake,
                duration=payload.duration,
                duration_unit=payload.duration_unit,
                currency=acc.currency,
                barrier=payload.barrier,
                growth_rate=payload.growth_rate,
                accu_target_profit=payload.accu_target_profit,
                accu_target_ticks=payload.accu_target_ticks,
            )
        except DerivAuthError as exc:
            acc.needs_reconnect = True
            await db.commit()
            await ws_manager.send_user_event(
                "positions",
                user.id,
                {
                    "type": "account_snapshot",
                    "login_id": acc.login_id,
                    "account_type": acc.account_type,
                    "currency": acc.currency,
                    "balance": 0.0,
                    "needs_reconnect": True,
                    "sandbox": False,
                },
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Deriv authorization expired; please reconnect account: {exc}",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    trade_row = TradeLog(
        session_id=None,
        user_id=user.id,
        bot_slug=payload.bot_slug,
        account_login_id=acc.login_id,
        deriv_contract_id=str(result["contract_id"]),
        market=payload.market,
        contract_type=payload.contract_type,
        barrier=payload.barrier,
        duration=payload.duration,
        duration_unit=payload.duration_unit,
        buy_price=float(result["buy_price"]),
        payout=float(result["payout"]),
        profit=float(result["profit"]),
        status=result["status"],
        settled_at=datetime.now(timezone.utc),
    )
    db.add(trade_row)
    await record_audit_event(
        db,
        user_id=user.id,
        action="trade.execute",
        resource_type="trade_log",
        resource_id=str(result["contract_id"]),
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={
            "bot_slug": payload.bot_slug,
            "market": payload.market,
            "contract_type": payload.contract_type,
            "stake": payload.stake,
            "account_type": acc.account_type,
        },
    )
    if is_sandbox:
        new_bal = await bot_engine.credit_sandbox_balance_db(db, acc, float(result["profit"]))
        await db.commit()
    else:
        await db.commit()
    await db.refresh(trade_row)

    if is_sandbox:
        await ws_manager.send_user_event(
            "positions",
            user.id,
            {
                "type": "account_snapshot",
                "login_id": acc.login_id,
                "account_type": acc.account_type,
                "currency": acc.currency,
                "balance": new_bal,
                "needs_reconnect": False,
                "sandbox": True,
            },
        )

    won = result["status"] == "won"
    bot_label = get_bot_display_name(payload.bot_slug) or "Terminal"
    await ws_manager.emit_console_log(
        user.id,
        f"[{bot_label}] {'WON' if won else 'LOST'} #{result['contract_id']} ({payload.market} · {payload.contract_type}) · {float(result['profit']):+.2f} {acc.currency}",
        level="success" if won else "warn",
        category="trades",
    )

    return _to_trade_out(trade_row)


@router.post("/execute-batch", response_model=BatchTradeOut)
async def execute_batch_trades(
    payload: BatchTradeIn,
    request: Request,
    user: User = Depends(enforce_user_rate_limit("trade_batch", 30, 60)),
    db: AsyncSession = Depends(get_db),
) -> BatchTradeOut:
    """Simultaneous multi-market / dual-leg execution for Multi-Strike, Matrix Grid & Twin Execution."""
    max_stake = await ensure_platform_open_and_get_max_stake(db)
    await ensure_bot_enabled(db, payload.bot_slug)
    acc = ensure_account_connected(_active_account(user))

    for leg in payload.trades:
        await ensure_bot_enabled(db, leg.bot_slug)
        leg_checked = leg.model_copy(update={"confirm_real": payload.confirm_real or leg.confirm_real})
        validate_instant_trade(leg_checked, account_type=acc.account_type, max_stake=max_stake)

    total_exposure = round(sum(leg.stake for leg in payload.trades), 2)
    if total_exposure > max_stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Batch total exposure (${total_exposure:.2f}) exceeds platform max_stake (${max_stake:.2f}).",
        )

    token_plain = decrypt_secret(acc.encrypted_oauth_token)
    is_sandbox = token_plain.startswith("sandbox-")

    async def _run_leg(leg: InstantTradeIn) -> dict:
        if is_sandbox:
            await asyncio.sleep(0.25)
            return bot_engine.simulate_contract_outcome(
                contract_type=leg.contract_type,
                stake=leg.stake,
                barrier=leg.barrier,
                growth_rate=leg.growth_rate,
            )
        return await execute_deriv_contract(
            oauth_token=token_plain,
            symbol=leg.market,
            contract_type=leg.contract_type,
            amount=leg.stake,
            duration=leg.duration,
            duration_unit=leg.duration_unit,
            currency=acc.currency,
            barrier=leg.barrier,
            growth_rate=leg.growth_rate,
        )

    outcomes = await asyncio.gather(
        *(_run_leg(leg) for leg in payload.trades),
        return_exceptions=True,
    )

    saved_rows: list[TradeLog] = []
    total_profit = 0.0
    wins = 0
    first_auth_err: Optional[DerivAuthError] = None
    first_val_err: Optional[ValueError] = None

    for leg, res in zip(payload.trades, outcomes):
        if isinstance(res, DerivAuthError):
            if first_auth_err is None:
                first_auth_err = res
            continue
        if isinstance(res, Exception):
            if first_val_err is None:
                first_val_err = ValueError(str(res))
            continue

        profit = float(res["profit"])
        total_profit = round(total_profit + profit, 2)
        if res["status"] == "won":
            wins += 1
        row_slug = leg.bot_slug or payload.bot_slug
        row = TradeLog(
            session_id=None,
            user_id=user.id,
            bot_slug=row_slug,
            account_login_id=acc.login_id,
            deriv_contract_id=str(res["contract_id"]),
            market=leg.market,
            contract_type=leg.contract_type,
            barrier=leg.barrier,
            duration=leg.duration,
            duration_unit=leg.duration_unit,
            buy_price=float(res["buy_price"]),
            payout=float(res["payout"]),
            profit=profit,
            status=res["status"],
            settled_at=datetime.now(timezone.utc),
        )
        db.add(row)
        saved_rows.append(row)

    if first_auth_err is not None:
        acc.needs_reconnect = True
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Deriv authorization expired; please reconnect account: {first_auth_err}",
        ) from first_auth_err
    if first_val_err is not None:
        if saved_rows:
            await db.commit()
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(first_val_err)) from first_val_err

    await record_audit_event(
        db,
        user_id=user.id,
        action="trade.execute_batch",
        resource_type="trade_batch",
        resource_id=str(len(saved_rows)),
        account_login_id=acc.login_id,
        ip_address=extract_client_ip(request),
        detail={
            "bot_slug": payload.bot_slug or (payload.trades[0].bot_slug if payload.trades else None),
            "legs": len(saved_rows),
            "total_exposure": total_exposure,
            "account_type": acc.account_type,
        },
    )
    if is_sandbox:
        new_bal = await bot_engine.credit_sandbox_balance_db(db, acc, total_profit)
    await db.commit()
    for r in saved_rows:
        await db.refresh(r)

    if is_sandbox:
        await ws_manager.send_user_event(
            "positions",
            user.id,
            {
                "type": "account_snapshot",
                "login_id": acc.login_id,
                "account_type": acc.account_type,
                "currency": acc.currency,
                "balance": new_bal,
                "needs_reconnect": False,
                "sandbox": True,
            },
        )

    await ws_manager.emit_console_log(
        user.id,
        f"Batch executed {len(saved_rows)} legs ({wins}/{len(saved_rows)} won) · Net P/L: {total_profit:+.2f} {acc.currency}",
        level="success" if total_profit >= 0 else "warn",
        category="trades",
    )

    return BatchTradeOut(
        total=len(saved_rows),
        wins=wins,
        total_profit=total_profit,
        trades=[_to_trade_out(r) for r in saved_rows],
    )


@router.get("", response_model=TradeSummaryOut)
async def list_trades(
    limit: int = Query(default=40, ge=1, le=200),
    bot_slug: Optional[str] = Query(default=None),
    account_login_id: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TradeSummaryOut:
    stmt = select(TradeLog).where(TradeLog.user_id == user.id)
    if bot_slug:
        stmt = stmt.where(TradeLog.bot_slug == bot_slug)
    if account_login_id:
        stmt = stmt.where(TradeLog.account_login_id == account_login_id)
    stmt = stmt.order_by(TradeLog.id.desc())

    all_rows = (await db.execute(stmt)).scalars().all()

    total = len(all_rows)
    wins = sum(1 for t in all_rows if t.status == "won")
    losses = sum(1 for t in all_rows if t.status == "lost")
    net_pnl = round(sum(t.profit for t in all_rows), 2)
    win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0

    limited = all_rows[:limit]
    return TradeSummaryOut(
        total_trades=total,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        net_pnl=net_pnl,
        trades=[_to_trade_out(t) for t in limited],
    )


@router.get("/summary-by-bot", response_model=BotStatsSummaryOut)
async def summarize_trades_by_bot(
    account_login_id: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BotStatsSummaryOut:
    """Return persistent per-bot All-Time P/L, Win, Loss & Trade counts for HUD sync."""
    stmt = select(TradeLog).where(TradeLog.user_id == user.id)
    if account_login_id:
        stmt = stmt.where(TradeLog.account_login_id == account_login_id)

    rows = (await db.execute(stmt)).scalars().all()
    grouped: dict[str, dict] = defaultdict(lambda: {"trades": 0, "wins": 0, "losses": 0, "pnl": 0.0})
    for r in rows:
        slug = r.bot_slug or "terminal"
        bucket = grouped[slug]
        bucket["trades"] += 1
        if r.status == "won":
            bucket["wins"] += 1
        elif r.status == "lost":
            bucket["losses"] += 1
        bucket["pnl"] = round(bucket["pnl"] + float(r.profit), 2)

    buckets = [
        BotStatsBucketOut(
            bot_slug=slug,
            bot_name=get_bot_display_name(slug) or slug.title(),
            account_login_id=account_login_id,
            trades_count=stats["trades"],
            wins_count=stats["wins"],
            losses_count=stats["losses"],
            win_rate=round((stats["wins"] / stats["trades"]) * 100, 1) if stats["trades"] > 0 else 0.0,
            net_pnl=stats["pnl"],
        )
        for slug, stats in sorted(grouped.items())
    ]
    return BotStatsSummaryOut(account_login_id=account_login_id, buckets=buckets)


@router.get("/export")
async def export_trades_csv(
    bot_slug: Optional[str] = Query(default=None),
    account_login_id: Optional[str] = Query(default=None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    stmt = select(TradeLog).where(TradeLog.user_id == user.id)
    if bot_slug:
        stmt = stmt.where(TradeLog.bot_slug == bot_slug)
    if account_login_id:
        stmt = stmt.where(TradeLog.account_login_id == account_login_id)
    stmt = stmt.order_by(TradeLog.id.desc())

    rows = (await db.execute(stmt)).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "ID",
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
            "Executed At",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r.id,
                get_bot_display_name(r.bot_slug) or r.bot_slug or "Terminal",
                r.account_login_id or "",
                r.deriv_contract_id or "",
                r.market,
                r.contract_type,
                r.barrier or "",
                f"{r.buy_price:.2f}",
                f"{r.payout:.2f}",
                f"{r.profit:.2f}",
                r.status,
                r.executed_at.isoformat(),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_insight_journal.csv"},
    )
