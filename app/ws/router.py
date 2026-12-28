from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.database import AsyncSessionLocal
from app.core.security import decode_jwt_token, decrypt_secret
from app.models.domain import DerivAccount, User
from app.services.deriv_server_client import fetch_deriv_balance_snapshot, fetch_deriv_proposal
from app.ws.connection_manager import ws_manager

router = APIRouter(tags=["websockets"])


async def _authenticate_ws(websocket: WebSocket, access_token: Optional[str]) -> Optional[User]:
    if not access_token:
        await websocket.close(code=4401, reason="Missing access_token")
        return None
    payload = decode_jwt_token(access_token)
    if not payload or payload.get("type") != "access":
        await websocket.close(code=4401, reason="Invalid or expired access_token")
        return None

    user_id = int(payload["sub"])
    async with AsyncSessionLocal() as db:
        user = (
            await db.execute(
                select(User).options(selectinload(User.accounts)).where(User.id == user_id)
            )
        ).scalar_one_or_none()
    if not user or not user.is_active:
        await websocket.close(code=4401, reason="User inactive")
        return None
    return user


def _active_account(user: User) -> Optional[DerivAccount]:
    for acc in user.accounts:
        if acc.is_active:
            return acc
    return user.accounts[0] if user.accounts else None


@router.websocket("/ws/positions")
async def ws_positions(
    websocket: WebSocket,
    access_token: Optional[str] = Query(default=None),
) -> None:
    """Tier-B authenticated stream for account balance, active account status & open positions."""
    user = await _authenticate_ws(websocket, access_token)
    if not user:
        return

    await ws_manager.connect("positions", user.id, websocket)
    try:
        acc = _active_account(user)
        if acc:
            token_plain = decrypt_secret(acc.encrypted_oauth_token)
            if token_plain.startswith("sandbox-"):
                balance_val = 10000.00 if acc.account_type == "demo" else 250.00
                await websocket.send_json(
                    {
                        "type": "account_snapshot",
                        "login_id": acc.login_id,
                        "account_type": acc.account_type,
                        "currency": acc.currency,
                        "balance": balance_val,
                        "needs_reconnect": acc.needs_reconnect,
                        "sandbox": True,
                    }
                )
            else:
                try:
                    snap = await fetch_deriv_balance_snapshot(token_plain)
                    await websocket.send_json(
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": snap.get("currency", acc.currency),
                            "balance": snap.get("balance", 0.0),
                            "needs_reconnect": False,
                            "sandbox": False,
                        }
                    )
                except ValueError:
                    await websocket.send_json(
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": acc.currency,
                            "balance": 0.0,
                            "needs_reconnect": True,
                            "sandbox": False,
                        }
                    )

        while True:
            msg = await websocket.receive_json()
            if msg.get("type") == "ping":
                await websocket.send_json(
                    {"type": "pong", "ts": datetime.now(timezone.utc).isoformat()}
                )
    except WebSocketDisconnect:
        ws_manager.disconnect("positions", user.id, websocket)


@router.websocket("/ws/console")
async def ws_console(
    websocket: WebSocket,
    access_token: Optional[str] = Query(default=None),
) -> None:
    """Tier-B authenticated stream for structured live Execution Console logs."""
    user = await _authenticate_ws(websocket, access_token)
    if not user:
        return

    await ws_manager.connect("console", user.id, websocket)
    acc = _active_account(user)
    await ws_manager.emit_console_log(
        user.id,
        f"Authenticated console connected ({acc.login_id if acc else 'No account'} · {acc.account_type.upper() if acc else 'GUEST'})",
        level="success",
        category="system",
    )
    try:
        while True:
            msg = await websocket.receive_json()
            if msg.get("type") == "ping":
                await websocket.send_json(
                    {"type": "pong", "ts": datetime.now(timezone.utc).isoformat()}
                )
    except WebSocketDisconnect:
        ws_manager.disconnect("console", user.id, websocket)


@router.websocket("/ws/proposal")
async def ws_proposal(
    websocket: WebSocket,
    access_token: Optional[str] = Query(default=None),
) -> None:
    """Tier-B authenticated stream for live contract price/payout proposals."""
    user = await _authenticate_ws(websocket, access_token)
    if not user:
        return

    await ws_manager.connect("proposal", user.id, websocket)
    try:
        while True:
            msg = await websocket.receive_json()
            if msg.get("type") == "ping":
                await websocket.send_json(
                    {"type": "pong", "ts": datetime.now(timezone.utc).isoformat()}
                )
                continue

            if msg.get("type") == "quote":
                acc = _active_account(user)
                if not acc:
                    await websocket.send_json({"type": "error", "message": "No active Deriv account"})
                    continue

                amount = float(msg.get("amount", 1.0))
                symbol = str(msg.get("symbol", "1HZ100V"))
                contract_type = str(msg.get("contract_type", "CALL"))
                duration = int(msg.get("duration", 5))
                duration_unit = str(msg.get("duration_unit", "t"))

                token_plain = decrypt_secret(acc.encrypted_oauth_token)
                if token_plain.startswith("sandbox-"):
                    await websocket.send_json(
                        {
                            "type": "proposal",
                            "symbol": symbol,
                            "contract_type": contract_type,
                            "ask_price": amount,
                            "payout": round(amount * 1.95, 2),
                            "sandbox": True,
                        }
                    )
                else:
                    try:
                        prop = await fetch_deriv_proposal(
                            oauth_token=token_plain,
                            symbol=symbol,
                            contract_type=contract_type,
                            amount=amount,
                            duration=duration,
                            duration_unit=duration_unit,
                            currency=acc.currency,
                        )
                        await websocket.send_json({"type": "proposal", **prop, "sandbox": False})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
    except WebSocketDisconnect:
        ws_manager.disconnect("proposal", user.id, websocket)
