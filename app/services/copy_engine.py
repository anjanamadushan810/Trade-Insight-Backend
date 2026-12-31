from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.database import AsyncSessionLocal
from app.core.security import decrypt_secret
from app.models.domain import CopyStrategy, CopySubscription, DerivAccount, TradeLog, User
from app.services.audit_service import record_audit_event
from app.services.bot_engine import bot_engine
from app.services.deriv_server_client import DerivAuthError, execute_deriv_contract
from app.services.recovery_math import MAX_DERIV_STAKE
from app.services.risk_guard import ALLOWED_MARKETS, _validate_barrier
from app.ws.connection_manager import ws_manager


class CopyTradingDispatcher:
    """
    Executes mirrored trades for active CopySubscription followers when a master
    CopyStrategy fires, while enforcing each subscriber's own TP/SL & stake bounds.
    """

    async def dispatch_master_signal(
        self,
        *,
        strategy_slug: str,
        market: str,
        contract_type: str,
        barrier: Optional[str] = None,
        duration: int = 1,
        duration_unit: str = "t",
        growth_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        if market not in ALLOWED_MARKETS:
            raise ValueError(f"Unsupported copy-trade market '{market}'")
        _validate_barrier(contract_type, barrier)

        executed = 0
        skipped = 0
        paused_limits = 0

        async with AsyncSessionLocal() as db:
            strategy = (
                await db.execute(
                    select(CopyStrategy).where(
                        CopyStrategy.slug == strategy_slug, CopyStrategy.is_active.is_(True)
                    )
                )
            ).scalar_one_or_none()
            if not strategy:
                return {"strategy_slug": strategy_slug, "executed": 0, "skipped": 0, "paused_limits": 0}

            subs = (
                await db.execute(
                    select(CopySubscription).where(
                        CopySubscription.strategy_id == strategy.id,
                        CopySubscription.status == "active",
                    )
                )
            ).scalars().all()

            for sub in subs:
                # Enforce existing TP / SL before opening any mirrored trade
                if sub.net_pnl >= sub.take_profit:
                    sub.status = "paused_tp"
                    paused_limits += 1
                    await db.commit()
                    continue
                if sub.net_pnl <= -abs(sub.stop_loss):
                    sub.status = "paused_sl"
                    paused_limits += 1
                    await db.commit()
                    continue

                stake = round(float(sub.stake_override), 2)
                if stake < 0.35 or stake > MAX_DERIV_STAKE:
                    skipped += 1
                    continue

                user = (
                    await db.execute(
                        select(User)
                        .options(selectinload(User.accounts))
                        .where(User.id == sub.user_id)
                    )
                ).scalar_one_or_none()
                if not user or not user.is_active:
                    skipped += 1
                    continue

                # Strict ownership check: only trade on the account bound to this subscription
                acc: Optional[DerivAccount] = next(
                    (a for a in user.accounts if a.login_id == sub.account_login_id),
                    None,
                )
                if not acc or acc.needs_reconnect:
                    skipped += 1
                    continue

                token_plain = decrypt_secret(acc.encrypted_oauth_token)
                is_sandbox = token_plain.startswith("sandbox-")

                try:
                    if is_sandbox:
                        res = bot_engine.simulate_contract_outcome(
                            contract_type=contract_type,
                            stake=stake,
                            barrier=barrier,
                            growth_rate=growth_rate,
                        )
                    else:
                        res = await execute_deriv_contract(
                            oauth_token=token_plain,
                            symbol=market,
                            contract_type=contract_type,
                            amount=stake,
                            duration=duration,
                            duration_unit=duration_unit,
                            currency=acc.currency,
                            barrier=barrier,
                            growth_rate=growth_rate,
                        )
                except DerivAuthError:
                    acc.needs_reconnect = True
                    sub.status = "paused"
                    await db.commit()
                    skipped += 1
                    continue
                except ValueError:
                    skipped += 1
                    continue

                profit = float(res["profit"])
                sub.net_pnl = round(sub.net_pnl + profit, 2)

                trade_row = TradeLog(
                    session_id=None,
                    user_id=user.id,
                    bot_slug="copy-trading",
                    account_login_id=acc.login_id,
                    deriv_contract_id=str(res["contract_id"]),
                    market=market,
                    contract_type=contract_type,
                    barrier=barrier,
                    duration=duration,
                    duration_unit=duration_unit,
                    buy_price=float(res["buy_price"]),
                    payout=float(res["payout"]),
                    profit=profit,
                    status=res["status"],
                    settled_at=datetime.now(timezone.utc),
                )
                db.add(trade_row)

                new_sandbox_bal: Optional[float] = None
                if is_sandbox:
                    new_sandbox_bal = await bot_engine.credit_sandbox_balance_db(db, acc, profit)

                limit_note = ""
                if sub.net_pnl >= sub.take_profit:
                    sub.status = "paused_tp"
                    paused_limits += 1
                    limit_note = " · TP reached (Auto-Paused)"
                elif sub.net_pnl <= -abs(sub.stop_loss):
                    sub.status = "paused_sl"
                    paused_limits += 1
                    limit_note = " · SL reached (Auto-Paused)"

                await record_audit_event(
                    db,
                    user_id=user.id,
                    action="copy_trade.execute",
                    resource_type="copy_subscription",
                    resource_id=str(sub.id),
                    account_login_id=acc.login_id,
                    detail={
                        "strategy_slug": strategy_slug,
                        "market": market,
                        "contract_type": contract_type,
                        "stake": stake,
                        "profit": profit,
                        "status_after": sub.status,
                    },
                )
                await db.commit()
                executed += 1

                if is_sandbox and new_sandbox_bal is not None:
                    await ws_manager.send_user_event(
                        "positions",
                        user.id,
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": acc.currency,
                            "balance": new_sandbox_bal,
                            "needs_reconnect": False,
                            "sandbox": True,
                        },
                    )

                await ws_manager.emit_console_log(
                    user.id,
                    f"[Copy: {strategy.name}] {market} {contract_type} -> {res['status'].upper()} ({profit:+.2f} {acc.currency} · Sub P/L {sub.net_pnl:+.2f}){limit_note}",
                    level="success" if profit >= 0 else "warn",
                    category="trades",
                )

        return {
            "strategy_slug": strategy_slug,
            "executed": executed,
            "skipped": skipped,
            "paused_limits": paused_limits,
        }


copy_engine = CopyTradingDispatcher()
