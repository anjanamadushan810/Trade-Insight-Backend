from fastapi import HTTPException, status

from app.schemas.trading import BotStartIn, InstantTradeIn

ALLOWED_MARKETS = {"1HZ100V", "1HZ75V", "1HZ50V", "1HZ25V", "1HZ10V", "R_100", "R_75", "R_50", "R_25", "R_10"}
BARRIER_CONTRACTS = {"DIGITOVER", "DIGITUNDER", "DIGITMATCH", "DIGITDIFF"}


def _validate_barrier(contract_type: str, barrier: str | None) -> None:
    if contract_type in BARRIER_CONTRACTS:
        if barrier is None or not barrier.isdigit() or not (0 <= int(barrier) <= 9):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Contract '{contract_type}' requires a digit barrier between 0 and 9.",
            )


def validate_bot_launch(
    payload: BotStartIn,
    account_type: str,
    min_stake: float = 0.35,
    max_stake: float = 500.0,
) -> None:
    """Enforce server-side trading safety guardrails before starting any bot."""
    if payload.market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{payload.market}'.",
        )
    if payload.stake < min_stake or payload.stake > max_stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stake must be between {min_stake:.2f} and {max_stake:.2f}.",
        )
    if payload.stop_loss < payload.stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stop Loss must be greater than or equal to Base Stake.",
        )
    _validate_barrier(payload.contract_type, payload.barrier)
    if account_type == "real" and not payload.confirm_real:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Real-account confirmation required before starting automated trading.",
        )


def validate_instant_trade(
    payload: InstantTradeIn,
    account_type: str,
    min_stake: float = 0.35,
    max_stake: float = 500.0,
) -> None:
    """Enforce server-side guardrails on single-click instant trades."""
    if payload.market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{payload.market}'.",
        )
    if payload.stake < min_stake or payload.stake > max_stake:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Stake must be between {min_stake:.2f} and {max_stake:.2f}.",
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
    max_stake: float = 500.0,
) -> tuple[float, int]:
    """Return (next_stake, next_step) respecting martingale/anti-martingale step caps."""
    if strategy == "fixed":
        return round(base_stake, 2), 0

    if strategy == "martingale":
        if won:
            return round(base_stake, 2), 0
        next_step = step + 1
        if next_step >= max_steps:
            return round(base_stake, 2), 0
        nxt = min(max_stake, round(current_stake * multiplier, 2))
        return nxt, next_step

    if strategy == "anti_martingale":
        if not won:
            return round(base_stake, 2), 0
        next_step = step + 1
        if next_step >= max_steps:
            return round(base_stake, 2), 0
        nxt = min(max_stake, round(current_stake * multiplier, 2))
        return nxt, next_step

    return round(base_stake, 2), 0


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
