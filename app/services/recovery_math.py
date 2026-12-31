import math
from typing import Optional

MAX_DERIV_STAKE = 5000.0
MAX_RECOVERY_STEPS = 100

_OVER_FACTORS: dict[int, float] = {
    0: 0.07,
    1: 0.22,
    2: 0.40,
    3: 0.60,
    4: 0.95,
    5: 1.40,
    6: 2.15,
    7: 3.70,
    8: 8.50,
}

_UNDER_FACTORS: dict[int, float] = {
    1: 8.50,
    2: 3.70,
    3: 2.15,
    4: 1.40,
    5: 0.95,
    6: 0.60,
    7: 0.40,
    8: 0.22,
    9: 0.07,
}


def get_contract_profit_factor(
    contract_type: str,
    barrier: Optional[str] = None,
    growth_rate: Optional[float] = None,
    ticks_needed: int = 4,
) -> float:
    """Return approximate net profit factor (profit / stake) for Deriv contract types."""
    if contract_type == "DIGITDIFF":
        return 0.096
    if contract_type == "DIGITMATCH":
        return 8.0
    if contract_type in ("DIGITEVEN", "DIGITODD"):
        return 0.95
    if contract_type == "DIGITOVER":
        try:
            b = int(barrier) if barrier is not None else 4
        except ValueError:
            b = 4
        if b in _OVER_FACTORS:
            return _OVER_FACTORS[b]
        prob = max(0.1, (9 - b) / 10.0)
        return max(0.07, round((0.95 / prob) - 1.0, 2))
    if contract_type == "DIGITUNDER":
        try:
            b = int(barrier) if barrier is not None else 5
        except ValueError:
            b = 5
        if b in _UNDER_FACTORS:
            return _UNDER_FACTORS[b]
        prob = max(0.1, b / 10.0)
        return max(0.07, round((0.95 / prob) - 1.0, 2))
    if contract_type == "ACCU":
        rate = growth_rate if growth_rate is not None else 0.03
        return max(0.03, ((1.0 + rate) ** max(1, ticks_needed)) - 1.0)
    if contract_type in ("CALL", "PUT") and barrier and barrier[0] in ("+", "-"):
        # Relative barrier offset contracts have higher payout asymmetry
        return 1.35
    return 0.85


def get_suggested_multiplier(profit_factor: float) -> float:
    """Return exact minimum multiplier to recover 1 loss + base profit in a single win."""
    safe = max(0.01, profit_factor)
    return min(50.0, math.ceil((1.0 + (1.0 / safe)) * 100.0) / 100.0)


def compute_next_cumulative_recovery_stake(
    base_stake: float,
    cum_loss: float,
    profit_factor: float,
    max_stake: float = MAX_DERIV_STAKE,
) -> float:
    """Compute exact cumulative break-even + target base profit stake capped at Deriv ceiling."""
    safe = max(0.01, profit_factor)
    target_base_profit = base_stake * safe
    exact_next = math.ceil(((cum_loss + target_base_profit) / safe) * 100.0) / 100.0
    return min(max_stake, max(round(base_stake, 2), exact_next))


def compute_max_feasible_steps(
    base_stake: float,
    multiplier: float,
    profit_factor: float,
    use_exact_cumulative: bool,
    max_stake: float = MAX_DERIV_STAKE,
) -> int:
    """Compute how many Martingale recovery steps fit inside Deriv's max stake limit."""
    safe_base = max(0.35, base_stake)
    safe_cap = min(MAX_DERIV_STAKE, max(safe_base, max_stake))
    steps = 0
    cum_loss = 0.0
    curr_stake = safe_base

    for _ in range(MAX_RECOVERY_STEPS):
        cum_loss += curr_stake
        if use_exact_cumulative:
            nxt = compute_next_cumulative_recovery_stake(safe_base, cum_loss, profit_factor, safe_cap * 10.0)
        else:
            nxt = math.ceil((curr_stake * max(1.0, multiplier)) * 100.0) / 100.0
        if nxt > safe_cap:
            break
        steps += 1
        curr_stake = nxt
        if multiplier <= 1.0 and not use_exact_cumulative:
            return MAX_RECOVERY_STEPS

    return max(1, steps)
