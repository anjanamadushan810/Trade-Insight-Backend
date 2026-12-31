import json
from typing import Any, Dict, Optional

import websockets

from app.core.config import get_settings

settings = get_settings()


async def authorize_deriv_token(oauth_token: str, app_id: Optional[str] = None) -> Dict[str, Any]:
    """Server-side Deriv WS authorize call (never executed from browser)."""
    target_app_id = app_id or settings.DERIV_APP_ID
    ws_url = f"{settings.DERIV_WS_V3_URL}?app_id={target_app_id}"
    async with websockets.connect(ws_url, open_timeout=10, close_timeout=5) as ws:
        await ws.send(json.dumps({"authorize": oauth_token}))
        raw = await ws.recv()
        data = json.loads(raw)
        if "error" in data:
            raise ValueError(data["error"].get("message", "Deriv authorize failed"))
        return data.get("authorize", {})


async def fetch_deriv_balance_snapshot(oauth_token: str, app_id: Optional[str] = None) -> Dict[str, Any]:
    """Fetch one-shot account balance using encrypted server-side Deriv token."""
    target_app_id = app_id or settings.DERIV_APP_ID
    ws_url = f"{settings.DERIV_WS_V3_URL}?app_id={target_app_id}"
    async with websockets.connect(ws_url, open_timeout=10, close_timeout=5) as ws:
        await ws.send(json.dumps({"authorize": oauth_token}))
        auth_resp = json.loads(await ws.recv())
        if "error" in auth_resp:
            raise ValueError(auth_resp["error"].get("message", "Deriv authorize failed"))
        auth_data = auth_resp.get("authorize", {})
        return {
            "loginid": auth_data.get("loginid"),
            "balance": float(auth_data.get("balance", 0.0)),
            "currency": auth_data.get("currency", "USD"),
            "is_virtual": bool(auth_data.get("is_virtual", 1)),
        }


async def fetch_deriv_proposal(
    oauth_token: str,
    symbol: str,
    contract_type: str,
    amount: float,
    duration: int,
    duration_unit: str = "t",
    currency: str = "USD",
    barrier: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch a live contract price proposal via server-side Deriv WS."""
    ws_url = f"{settings.DERIV_WS_V3_URL}?app_id={settings.DERIV_APP_ID}"
    async with websockets.connect(ws_url, open_timeout=10, close_timeout=5) as ws:
        await ws.send(json.dumps({"authorize": oauth_token}))
        auth_resp = json.loads(await ws.recv())
        if "error" in auth_resp:
            raise ValueError(auth_resp["error"].get("message", "Deriv authorize failed"))

        req: Dict[str, Any] = {
            "proposal": 1,
            "amount": amount,
            "basis": "stake",
            "contract_type": contract_type,
            "currency": currency,
            "duration": duration,
            "duration_unit": duration_unit,
            "symbol": symbol,
        }
        if barrier is not None:
            req["barrier"] = barrier

        await ws.send(json.dumps(req))
        prop_resp = json.loads(await ws.recv())
        if "error" in prop_resp:
            raise ValueError(prop_resp["error"].get("message", "Proposal failed"))
        return prop_resp.get("proposal", {})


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
    app_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Execute a live contract via Deriv WS (authorize -> buy -> await settlement).
    Runs strictly on the backend using encrypted server-side Deriv OAuth tokens.
    """
    target_app_id = app_id or settings.DERIV_APP_ID
    ws_url = f"{settings.DERIV_WS_V3_URL}?app_id={target_app_id}"
    async with websockets.connect(ws_url, open_timeout=10, close_timeout=5) as ws:
        await ws.send(json.dumps({"authorize": oauth_token}))
        auth_resp = json.loads(await ws.recv())
        if "error" in auth_resp:
            raise ValueError(auth_resp["error"].get("message", "Deriv authorize failed"))

        parameters: Dict[str, Any] = {
            "amount": amount,
            "basis": "stake",
            "contract_type": contract_type,
            "currency": currency,
            "symbol": symbol,
        }
        if contract_type == "ACCU":
            parameters["growth_rate"] = growth_rate or 0.02
        else:
            parameters["duration"] = duration
            parameters["duration_unit"] = duration_unit
            if barrier is not None:
                parameters["barrier"] = barrier

        await ws.send(json.dumps({"buy": 1, "price": amount, "parameters": parameters}))
        buy_resp = json.loads(await ws.recv())
        if "error" in buy_resp:
            raise ValueError(buy_resp["error"].get("message", "Contract purchase failed"))

        buy_data = buy_resp.get("buy", {})
        contract_id = str(buy_data.get("contract_id"))
        buy_price = float(buy_data.get("buy_price", amount))

        await ws.send(
            json.dumps(
                {
                    "proposal_open_contract": 1,
                    "contract_id": int(contract_id) if contract_id.isdigit() else contract_id,
                    "subscribe": 1,
                }
            )
        )

        while True:
            raw = await ws.recv()
            msg = json.loads(raw)
            if "error" in msg:
                raise ValueError(msg["error"].get("message", "Contract tracking error"))
            poc = msg.get("proposal_open_contract")
            if poc and int(poc.get("is_sold", 0)) == 1:
                profit = float(poc.get("profit", 0.0))
                payout = float(poc.get("payout", 0.0))
                return {
                    "contract_id": contract_id,
                    "buy_price": buy_price,
                    "payout": payout if profit > 0 else 0.0,
                    "profit": round(profit, 2),
                    "status": "won" if profit >= 0 else "lost",
                }
