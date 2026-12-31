from dataclasses import dataclass
from typing import Dict, List

from app.services.recovery_math import (
    MAX_DERIV_STAKE,
    compute_next_cumulative_recovery_stake,
    get_contract_profit_factor,
)


@dataclass
class MarketLegState:
    market: str
    won_in_cycle: bool = False
    cum_loss: float = 0.0
    next_stake: float = 1.0
    wins: int = 0
    losses: int = 0


class CycleBasketManager:
    """
    Exact Matrix-Grid style multi-market cycle recovery manager:
    - Round 1 fires all armed markets at base_stake.
    - Won markets pause for the rest of the cycle.
    - Lost markets calculate (cum_loss + target_base_profit) / profit_factor until recovered.
    - Cycle resets cleanly when all markets in the basket have won.
    """

    def __init__(
        self,
        markets: List[str],
        *,
        base_stake: float,
        contract_type: str = "DIGITDIFF",
        barrier: str | None = "4",
        cycle_recovery: bool = True,
        max_stake: float = MAX_DERIV_STAKE,
    ) -> None:
        self.base_stake = round(base_stake, 2)
        self.contract_type = contract_type
        self.barrier = barrier
        self.cycle_recovery = cycle_recovery
        self.max_stake = min(MAX_DERIV_STAKE, max_stake)
        self.profit_factor = get_contract_profit_factor(contract_type, barrier)
        self.legs: Dict[str, MarketLegState] = {
            m: MarketLegState(market=m, next_stake=self.base_stake) for m in markets
        }

    def get_active_legs(self) -> List[MarketLegState]:
        if not self.cycle_recovery:
            return list(self.legs.values())
        return [leg for leg in self.legs.values() if not leg.won_in_cycle]

    def record_outcomes(self, outcomes: Dict[str, float]) -> bool:
        """
        Update leg states from {market: profit}.
        Returns True if the entire basket cycle is complete (all markets won).
        """
        for market, profit in outcomes.items():
            leg = self.legs.get(market)
            if not leg:
                continue
            if profit >= 0:
                leg.wins += 1
                if self.cycle_recovery:
                    leg.won_in_cycle = True
                    leg.cum_loss = 0.0
                    leg.next_stake = self.base_stake
                else:
                    leg.cum_loss = 0.0
                    leg.next_stake = self.base_stake
            else:
                leg.losses += 1
                if self.cycle_recovery:
                    leg.cum_loss = round(leg.cum_loss + abs(profit), 2)
                    leg.next_stake = compute_next_cumulative_recovery_stake(
                        self.base_stake,
                        leg.cum_loss,
                        self.profit_factor,
                        self.max_stake,
                    )
                else:
                    leg.cum_loss = 0.0
                    leg.next_stake = self.base_stake

        if self.cycle_recovery and all(leg.won_in_cycle for leg in self.legs.values()):
            self.reset_cycle()
            return True
        return False

    def reset_cycle(self) -> None:
        for leg in self.legs.values():
            leg.won_in_cycle = False
            leg.cum_loss = 0.0
            leg.next_stake = self.base_stake
