import asyncio
import json
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.core.security import decrypt_secret
from app.models.domain import BotSession, DerivAccount, SiteSetting, TradeLog, User
from app.schemas.trading import BotStartIn
from app.services.bot_names import get_bot_display_name
from app.services.deriv_server_client import DerivAuthError, execute_deriv_contract
from app.services.recovery_math import MAX_DERIV_STAKE
from app.services.risk_guard import check_session_limits, compute_next_stake
from app.ws.connection_manager import ws_manager

MAX_CONCURRENT_BOTS_PER_USER = 5


@dataclass
class ActiveBotRuntime:
    session_id: int
    user_id: int
    account_login_id: str
    bot_slug: str
    current_stake: float
    step: int
    cum_loss: float
    task: asyncio.Task[None]
    pause_event: asyncio.Event


class BotEngine:
    """Async concurrent execution coordinator for Trade Insight automated bot sessions."""

    def __init__(self) -> None:
        self._sessions: Dict[int, ActiveBotRuntime] = {}
        self._user_bot_sessions: Dict[int, Dict[str, int]] = {}
        self._sandbox_balances: Dict[str, float] = {}

    @staticmethod
    def _default_sandbox_balance(account_type: str) -> float:
        return 10000.00 if account_type == "demo" else 250.00

    def get_sandbox_balance(self, login_id: str, account_type: str) -> float:
        if login_id not in self._sandbox_balances:
            self._sandbox_balances[login_id] = self._default_sandbox_balance(account_type)
        return self._sandbox_balances[login_id]

    def credit_sandbox_balance(self, login_id: str, account_type: str, delta: float) -> float:
        current = self.get_sandbox_balance(login_id, account_type)
        updated = round(current + delta, 2)
        self._sandbox_balances[login_id] = updated
        return updated

    async def get_sandbox_balance_db(self, db: AsyncSession, account: DerivAccount) -> float:
        if account.sandbox_balance is None:
            account.sandbox_balance = self._sandbox_balances.get(
                account.login_id, self._default_sandbox_balance(account.account_type)
            )
            await db.commit()
        bal = round(float(account.sandbox_balance), 2)
        self._sandbox_balances[account.login_id] = bal
        return bal

    async def credit_sandbox_balance_db(
        self, db: AsyncSession, account: DerivAccount, delta: float
    ) -> float:
        base = (
            float(account.sandbox_balance)
            if account.sandbox_balance is not None
            else self._sandbox_balances.get(
                account.login_id, self._default_sandbox_balance(account.account_type)
            )
        )
        updated = round(base + float(delta), 2)
        account.sandbox_balance = updated
        self._sandbox_balances[account.login_id] = updated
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

    def _cleanup_finished_for_user(self, user_id: int) -> Dict[str, int]:
        bot_map = self._user_bot_sessions.get(user_id)
        if not bot_map:
            return {}
        for slug, sid in list(bot_map.items()):
            rt = self._sessions.get(sid)
            if rt is None or rt.task.done():
                bot_map.pop(slug, None)
                self._sessions.pop(sid, None)
        if not bot_map:
            self._user_bot_sessions.pop(user_id, None)
            return {}
        return dict(bot_map)

    def get_active_session_ids(self, user_id: int) -> List[int]:
        bot_map = self._cleanup_finished_for_user(user_id)
        return list(bot_map.values())

    def get_active_session_id(
        self, user_id: int, bot_slug: Optional[str] = None
    ) -> Optional[int]:
        bot_map = self._cleanup_finished_for_user(user_id)
        if not bot_map:
            return None
        if bot_slug is not None:
            return bot_map.get(bot_slug)
        return max(bot_map.values())

    def get_runtime_snapshot(self, session_id: int) -> Optional[Dict[str, Any]]:
        rt = self._sessions.get(session_id)
        if not rt:
            return None
        return {
            "session_id": rt.session_id,
            "bot_slug": rt.bot_slug,
            "current_stake": rt.current_stake,
            "step": rt.step,
            "cum_loss": rt.cum_loss,
        }

    async def recover_orphaned_sessions(self) -> int:
        """Mark any pre-crash running/paused DB sessions cleanly on server startup."""
        recovered = 0
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(BotSession).where(
                        BotSession.status.in_(("running", "analyzing", "open_trade", "paused"))
                    )
                )
            ).scalars().all()
            for row in rows:
                if row.id not in self._sessions:
                    row.status = "stopped_server_restart"
                    row.ended_at = now
                    recovered += 1
            if recovered:
                await db.commit()
        return recovered

    async def stop_all_sessions(self) -> None:
        for sid, rt in list(self._sessions.items()):
            if not rt.task.done():
                rt.task.cancel()
                try:
                    await rt.task
                except asyncio.CancelledError:
                    pass
        self._sessions.clear()
        self._user_bot_sessions.clear()
        await self.recover_orphaned_sessions()

    async def start_session(
        self,
        user: User,
        account: DerivAccount,
        config: BotStartIn,
    ) -> BotSession:
        active_map = self._cleanup_finished_for_user(user.id)
        if config.bot_slug in active_map:
            existing_sid = active_map[config.bot_slug]
            raise ValueError(
                f"Bot '{config.bot_slug}' is already running on session #{existing_sid}. Stop it first."
            )
        if len(active_map) >= MAX_CONCURRENT_BOTS_PER_USER:
            raise ValueError(
                f"Maximum concurrent bot limit ({MAX_CONCURRENT_BOTS_PER_USER}) reached. Stop one before starting another."
            )

        initial_recovery = {
            "current_stake": round(config.stake, 2),
            "step": 0,
            "cum_loss": 0.0,
            "consecutive_losses": 0,
        }
        async with AsyncSessionLocal() as db:
            session_row = BotSession(
                user_id=user.id,
                account_login_id=account.login_id,
                bot_slug=config.bot_slug,
                mode=config.mode,
                market=config.market,
                config_json=json.dumps(config.model_dump()),
                recovery_state_json=json.dumps(initial_recovery),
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
        task = asyncio.create_task(
            self._run_loop(session_row.id, user.id, account.id, config),
            name=f"bot-session-{session_row.id}",
        )
        runtime = ActiveBotRuntime(
            session_id=session_row.id,
            user_id=user.id,
            account_login_id=account.login_id,
            bot_slug=config.bot_slug,
            current_stake=round(config.stake, 2),
            step=0,
            cum_loss=0.0,
            task=task,
            pause_event=pause_ev,
        )
        self._sessions[session_row.id] = runtime
        self._user_bot_sessions.setdefault(user.id, {})[config.bot_slug] = session_row.id
        return session_row

    async def pause_session(self, session_id: int, user_id: int) -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        if not rt or rt.user_id != user_id or rt.task.done():
            return None
        rt.pause_event.clear()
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
                    current_stake=rt.current_stake,
                    step=rt.step,
                    cum_loss=rt.cum_loss,
                )
                bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
                await ws_manager.emit_console_log(
                    user_id,
                    f"{bot_label} session #{row.id} paused by user.",
                    level="warn",
                    category="trades",
                )
            return row

    async def resume_session(self, session_id: int, user_id: int) -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        if not rt or rt.user_id != user_id or rt.task.done():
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
                    current_stake=rt.current_stake,
                    step=rt.step,
                    cum_loss=rt.cum_loss,
                )
                bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
                await ws_manager.emit_console_log(
                    user_id,
                    f"{bot_label} session #{row.id} resumed.",
                    level="success",
                    category="trades",
                )
        rt.pause_event.set()
        return row

    async def stop_session(self, session_id: int, user_id: int, reason: str = "stopped_manual") -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        last_stake = rt.current_stake if rt else None
        last_step = rt.step if rt else 0
        last_cum = rt.cum_loss if rt else 0.0

        if rt and rt.user_id == user_id:
            if not rt.task.done():
                rt.task.cancel()
                try:
                    await rt.task
                except asyncio.CancelledError:
                    pass
            self._sessions.pop(session_id, None)
            user_map = self._user_bot_sessions.get(user_id)
            if user_map and user_map.get(rt.bot_slug) == session_id:
                user_map.pop(rt.bot_slug, None)
                if not user_map:
                    self._user_bot_sessions.pop(user_id, None)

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
                current_stake=last_stake if last_stake is not None else row.stake,
                step=last_step,
                cum_loss=last_cum,
            )
            bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
            await ws_manager.emit_console_log(
                user_id,
                f"{bot_label} session #{row.id} stopped ({reason}) · Final P/L: {row.net_pnl:+.2f}",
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
        cum_loss: float = 0.0,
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
                "cum_loss": round(cum_loss, 2),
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
            if is_sandbox:
                async with AsyncSessionLocal() as db:
                    acc_db = (
                        await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
                    ).scalar_one_or_none()
                    if acc_db:
                        await self.get_sandbox_balance_db(db, acc_db)

            bot_label = get_bot_display_name(config.bot_slug) or config.bot_slug
            await ws_manager.emit_console_log(
                user_id,
                f"{bot_label} #{session_id} started on {config.market} ({config.contract_type} · {config.strategy.upper()} · Base ${config.stake:.2f})",
                level="success",
                category="trades",
            )

            while True:
                rt = self._sessions.get(session_id)
                if rt:
                    await rt.pause_event.wait()

                # 1. Analyzing phase
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="analyzing",
                    current_stake=current_stake,
                    step=step,
                    cum_loss=cum_loss,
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

                    updated_sandbox_bal: Optional[float] = None
                    if is_sandbox:
                        acc_db = (
                            await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
                        ).scalar_one_or_none()
                        if acc_db:
                            updated_sandbox_bal = await self.credit_sandbox_balance_db(db, acc_db, profit)
                        else:
                            updated_sandbox_bal = self.credit_sandbox_balance(acc.login_id, acc.account_type, profit)

                    await db.commit()
                    await db.refresh(session_row)
                    await db.refresh(trade_row)

                if is_sandbox and updated_sandbox_bal is not None:
                    await ws_manager.send_user_event(
                        "positions",
                        user_id,
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": acc.currency,
                            "balance": updated_sandbox_bal,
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
                        cum_loss=cum_loss,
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

                rt = self._sessions.get(session_id)
                if rt:
                    rt.current_stake = current_stake
                    rt.step = step
                    rt.cum_loss = cum_loss

                async with AsyncSessionLocal() as db:
                    s = (
                        await db.execute(select(BotSession).where(BotSession.id == session_id))
                    ).scalar_one_or_none()
                    if s:
                        s.recovery_state_json = json.dumps(
                            {
                                "current_stake": current_stake,
                                "step": step,
                                "cum_loss": cum_loss,
                                "consecutive_losses": consecutive_losses,
                            }
                        )
                        await db.commit()

                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="running",
                    current_stake=current_stake,
                    step=step,
                    cum_loss=cum_loss,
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
            self._sessions.pop(session_id, None)
            user_map = self._user_bot_sessions.get(user_id)
            if user_map and user_map.get(config.bot_slug) == session_id:
                user_map.pop(config.bot_slug, None)
                if not user_map:
                    self._user_bot_sessions.pop(user_id, None)


bot_engine = BotEngine()
