import asyncio
import json
import random
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.security import decrypt_secret
from app.models.domain import BotSession, DerivAccount, SiteSetting, TradeLog, User
from app.schemas.trading import BotStartIn
from app.services.bot_names import get_bot_display_name
from app.services.deriv_server_client import DerivAuthError, execute_deriv_contract
from app.services.recovery_math import MAX_DERIV_STAKE
from app.services.risk_guard import check_session_limits, compute_next_stake
from app.ws.connection_manager import ws_manager


class BotEngine:
    """Async execution coordinator for Trade Insight automated trading sessions."""

    def __init__(self) -> None:
        # Maps session_id -> running asyncio.Task
        self._tasks: Dict[int, asyncio.Task[None]] = {}
        # Maps session_id -> asyncio.Event (set = running, cleared = paused)
        self._pause_events: Dict[int, asyncio.Event] = {}
        # Maps user_id -> active session_id
        self._user_active: Dict[int, int] = {}
        # In-memory sandbox balance tracker per login_id
        self._sandbox_balances: Dict[str, float] = {}

    def get_sandbox_balance(self, login_id: str, account_type: str) -> float:
        if login_id not in self._sandbox_balances:
            self._sandbox_balances[login_id] = 10000.00 if account_type == "demo" else 250.00
        return self._sandbox_balances[login_id]

    def credit_sandbox_balance(self, login_id: str, account_type: str, delta: float) -> float:
        current = self.get_sandbox_balance(login_id, account_type)
        updated = round(current + delta, 2)
        self._sandbox_balances[login_id] = updated
        return updated

    def simulate_contract_outcome(
        self,
        contract_type: str,
        stake: float,
        barrier: Optional[str] = None,
        growth_rate: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Realistic probability & payout simulation for Dev Sandbox mode."""
        b = int(barrier) if (barrier is not None and barrier.isdigit()) else 5
        if contract_type == "ACCU":
            rate = growth_rate or 0.02
            ticks_survived = random.randint(2, 7)
            hit_barrier = random.random() < (0.18 + rate * 4)
            if hit_barrier:
                won = False
                mult = 0.0
            else:
                won = True
                mult = (1.0 + rate) ** ticks_survived
        elif contract_type == "DIGITDIFF":
            win_prob, mult = 0.90, 1.09
            won = random.random() < win_prob
        elif contract_type == "DIGITMATCH":
            win_prob, mult = 0.10, 9.80
            won = random.random() < win_prob
        elif contract_type == "DIGITOVER":
            win_prob = max(0.10, (9 - b) / 10.0)
            mult = round(0.95 / win_prob, 2)
            won = random.random() < win_prob
        elif contract_type == "DIGITUNDER":
            win_prob = max(0.10, b / 10.0)
            mult = round(0.95 / win_prob, 2)
            won = random.random() < win_prob
        elif contract_type in ("CALL", "PUT") and barrier and barrier[0] in ("+", "-"):
            win_prob, mult = 0.42, 2.35
            won = random.random() < win_prob
        else:
            win_prob, mult = 0.52, 1.95
            won = random.random() < win_prob

        payout = round(stake * mult, 2) if won else 0.0
        profit = round(payout - stake, 2) if won else round(-stake, 2)
        return {
            "contract_id": f"SBX{random.randint(10000000, 99999999)}",
            "buy_price": round(stake, 2),
            "payout": payout,
            "profit": profit,
            "status": "won" if won else "lost",
        }

    def get_active_session_id(self, user_id: int) -> Optional[int]:
        sid = self._user_active.get(user_id)
        if sid is not None and sid in self._tasks and not self._tasks[sid].done():
            return sid
        self._user_active.pop(user_id, None)
        return None

    async def start_session(
        self,
        user: User,
        account: DerivAccount,
        config: BotStartIn,
    ) -> BotSession:
        existing_sid = self.get_active_session_id(user.id)
        if existing_sid is not None:
            raise ValueError(f"Bot session #{existing_sid} is already running. Stop it first.")

        async with AsyncSessionLocal() as db:
            session_row = BotSession(
                user_id=user.id,
                account_login_id=account.login_id,
                bot_slug=config.bot_slug,
                mode=config.mode,
                market=config.market,
                config_json=json.dumps(config.model_dump()),
                stake=config.stake,
                take_profit=config.take_profit,
                stop_loss=config.stop_loss,
                status="running",
                net_pnl=0.0,
                trades_count=0,
                wins_count=0,
            )
            db.add(session_row)
            await db.commit()
            await db.refresh(session_row)

        pause_ev = asyncio.Event()
        pause_ev.set()
        self._pause_events[session_row.id] = pause_ev

        task = asyncio.create_task(
            self._run_loop(session_row.id, user.id, account.id, config),
            name=f"bot-session-{session_row.id}",
        )
        self._tasks[session_row.id] = task
        self._user_active[user.id] = session_row.id
        return session_row

    async def pause_session(self, session_id: int, user_id: int) -> Optional[BotSession]:
        if self.get_active_session_id(user_id) != session_id:
            return None
        ev = self._pause_events.get(session_id)
        if ev:
            ev.clear()
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(BotSession).where(BotSession.id == session_id, BotSession.user_id == user_id)
                )
            ).scalar_one_or_none()
            if row:
                row.status = "paused"
                await db.commit()
                await db.refresh(row)
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=row,
                    phase="paused",
                    current_stake=row.stake,
                    step=0,
                )
                await ws_manager.emit_console_log(
                    user_id,
                    f"Cloud Pilot session #{row.id} paused by user.",
                    level="warn",
                    category="trades",
                )
            return row

    async def resume_session(self, session_id: int, user_id: int) -> Optional[BotSession]:
        if self.get_active_session_id(user_id) != session_id:
            return None
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(BotSession).where(BotSession.id == session_id, BotSession.user_id == user_id)
                )
            ).scalar_one_or_none()
            if row:
                row.status = "running"
                await db.commit()
                await db.refresh(row)
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=row,
                    phase="running",
                    current_stake=row.stake,
                    step=0,
                )
                await ws_manager.emit_console_log(
                    user_id,
                    f"Cloud Pilot session #{row.id} resumed.",
                    level="success",
                    category="trades",
                )
        ev = self._pause_events.get(session_id)
        if ev:
            ev.set()
        return row

    async def stop_session(self, session_id: int, user_id: int, reason: str = "stopped_manual") -> Optional[BotSession]:
        task = self._tasks.get(session_id)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self._tasks.pop(session_id, None)
        self._pause_events.pop(session_id, None)
        if self._user_active.get(user_id) == session_id:
            self._user_active.pop(user_id, None)

        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(BotSession).where(BotSession.id == session_id, BotSession.user_id == user_id)
                )
            ).scalar_one_or_none()
            if row and row.status in ("running", "analyzing", "open_trade", "paused"):
                row.status = reason
                row.ended_at = datetime.now(timezone.utc)
                await db.commit()
                await db.refresh(row)

        if row:
            await self._broadcast_bot_status(
                user_id=user_id,
                session_row=row,
                phase=reason,
                current_stake=row.stake,
                step=0,
            )
            await ws_manager.emit_console_log(
                user_id,
                f"Bot session #{row.id} stopped ({reason}) · Final P/L: {row.net_pnl:+.2f}",
                level="warn",
                category="trades",
            )
        return row

    async def _broadcast_bot_status(
        self,
        user_id: int,
        session_row: BotSession,
        phase: str,
        current_stake: float,
        step: int,
        last_trade: Optional[Dict[str, Any]] = None,
    ) -> None:
        await ws_manager.send_user_event(
            "bots",
            user_id,
            {
                "type": "bot_status",
                "session_id": session_row.id,
                "bot_slug": session_row.bot_slug,
                "market": session_row.market,
                "status": phase,
                "base_stake": session_row.stake,
                "current_stake": current_stake,
                "step": step,
                "take_profit": session_row.take_profit,
                "stop_loss": session_row.stop_loss,
                "net_pnl": round(session_row.net_pnl, 2),
                "trades_count": session_row.trades_count,
                "wins_count": session_row.wins_count,
                "last_trade": last_trade,
            },
        )

    async def _run_loop(
        self,
        session_id: int,
        user_id: int,
        account_id: int,
        config: BotStartIn,
    ) -> None:
        current_stake = round(config.stake, 2)
        step = 0
        cum_loss = 0.0
        consecutive_losses = 0

        try:
            async with AsyncSessionLocal() as db:
                acc = (
                    await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
                ).scalar_one_or_none()
                session_row = (
                    await db.execute(select(BotSession).where(BotSession.id == session_id))
                ).scalar_one()
                max_stake_setting = (
                    await db.execute(select(SiteSetting).where(SiteSetting.key == "max_stake"))
                ).scalar_one_or_none()
                max_stake_cap = float(max_stake_setting.value) if max_stake_setting else MAX_DERIV_STAKE

            if not acc:
                return

            token_plain = decrypt_secret(acc.encrypted_oauth_token)
            is_sandbox = token_plain.startswith("sandbox-")
            if is_sandbox and acc.login_id not in self._sandbox_balances:
                self._sandbox_balances[acc.login_id] = (
                    10000.00 if acc.account_type == "demo" else 250.00
                )

            await ws_manager.emit_console_log(
                user_id,
                f"AI Auto Trader #{session_id} started on {config.market} ({config.contract_type} · {config.strategy.upper()} · Base ${config.stake:.2f})",
                level="success",
                category="trades",
            )

            while True:
                pause_ev = self._pause_events.get(session_id)
                if pause_ev:
                    await pause_ev.wait()

                # 1. Analyzing phase
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="analyzing",
                    current_stake=current_stake,
                    step=step,
                )
                await ws_manager.emit_console_log(
                    user_id,
                    f"Analyzing {config.market} ticks (Stake ${current_stake:.2f} · Step {step + 1}/{config.max_steps})...",
                    level="info",
                    category="trades",
                )
                await asyncio.sleep(1.2 if is_sandbox else 0.6)

                # 2. Open trade phase
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="open_trade",
                    current_stake=current_stake,
                    step=step,
                )

                if is_sandbox:
                    await asyncio.sleep(1.1)
                    trade_result = self.simulate_contract_outcome(
                        contract_type=config.contract_type,
                        stake=current_stake,
                        barrier=config.barrier,
                        growth_rate=config.growth_rate,
                    )
                else:
                    trade_result = await execute_deriv_contract(
                        oauth_token=token_plain,
                        symbol=config.market,
                        contract_type=config.contract_type,
                        amount=current_stake,
                        duration=config.duration,
                        duration_unit=config.duration_unit,
                        currency=acc.currency,
                        barrier=config.barrier,
                        growth_rate=config.growth_rate,
                    )

                won = trade_result["status"] == "won"
                profit = float(trade_result["profit"])
                consecutive_losses = 0 if won else consecutive_losses + 1
                cum_loss = 0.0 if won else round(cum_loss + abs(profit), 2)

                # 3. Persist TradeLog & update BotSession
                async with AsyncSessionLocal() as db:
                    trade_row = TradeLog(
                        session_id=session_id,
                        user_id=user_id,
                        bot_slug=config.bot_slug,
                        account_login_id=acc.login_id,
                        deriv_contract_id=str(trade_result["contract_id"]),
                        market=config.market,
                        contract_type=config.contract_type,
                        barrier=config.barrier,
                        duration=config.duration,
                        duration_unit=config.duration_unit,
                        buy_price=float(trade_result["buy_price"]),
                        payout=float(trade_result["payout"]),
                        profit=profit,
                        status=trade_result["status"],
                        settled_at=datetime.now(timezone.utc),
                    )
                    db.add(trade_row)

                    session_row = (
                        await db.execute(select(BotSession).where(BotSession.id == session_id))
                    ).scalar_one()
                    session_row.net_pnl = round(session_row.net_pnl + profit, 2)
                    session_row.trades_count += 1
                    if won:
                        session_row.wins_count += 1
                    await db.commit()
                    await db.refresh(session_row)
                    await db.refresh(trade_row)

                if is_sandbox:
                    self._sandbox_balances[acc.login_id] = round(
                        self._sandbox_balances[acc.login_id] + profit, 2
                    )
                    await ws_manager.send_user_event(
                        "positions",
                        user_id,
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": acc.currency,
                            "balance": self._sandbox_balances[acc.login_id],
                            "needs_reconnect": False,
                            "sandbox": True,
                        },
                    )

                await ws_manager.emit_console_log(
                    user_id,
                    f"{'WON' if won else 'LOST'} #{trade_result['contract_id']} ({config.contract_type}) · {profit:+.2f} {acc.currency} · Session P/L: {session_row.net_pnl:+.2f}",
                    level="success" if won else "warn",
                    category="trades",
                )

                last_trade_payload = {
                    "id": trade_row.id,
                    "session_id": session_id,
                    "bot_slug": trade_row.bot_slug,
                    "bot_name": get_bot_display_name(trade_row.bot_slug),
                    "account_login_id": trade_row.account_login_id,
                    "deriv_contract_id": trade_row.deriv_contract_id,
                    "market": trade_row.market,
                    "contract_type": trade_row.contract_type,
                    "barrier": trade_row.barrier,
                    "duration": trade_row.duration,
                    "duration_unit": trade_row.duration_unit,
                    "buy_price": trade_row.buy_price,
                    "payout": trade_row.payout,
                    "profit": trade_row.profit,
                    "status": trade_row.status,
                    "executed_at": trade_row.executed_at.isoformat(),
                }

                # 4. Evaluate Take-Profit / Stop-Loss / Circuit Breaker
                stop_reason = check_session_limits(
                    net_pnl=session_row.net_pnl,
                    take_profit=config.take_profit,
                    stop_loss=config.stop_loss,
                    consecutive_losses=consecutive_losses,
                )

                if stop_reason:
                    async with AsyncSessionLocal() as db:
                        s = (
                            await db.execute(select(BotSession).where(BotSession.id == session_id))
                        ).scalar_one()
                        s.status = stop_reason
                        s.ended_at = datetime.now(timezone.utc)
                        await db.commit()
                        await db.refresh(s)
                        session_row = s

                    await self._broadcast_bot_status(
                        user_id=user_id,
                        session_row=session_row,
                        phase=stop_reason,
                        current_stake=current_stake,
                        step=step,
                        last_trade=last_trade_payload,
                    )
                    label = "Take Profit target reached" if stop_reason == "stopped_tp" else "Stop Loss limit triggered"
                    await ws_manager.emit_console_log(
                        user_id,
                        f"{label}! Session #{session_id} completed with P/L {session_row.net_pnl:+.2f} {acc.currency}.",
                        level="success" if stop_reason == "stopped_tp" else "error",
                        category="trades",
                    )
                    break

                current_stake, step = compute_next_stake(
                    strategy=config.strategy,
                    base_stake=config.stake,
                    current_stake=current_stake,
                    won=won,
                    step=step,
                    multiplier=config.multiplier,
                    max_steps=config.max_steps,
                    max_stake=max_stake_cap,
                    cum_loss=cum_loss,
                    contract_type=config.contract_type,
                    barrier=config.barrier,
                    growth_rate=config.growth_rate,
                    use_cumulative_recovery=True,
                )

                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="running",
                    current_stake=current_stake,
                    step=step,
                    last_trade=last_trade_payload,
                )
                await asyncio.sleep(0.5)

        except asyncio.CancelledError:
            raise
        except DerivAuthError as exc:
            async with AsyncSessionLocal() as db:
                acc_row = (
                    await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
                ).scalar_one_or_none()
                if acc_row:
                    acc_row.needs_reconnect = True
                    await ws_manager.send_user_event(
                        "positions",
                        user_id,
                        {
                            "type": "account_snapshot",
                            "login_id": acc_row.login_id,
                            "account_type": acc_row.account_type,
                            "currency": acc_row.currency,
                            "balance": 0.0,
                            "needs_reconnect": True,
                            "sandbox": False,
                        },
                    )
                s = (
                    await db.execute(select(BotSession).where(BotSession.id == session_id))
                ).scalar_one_or_none()
                if s:
                    s.status = "error"
                    s.ended_at = datetime.now(timezone.utc)
                await db.commit()
                if s:
                    await self._broadcast_bot_status(
                        user_id=user_id,
                        session_row=s,
                        phase="error",
                        current_stake=current_stake,
                        step=step,
                    )
            await ws_manager.emit_console_log(
                user_id,
                f"Bot session #{session_id} stopped — Deriv token expired: {exc}",
                level="error",
                category="trades",
            )
        except Exception as exc:
            async with AsyncSessionLocal() as db:
                s = (
                    await db.execute(select(BotSession).where(BotSession.id == session_id))
                ).scalar_one_or_none()
                if s:
                    s.status = "error"
                    s.ended_at = datetime.now(timezone.utc)
                    await db.commit()
                    await self._broadcast_bot_status(
                        user_id=user_id,
                        session_row=s,
                        phase="error",
                        current_stake=current_stake,
                        step=step,
                    )
            await ws_manager.emit_console_log(
                user_id,
                f"Bot session #{session_id} error: {exc}",
                level="error",
                category="trades",
            )
        finally:
            self._tasks.pop(session_id, None)
            self._pause_events.pop(session_id, None)
            if self._user_active.get(user_id) == session_id:
                self._user_active.pop(user_id, None)


bot_engine = BotEngine()
