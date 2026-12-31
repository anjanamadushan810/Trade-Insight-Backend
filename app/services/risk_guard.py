import math
import re
from typing import Optional

from fastapi import HTTPException, status

from app.schemas.trading import BotStartIn, InstantTradeIn
from app.services.recovery_math import (
    MAX_DERIV_STAKE,
    compute_next_cumulative_recovery_stake,
    get_contract_profit_factor,
    get_suggested_multiplier,
)

ALLOWED_MARKETS = {
    "1HZ10V",
    "1HZ25V",
    "1HZ50V",
    "1HZ75V",
    "1HZ100V",
    "R_10",
    "R_25",
    "R_50",
    "R_75",
    "R_100",
    "RDBEAR",
    "RDBULL",
    "JD10",
    "JD25",
    "JD50",
    "JD75",
    "JD100",
}
BARRIER_CONTRACTS = {"DIGITOVER", "DIGITUNDER", "DIGITMATCH", "DIGITDIFF"}
NO_BARRIER_CONTRACTS = {"DIGITEVEN", "DIGITODD", "ACCU"}
_RELATIVE_OFFSET_RE = re.compile(r"^[+-]\d+(?:\.\d{1,6})?$")


def _ensure_finite_positive(value: float, label: str) -> None:
    if not math.isfinite(value) or value <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{label} must be a finite positive number.",
        )


def _validate_barrier(contract_type: str, barrier: Optional[str]) -> None:
    if contract_type in BARRIER_CONTRACTS:
        if barrier is None or not barrier.isdigit() or not (0 <= int(barrier) <= 9):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Contract '{contract_type}' requires a digit barrier between 0 and 9.",
            )
        digit = int(barrier)
        if contract_type == "DIGITOVER" and digit == 9:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="DIGITOVER barrier cannot be 9 (no digit is strictly above 9).",
            )
        if contract_type == "DIGITUNDER" and digit == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="DIGITUNDER barrier cannot be 0 (no digit is strictly below 0).",
            )
        return

    if contract_type in NO_BARRIER_CONTRACTS:
        if barrier is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Contract '{contract_type}' does not accept a barrier parameter.",
            )
        return

    # CALL / PUT optionally allow relative price offset barriers (e.g., '+0.04', '-0.04') for straddles
    if contract_type in ("CALL", "PUT") and barrier is not None:
        if not _RELATIVE_OFFSET_RE.match(barrier):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CALL/PUT barrier offset must be formatted like '+0.04' or '-0.04'.",
            )
        if abs(float(barrier)) <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="CALL/PUT relative barrier offset magnitude must be greater than 0.",
            )


def validate_bot_launch(
    payload: BotStartIn,
    account_type: str,
    min_stake: float = 0.35,
    max_stake: float = MAX_DERIV_STAKE,
) -> None:
    """Enforce server-side trading safety guardrails before starting any bot."""
    _ensure_finite_positive(payload.stake, "Stake")
    _ensure_finite_positive(payload.take_profit, "Take Profit")
    _ensure_finite_positive(payload.stop_loss, "Stop Loss")
    effective_max = min(MAX_DERIV_STAKE, max_stake)

    if payload.market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{payload.market}'.",
        )
    if payload.stake < min_stake or payload.stake > effective_max:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stake must be between {min_stake:.2f} and {effective_max:.2f}.",
        )
    if payload.stop_loss < payload.stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stop Loss must be greater than or equal to Base Stake.",
        )
    _validate_barrier(payload.contract_type, payload.barrier)
    if payload.strategy_config:
        sc = payload.strategy_config
        if sc.basket_markets:
            for mkt in sc.basket_markets:
                if mkt not in ALLOWED_MARKETS:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Unsupported basket market '{mkt}'.",
                    )
        if sc.straddle_offset is not None:
            clean = sc.straddle_offset.lstrip("+-")
            if not re.match(r"^\d+(?:\.\d{1,6})?$", clean) or float(clean) <= 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid straddle_offset format; expected positive numeric offset.",
                )
        if sc.pattern_tokens:
            allowed_tok = {"E", "O", "R", "F", "U"}
            if any(tok.upper() not in allowed_tok for tok in sc.pattern_tokens):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Pattern tokens must be E, O, R, F, or U.",
                )
    if account_type == "real" and not payload.confirm_real:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Real-account confirmation required before starting automated trading.",
        )


def validate_instant_trade(
    payload: InstantTradeIn,
    account_type: str,
    min_stake: float = 0.35,
    max_stake: float = MAX_DERIV_STAKE,
) -> None:
    """Enforce server-side guardrails on single-click or batch instant trades."""
    _ensure_finite_positive(payload.stake, "Stake")
    effective_max = min(MAX_DERIV_STAKE, max_stake)

    if payload.market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{payload.market}'.",
        )
    if payload.stake < min_stake or payload.stake > effective_max:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stake must be between {min_stake:.2f} and {effective_max:.2f}.",
        )
    _validate_barrier(payload.contract_type, payload.barrier)
    if account_type == "real" and not payload.confirm_real:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Real-account confirmation required before placing a live trade.",
        )


def compute_next_stake(
    strategy: str,
    base_stake: float,
    current_stake: float,
    won: bool,
    step: int,
    multiplier: float,
    max_steps: int,
    max_stake: float = MAX_DERIV_STAKE,
    cum_loss: float = 0.0,
    contract_type: Optional[str] = None,
    barrier: Optional[str] = None,
    growth_rate: Optional[float] = None,
    use_cumulative_recovery: bool = False,
) -> tuple[float, int]:
    """Return (next_stake, next_step) respecting martingale/anti-martingale and $5,000 Deriv cap."""
    effective_cap = min(MAX_DERIV_STAKE, max_stake)
    rounded_base = round(base_stake, 2)

    if strategy == "fixed":
        return rounded_base, 0

    if strategy == "martingale":
        if won:
            return rounded_base, 0
        next_step = step + 1
        if next_step >= max_steps:
            return rounded_base, 0
        if use_cumulative_recovery and contract_type:
            factor = get_contract_profit_factor(contract_type, barrier, growth_rate)
            suggested = get_suggested_multiplier(factor)
            if multiplier >= suggested - 0.05:
                nxt = compute_next_cumulative_recovery_stake(
                    rounded_base, cum_loss, factor, effective_cap
                )
                return nxt, next_step
        nxt = min(effective_cap, round(current_stake * multiplier, 2))
        return nxt, next_step

    if strategy == "anti_martingale":
        if not won:
            return rounded_base, 0
        next_step = step + 1
        if next_step >= max_steps:
            return rounded_base, 0
        nxt = min(effective_cap, round(current_stake * multiplier, 2))
        return nxt, next_step

    return rounded_base, 0


def check_session_limits(
    net_pnl: float,
    take_profit: float,
    stop_loss: float,
    consecutive_losses: int,
    max_consecutive_losses: int = 8,
) -> str | None:
    """Return terminal stop status if TP, SL, or circuit breaker is triggered."""
    if net_pnl >= take_profit:
        return "stopped_tp"
    if net_pnl <= -abs(stop_loss):
        return "stopped_sl"
    if consecutive_losses >= max_consecutive_losses:
        return "stopped_sl"
    return None
