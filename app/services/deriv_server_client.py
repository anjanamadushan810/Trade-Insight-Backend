from typing import Any, Dict, Optional

from app.services.deriv_ws_pool import DerivAuthError, deriv_ws_pool

__all__ = [
    "DerivAuthError",
    "authorize_deriv_token",
    "fetch_deriv_balance_snapshot",
    "fetch_deriv_proposal",
    "execute_deriv_contract",
    "sell_deriv_contract",
]


async def authorize_deriv_token(oauth_token: str, app_id: Optional[str] = None) -> Dict[str, Any]:
    """Server-side Deriv WS authorize call (pooled, never executed from browser)."""
    return await deriv_ws_pool.authorize(oauth_token=oauth_token, app_id=app_id)


async def fetch_deriv_balance_snapshot(oauth_token: str, app_id: Optional[str] = None) -> Dict[str, Any]:
    """Fetch live account balance using pooled encrypted server-side Deriv token."""
    return await deriv_ws_pool.get_balance_snapshot(oauth_token=oauth_token, app_id=app_id)


async def fetch_deriv_proposal(
    oauth_token: str,
    symbol: str,
    contract_type: str,
    amount: float,
    duration: int,
    duration_unit: str = "t",
    currency: str = "USD",
    barrier: Optional[str] = None,
    growth_rate: Optional[float] = None,
) -> Dict[str, Any]:
    """Fetch a live contract price proposal via pooled server-side Deriv WS."""
    return await deriv_ws_pool.get_proposal(
        oauth_token=oauth_token,
        symbol=symbol,
        contract_type=contract_type,
        amount=amount,
        duration=duration,
        duration_unit=duration_unit,
        currency=currency,
        barrier=barrier,
        growth_rate=growth_rate,
    )


async def execute_deriv_contract(
    oauth_token: str,
    symbol: str,
    contract_type: str,
    amount: float,
    duration: int,
    duration_unit: str = "t",
    currency: str = "USD",
    barrier: Optional[str] = None,
    growth_rate: Optional[float] = None,
    accu_target_profit: Optional[float] = None,
    accu_target_ticks: Optional[int] = None,
    app_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute a live contract via pooled req_id-multiplexed Deriv WS.
    Runs strictly on the backend using encrypted server-side Deriv OAuth tokens.
    """
    return await deriv_ws_pool.execute_contract(
        oauth_token=oauth_token,
        symbol=symbol,
        contract_type=contract_type,
        amount=amount,
        duration=duration,
        duration_unit=duration_unit,
        currency=currency,
        barrier=barrier,
        growth_rate=growth_rate,
        accu_target_profit=accu_target_profit,
        accu_target_ticks=accu_target_ticks,
        app_id=app_id,
    )


async def sell_deriv_contract(
    oauth_token: str,
    contract_id: str,
    price: float = 0.0,
    app_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Sell an open contract (e.g., Accumulator take-profit exit) via pooled Deriv WS."""
    return await deriv_ws_pool.sell_contract(
        oauth_token=oauth_token,
        contract_id=contract_id,
        price=price,
        app_id=app_id,
    )
