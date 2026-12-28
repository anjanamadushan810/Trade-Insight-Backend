import asyncio
import csv
import io
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.security import decrypt_secret
from app.models.domain import DerivAccount, SiteSetting, TradeLog, User
from app.schemas.trading import BatchTradeIn, BatchTradeOut, InstantTradeIn, TradeLogOut, TradeSummaryOut
from app.services.bot_engine import bot_engine
from app.services.deriv_server_client import execute_deriv_contract
from app.services.risk_guard import validate_instant_trade
from app.ws.connection_manager import ws_manager

router = APIRouter(prefix="/trades", tags=["trades"])


def _active_account(user: User) -> DerivAccount | None:
    for acc in user.accounts:
        if acc.is_active:
            return acc
    return user.accounts[0] if user.accounts else None


@router.post("/execute", response_model=TradeLogOut)
async def execute_instant_trade(
    payload: InstantTradeIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TradeLogOut:
    """Execute a single instant trade from Digit Pulse, Tick Radar, or manual pads."""
    acc = _active_account(user)
    if not acc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No linked Deriv account found.",
        )

    max_stake_setting = (
        await db.execute(select(SiteSetting).where(SiteSetting.key == "max_stake"))
    ).scalar_one_or_none()
    max_stake = float(max_stake_setting.value) if max_stake_setting else 500.0
    validate_instant_trade(payload, account_type=acc.account_type, max_stake=max_stake)

    token_plain = decrypt_secret(acc.encrypted_oauth_token)
    is_sandbox = token_plain.startswith("sandbox-")

    if is_sandbox:
        await asyncio.sleep(0.35)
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
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    trade_row = TradeLog(
        session_id=None,
        user_id=user.id,
        deriv_contract_id=str(result["contract_id"]),
        market=payload.market,
        contract_type=payload.contract_type,
        buy_price=float(result["buy_price"]),
        payout=float(result["payout"]),
        profit=float(result["profit"]),
        status=result["status"],
        settled_at=datetime.now(timezone.utc),
    )
    db.add(trade_row)
    await db.commit()
    await db.refresh(trade_row)

    if is_sandbox:
        new_bal = bot_engine.credit_sandbox_balance(
            acc.login_id, acc.account_type, float(result["profit"])
        )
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
    await ws_manager.emit_console_log(
        user.id,
        f"Instant {'WON' if won else 'LOST'} #{result['contract_id']} ({payload.market} · {payload.contract_type}) · {float(result['profit']):+.2f} {acc.currency}",
        level="success" if won else "warn",
        category="trades",
    )

    return TradeLogOut.model_validate(trade_row)


@router.post("/execute-batch", response_model=BatchTradeOut)
async def execute_batch_trades(
    payload: BatchTradeIn,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BatchTradeOut:
    """Simultaneous multi-market / dual-leg execution for Multi-Strike, Matrix Grid & Twin Execution."""
    acc = _active_account(user)
    if not acc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No linked Deriv account found.",
        )

    max_stake_setting = (
        await db.execute(select(SiteSetting).where(SiteSetting.key == "max_stake"))
    ).scalar_one_or_none()
    max_stake = float(max_stake_setting.value) if max_stake_setting else 500.0

    for leg in payload.trades:
        leg_checked = leg.model_copy(update={"confirm_real": payload.confirm_real or leg.confirm_real})
        validate_instant_trade(leg_checked, account_type=acc.account_type, max_stake=max_stake)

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

    try:
        results = await asyncio.gather(*(_run_leg(leg) for leg in payload.trades))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    saved_rows: list[TradeLog] = []
    total_profit = 0.0
    wins = 0
    for leg, res in zip(payload.trades, results):
        profit = float(res["profit"])
        total_profit = round(total_profit + profit, 2)
        if res["status"] == "won":
            wins += 1
        row = TradeLog(
            session_id=None,
            user_id=user.id,
            deriv_contract_id=str(res["contract_id"]),
            market=leg.market,
            contract_type=leg.contract_type,
            buy_price=float(res["buy_price"]),
            payout=float(res["payout"]),
            profit=profit,
            status=res["status"],
            settled_at=datetime.now(timezone.utc),
        )
        db.add(row)
        saved_rows.append(row)

    await db.commit()
    for r in saved_rows:
        await db.refresh(r)

    if is_sandbox:
        new_bal = bot_engine.credit_sandbox_balance(acc.login_id, acc.account_type, total_profit)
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
        trades=[TradeLogOut.model_validate(r) for r in saved_rows],
    )


@router.get("", response_model=TradeSummaryOut)
async def list_trades(
    limit: int = 40,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TradeSummaryOut:
    all_rows = (
        await db.execute(
            select(TradeLog)
            .where(TradeLog.user_id == user.id)
            .order_by(TradeLog.id.desc())
        )
    ).scalars().all()

    total = len(all_rows)
    wins = sum(1 for t in all_rows if t.status == "won")
    losses = sum(1 for t in all_rows if t.status == "lost")
    net_pnl = round(sum(t.profit for t in all_rows), 2)
    win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0

    limited = all_rows[: min(100, max(1, limit))]
    return TradeSummaryOut(
        total_trades=total,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        net_pnl=net_pnl,
        trades=[TradeLogOut.model_validate(t) for t in limited],
    )


@router.get("/export")
async def export_trades_csv(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    rows = (
        await db.execute(
            select(TradeLog)
            .where(TradeLog.user_id == user.id)
            .order_by(TradeLog.id.desc())
        )
    ).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "Contract ID", "Market", "Contract Type", "Stake", "Payout", "Profit", "Status", "Executed At"]
    )
    for r in rows:
        writer.writerow(
            [
                r.id,
                r.deriv_contract_id or "",
                r.market,
                r.contract_type,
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
