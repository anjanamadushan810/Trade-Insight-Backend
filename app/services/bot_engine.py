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
from app.services.strategies import (
    CycleBasketManager,
    DigitFrequencyEvaluator,
    PatternVaultEvaluator,
    StraddleCompressionEvaluator,
    VirtualHookTracker,
)
from app.services.strategies.accumulator_runner import execute_accumulator_with_target
from app.services.tick_hub import tick_hub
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
                strategy_config_json=json.dumps(
                    config.strategy_config.model_dump() if config.strategy_config else {}
                ),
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

    async def pause_session(
        self,
        session_id: int,
        user_id: Optional[int],
        *,
        admin_override: bool = False,
    ) -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        if rt:
            if not admin_override and rt.user_id != user_id:
                return None
            if rt.task.done() and not admin_override:
                return None
            if not rt.task.done():
                rt.pause_event.clear()
        elif not admin_override:
            return None

        async with AsyncSessionLocal() as db:
            stmt = select(BotSession).where(BotSession.id == session_id)
            if not admin_override:
                stmt = stmt.where(BotSession.user_id == user_id)
            row = (await db.execute(stmt)).scalar_one_or_none()
            if not row or (
                row.status not in ("running", "analyzing", "open_trade")
                and not (admin_override and rt is not None)
            ):
                return None
            row.status = "paused"
            await db.commit()
            await db.refresh(row)

        target_uid = row.user_id
        current_stake = rt.current_stake if rt else row.stake
        step = rt.step if rt else 0
        cum_loss = rt.cum_loss if rt else 0.0
        await self._broadcast_bot_status(
            user_id=target_uid,
            session_row=row,
            phase="paused",
            current_stake=current_stake,
            step=step,
            cum_loss=cum_loss,
        )
        bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
        actor = "Admin" if admin_override else "user"
        await ws_manager.emit_console_log(
            target_uid,
            f"{bot_label} session #{row.id} paused by {actor}.",
            level="warn",
            category="trades",
        )
        return row

    async def resume_session(
        self,
        session_id: int,
        user_id: Optional[int],
        *,
        admin_override: bool = False,
    ) -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        if not rt or rt.task.done():
            return None
        if not admin_override and rt.user_id != user_id:
            return None

        async with AsyncSessionLocal() as db:
            stmt = select(BotSession).where(BotSession.id == session_id)
            if not admin_override:
                stmt = stmt.where(BotSession.user_id == user_id)
            row = (await db.execute(stmt)).scalar_one_or_none()
            if not row:
                return None
            row.status = "running"
            await db.commit()
            await db.refresh(row)

        target_uid = row.user_id
        await self._broadcast_bot_status(
            user_id=target_uid,
            session_row=row,
            phase="running",
            current_stake=rt.current_stake,
            step=rt.step,
            cum_loss=rt.cum_loss,
        )
        bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
        actor = "by Admin" if admin_override else ""
        suffix = f" {actor}" if actor else ""
        await ws_manager.emit_console_log(
            target_uid,
            f"{bot_label} session #{row.id} resumed{suffix}.",
            level="success",
            category="trades",
        )
        rt.pause_event.set()
        return row

    async def stop_session(
        self,
        session_id: int,
        user_id: Optional[int],
        reason: str = "stopped_manual",
        *,
        admin_override: bool = False,
    ) -> Optional[BotSession]:
        rt = self._sessions.get(session_id)
        last_stake = rt.current_stake if rt else None
        last_step = rt.step if rt else 0
        last_cum = rt.cum_loss if rt else 0.0

        if rt and (admin_override or rt.user_id == user_id):
            if not rt.task.done():
                rt.task.cancel()
                try:
                    await rt.task
                except asyncio.CancelledError:
                    pass
            self._sessions.pop(session_id, None)
            user_map = self._user_bot_sessions.get(rt.user_id)
            if user_map and user_map.get(rt.bot_slug) == session_id:
                user_map.pop(rt.bot_slug, None)
                if not user_map:
                    self._user_bot_sessions.pop(rt.user_id, None)

        async with AsyncSessionLocal() as db:
            stmt = select(BotSession).where(BotSession.id == session_id)
            if not admin_override:
                stmt = stmt.where(BotSession.user_id == user_id)
            row = (await db.execute(stmt)).scalar_one_or_none()
            if row and row.status in ("running", "analyzing", "open_trade", "paused"):
                row.status = reason
                row.ended_at = datetime.now(timezone.utc)
                await db.commit()
                await db.refresh(row)

        if row:
            await self._broadcast_bot_status(
                user_id=row.user_id,
                session_row=row,
                phase=reason,
                current_stake=last_stake if last_stake is not None else row.stake,
                step=last_step,
                cum_loss=last_cum,
            )
            bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
            await ws_manager.emit_console_log(
                row.user_id,
                f"{bot_label} session #{row.id} stopped ({reason}) · Final P/L: {row.net_pnl:+.2f}",
                level="warn",
                category="trades",
            )
        return row

    async def admin_kill_all_sessions(
        self, reason: str = "stopped_admin_killswitch"
    ) -> int:
        """Emergency global kill-switch: cancel all live tasks and halt all active DB sessions."""
        snapshots: dict[int, tuple[float, int, float]] = {}
        for sid, rt in list(self._sessions.items()):
            snapshots[sid] = (rt.current_stake, rt.step, rt.cum_loss)
            if not rt.task.done():
                rt.task.cancel()
                try:
                    await rt.task
                except asyncio.CancelledError:
                    pass
        self._sessions.clear()
        self._user_bot_sessions.clear()

        now = datetime.now(timezone.utc)
        stopped_rows: List[BotSession] = []
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(BotSession).where(
                        BotSession.status.in_(("running", "analyzing", "open_trade", "paused"))
                    )
                )
            ).scalars().all()
            for row in rows:
                row.status = reason
                row.ended_at = now
                stopped_rows.append(row)
            if stopped_rows:
                await db.commit()
                for row in stopped_rows:
                    await db.refresh(row)

        for row in stopped_rows:
            cur_stake, step, cum_loss = snapshots.get(row.id, (row.stake, 0, 0.0))
            await self._broadcast_bot_status(
                user_id=row.user_id,
                session_row=row,
                phase=reason,
                current_stake=cur_stake,
                step=step,
                cum_loss=cum_loss,
            )
            bot_label = get_bot_display_name(row.bot_slug) or row.bot_slug
            await ws_manager.emit_console_log(
                row.user_id,
                f"EMERGENCY KILL-SWITCH: {bot_label} session #{row.id} halted by Admin.",
                level="error",
                category="system",
            )
        return len(stopped_rows)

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

    @staticmethod
    def _evaluate_tick_signal(config: BotStartIn) -> tuple[bool, str, Optional[str], str]:
        """Evaluate configured tick-driven strategy; falls back smoothly in offline sandbox."""
        sc = config.strategy_config
        if not sc or sc.driver in ("immediate", "matrix_cycle", "accumulator", "straddle"):
            return True, config.contract_type, config.barrier, "Direct strategy entry"

        ticks = tick_hub.get_recent_ticks(config.market, sc.tick_window)
        if len(ticks) < 5:
            return True, config.contract_type, config.barrier, "Offline/warmup fallback entry"

        if sc.driver == "digit_frequency":
            barrier_digit = int(config.barrier) if (config.barrier and config.barrier.isdigit()) else 4
            dec = DigitFrequencyEvaluator.evaluate(
                ticks,
                freq_mode=sc.freq_mode,
                barrier_digit=barrier_digit,
                min_confidence=sc.min_confidence,
            )
            return dec.should_enter, dec.contract_type, dec.barrier, dec.reason

        if sc.driver == "pattern_vault":
            dec = PatternVaultEvaluator.match_sequence(
                ticks,
                pattern_tokens=sc.pattern_tokens or ["E", "E"],
                action_contract=config.contract_type,
                alphabet=sc.pattern_alphabet,
                barrier=config.barrier,
            )
            return dec.should_enter, dec.contract_type, dec.barrier, dec.reason

        if sc.driver == "zigzag":
            alpha = "RF" if config.contract_type in ("CALL", "PUT") else "EO"
            dec = PatternVaultEvaluator.match_zigzag(
                ticks,
                zigzag_length=sc.zigzag_length,
                alphabet=alpha,
            )
            return dec.should_enter, dec.contract_type, dec.barrier, dec.reason

        return True, config.contract_type, config.barrier, "Default entry"

    async def _execute_single_leg(
        self,
        *,
        is_sandbox: bool,
        oauth_token: str,
        market: str,
        contract_type: str,
        stake: float,
        duration: int,
        duration_unit: str,
        currency: str,
        barrier: Optional[str],
        growth_rate: Optional[float],
        accu_target_profit: Optional[float] = None,
        accu_target_ticks: Optional[int] = None,
    ) -> Dict[str, Any]:
        if contract_type == "ACCU":
            if is_sandbox:
                await asyncio.sleep(0.55)
            return await execute_accumulator_with_target(
                is_sandbox=is_sandbox,
                oauth_token=oauth_token,
                symbol=market,
                stake=stake,
                currency=currency,
                growth_rate=growth_rate or 0.03,
                target_profit=accu_target_profit,
                target_ticks=accu_target_ticks or 4,
            )

        if is_sandbox:
            await asyncio.sleep(0.65)
            return self.simulate_contract_outcome(
                contract_type=contract_type,
                stake=stake,
                barrier=barrier,
                growth_rate=growth_rate,
            )

        return await execute_deriv_contract(
            oauth_token=oauth_token,
            symbol=market,
            contract_type=contract_type,
            amount=stake,
            duration=duration,
            duration_unit=duration_unit,
            currency=currency,
            barrier=barrier,
            growth_rate=growth_rate,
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
        sc = config.strategy_config
        driver = sc.driver if sc else "immediate"
        virtual_hook = (
            VirtualHookTracker(
                threshold=sc.virtual_loss_threshold,
                back_to_virtual_on_win=sc.back_to_virtual_on_win,
            )
            if sc and sc.virtual_loss_threshold > 0
            else None
        )
        cycle_manager = (
            CycleBasketManager(
                markets=sc.basket_markets or [config.market],
                base_stake=config.stake,
                contract_type=config.contract_type,
                barrier=config.barrier,
                cycle_recovery=sc.cycle_recovery,
                max_stake=MAX_DERIV_STAKE,
            )
            if driver == "matrix_cycle"
            else None
        )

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
                if cycle_manager:
                    cycle_manager.max_stake = min(MAX_DERIV_STAKE, max_stake_cap)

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
                f"{bot_label} #{session_id} started on {config.market} ({config.contract_type} · {driver.upper()} · Base ${config.stake:.2f})",
                level="success",
                category="trades",
            )

            while True:
                rt = self._sessions.get(session_id)
                if rt:
                    await rt.pause_event.wait()

                # 1. Analyzing phase & Strategy Driver Evaluation
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="analyzing",
                    current_stake=current_stake,
                    step=step,
                    cum_loss=cum_loss,
                )

                should_enter, active_ctype, active_barrier, reason = self._evaluate_tick_signal(config)
                if not should_enter:
                    await asyncio.sleep(0.6)
                    continue

                if virtual_hook and not virtual_hook.armed_live:
                    sim_v = self.simulate_contract_outcome(
                        contract_type=active_ctype,
                        stake=config.stake,
                        barrier=active_barrier,
                        growth_rate=config.growth_rate,
                    )
                    armed = virtual_hook.record_virtual_outcome(sim_v["status"] == "won")
                    await ws_manager.emit_console_log(
                        user_id,
                        f"[{bot_label}] Virtual Hook {virtual_hook.virtual_loss_streak}/{virtual_hook.threshold} ({'ARMED' if armed else 'SHADOW'})",
                        level="info" if not armed else "warn",
                        category="trades",
                    )
                    if not armed:
                        await asyncio.sleep(0.6)
                        continue

                await ws_manager.emit_console_log(
                    user_id,
                    f"Analyzing {config.market} ({reason} · Stake ${current_stake:.2f} · Step {step + 1}/{config.max_steps})...",
                    level="info",
                    category="trades",
                )
                await asyncio.sleep(0.5 if is_sandbox else 0.35)

                # 2. Open trade phase (single, matrix_cycle basket, or straddle pair)
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase="open_trade",
                    current_stake=current_stake,
                    step=step,
                    cum_loss=cum_loss,
                )

                settled_legs: List[tuple[str, str, Optional[str], Dict[str, Any]]] = []
                if cycle_manager:
                    active_legs = cycle_manager.get_active_legs()
                    leg_results = await asyncio.gather(
                        *[
                            self._execute_single_leg(
                                is_sandbox=is_sandbox,
                                oauth_token=token_plain,
                                market=leg.market,
                                contract_type=cycle_manager.contract_type,
                                stake=leg.next_stake,
                                duration=config.duration,
                                duration_unit=config.duration_unit,
                                currency=acc.currency,
                                barrier=cycle_manager.barrier,
                                growth_rate=config.growth_rate,
                            )
                            for leg in active_legs
                        ]
                    )
                    outcomes: Dict[str, float] = {}
                    for leg, res in zip(active_legs, leg_results):
                        settled_legs.append(
                            (leg.market, cycle_manager.contract_type, cycle_manager.barrier, res)
                        )
                        outcomes[leg.market] = float(res["profit"])
                    cycle_done = cycle_manager.record_outcomes(outcomes)
                    if cycle_done:
                        await ws_manager.emit_console_log(
                            user_id,
                            f"[{bot_label}] All {len(cycle_manager.legs)} cycle markets won! Starting new cycle.",
                            level="success",
                            category="trades",
                        )
                elif driver == "straddle":
                    offset = (sc.straddle_offset if sc and sc.straddle_offset else "0.25").lstrip("+-")
                    ticks = tick_hub.get_recent_ticks(config.market, sc.tick_window if sc else 20)
                    compressed, up_b, low_b, _ = StraddleCompressionEvaluator.evaluate(
                        ticks,
                        offset=offset,
                        window=min(30, sc.tick_window if sc else 20),
                        max_compression_pct=sc.max_compression_pct if sc else 0.003,
                    )
                    if len(ticks) >= 20 and not compressed:
                        await asyncio.sleep(0.5)
                        continue
                    pair_res = await asyncio.gather(
                        self._execute_single_leg(
                            is_sandbox=is_sandbox,
                            oauth_token=token_plain,
                            market=config.market,
                            contract_type="CALL",
                            stake=current_stake,
                            duration=config.duration,
                            duration_unit=config.duration_unit,
                            currency=acc.currency,
                            barrier=up_b,
                            growth_rate=None,
                        ),
                        self._execute_single_leg(
                            is_sandbox=is_sandbox,
                            oauth_token=token_plain,
                            market=config.market,
                            contract_type="PUT",
                            stake=current_stake,
                            duration=config.duration,
                            duration_unit=config.duration_unit,
                            currency=acc.currency,
                            barrier=low_b,
                            growth_rate=None,
                        ),
                    )
                    settled_legs.append((config.market, "CALL", up_b, pair_res[0]))
                    settled_legs.append((config.market, "PUT", low_b, pair_res[1]))
                else:
                    single_res = await self._execute_single_leg(
                        is_sandbox=is_sandbox,
                        oauth_token=token_plain,
                        market=config.market,
                        contract_type=active_ctype,
                        stake=current_stake,
                        duration=config.duration,
                        duration_unit=config.duration_unit,
                        currency=acc.currency,
                        barrier=active_barrier,
                        growth_rate=config.growth_rate,
                        accu_target_profit=sc.accu_target_profit if sc else None,
                        accu_target_ticks=sc.accu_target_ticks if sc else None,
                    )
                    settled_legs.append((config.market, active_ctype, active_barrier, single_res))

                round_profit = round(sum(float(r["profit"]) for _, _, _, r in settled_legs), 2)
                won = round_profit > 0 if driver == "straddle" else (round_profit >= 0)
                if virtual_hook:
                    virtual_hook.record_live_outcome(won)
                consecutive_losses = 0 if won else consecutive_losses + 1
                cum_loss = 0.0 if won else round(cum_loss + abs(round_profit), 2)

                # 3. Persist TradeLogs & update BotSession
                last_saved_row: Optional[TradeLog] = None
                async with AsyncSessionLocal() as db:
                    for mkt, ctype, bar, res in settled_legs:
                        trade_row = TradeLog(
                            session_id=session_id,
                            user_id=user_id,
                            bot_slug=config.bot_slug,
                            account_login_id=acc.login_id,
                            deriv_contract_id=str(res["contract_id"]),
                            market=mkt,
                            contract_type=ctype,
                            barrier=bar,
                            duration=config.duration,
                            duration_unit=config.duration_unit,
                            buy_price=float(res["buy_price"]),
                            payout=float(res["payout"]),
                            profit=float(res["profit"]),
                            status=res["status"],
                            settled_at=datetime.now(timezone.utc),
                        )
                        db.add(trade_row)
                        last_saved_row = trade_row

                    session_row = (
                        await db.execute(select(BotSession).where(BotSession.id == session_id))
                    ).scalar_one()
                    session_row.net_pnl = round(session_row.net_pnl + round_profit, 2)
                    session_row.trades_count += len(settled_legs)
                    session_row.wins_count += sum(
                        1 for _, _, _, r in settled_legs if r["status"] == "won"
                    )

                    updated_sandbox_bal: Optional[float] = None
                    if is_sandbox:
                        acc_db = (
                            await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
                        ).scalar_one_or_none()
                        if acc_db:
                            updated_sandbox_bal = await self.credit_sandbox_balance_db(db, acc_db, round_profit)
                        else:
                            updated_sandbox_bal = self.credit_sandbox_balance(
                                acc.login_id, acc.account_type, round_profit
                            )

                    await db.commit()
                    await db.refresh(session_row)
                    if last_saved_row is not None:
                        await db.refresh(last_saved_row)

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

                trade_row = last_saved_row
                profit = round_profit
                await ws_manager.emit_console_log(
                    user_id,
                    f"{'WON' if won else 'LOST'} #{trade_row.deriv_contract_id if trade_row else '-'} ({active_ctype}) · {profit:+.2f} {acc.currency} · Session P/L: {session_row.net_pnl:+.2f}",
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
                if not won and config.strategy == "martingale" and step == 0:
                    cum_loss = 0.0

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

                next_phase = "running" if (rt is None or rt.pause_event.is_set()) else "paused"
                await self._broadcast_bot_status(
                    user_id=user_id,
                    session_row=session_row,
                    phase=next_phase,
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
