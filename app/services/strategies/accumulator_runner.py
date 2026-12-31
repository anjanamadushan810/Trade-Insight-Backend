import random
from typing import Any, Dict, Optional

from app.services.deriv_server_client import execute_deriv_contract


async def execute_accumulator_with_target(
    *,
    is_sandbox: bool,
    oauth_token: str,
    symbol: str,
    stake: float,
    currency: str = "USD",
    growth_rate: float = 0.03,
    target_profit: Optional[float] = None,
    target_ticks: int = 4,
) -> Dict[str, Any]:
    """
    Execute an ACCU contract with target profit / target tick count auto-sell.
    In live mode, PooledDerivSession monitors proposal_open_contract and triggers `sell`
    immediately upon hitting target_profit or target_ticks.
    """
    if is_sandbox:
        # Simulate survival probability per tick ~ (1 - knockout_chance)
        knockout_prob_per_tick = 0.02 + growth_rate * 1.6
        cur_value = stake
        survived_all = True
        for _ in range(max(1, target_ticks)):
            if random.random() < knockout_prob_per_tick:
                survived_all = False
                break
            cur_value = round(cur_value * (1.0 + growth_rate), 4)
            if target_profit is not None and (cur_value - stake) >= target_profit:
                break

        if not survived_all:
            return {
                "contract_id": f"SBX{random.randint(10000000, 99999999)}",
                "buy_price": round(stake, 2),
                "payout": 0.0,
                "profit": round(-stake, 2),
                "status": "lost",
            }
        payout = round(cur_value, 2)
        profit = round(payout - stake, 2)
        return {
            "contract_id": f"SBX{random.randint(10000000, 99999999)}",
            "buy_price": round(stake, 2),
            "payout": payout,
            "profit": profit,
            "status": "won" if profit >= 0 else "lost",
        }

    return await execute_deriv_contract(
        oauth_token=oauth_token,
        symbol=symbol,
        contract_type="ACCU",
        amount=stake,
        duration=1,
        duration_unit="t",
        currency=currency,
        barrier=None,
        growth_rate=growth_rate,
        accu_target_profit=target_profit,
        accu_target_ticks=target_ticks,
    )
