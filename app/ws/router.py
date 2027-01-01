from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.database import AsyncSessionLocal
from app.core.security import decode_jwt_token, decrypt_secret, extract_token_subject_id
from app.models.domain import BotSession, DerivAccount, User
from app.services.bot_engine import bot_engine
from app.services.deriv_server_client import DerivAuthError, fetch_deriv_balance_snapshot, fetch_deriv_proposal
from app.services.deriv_ws_pool import deriv_ws_pool
from app.ws.connection_manager import ws_manager

router = APIRouter(tags=["websockets"])


async def _authenticate_ws(websocket: WebSocket, access_token: Optional[str]) -> Optional[User]:
    if not access_token:
        await websocket.close(code=4401, reason="Missing access_token")
        return None
    payload = decode_jwt_token(access_token)
    user_id = extract_token_subject_id(payload) if payload and payload.get("type") == "access" else None
    if user_id is None:
        await websocket.close(code=4401, reason="Invalid or expired access_token")
        return None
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


async def _mark_account_reconnect(account_id: int) -> None:
    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(select(DerivAccount).where(DerivAccount.id == account_id))
        ).scalar_one_or_none()
        if row and not row.needs_reconnect:
            row.needs_reconnect = True
            await db.commit()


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
    pooled_session = None
    try:
        acc = _active_account(user)
        if acc:
            token_plain = decrypt_secret(acc.encrypted_oauth_token) if acc.encrypted_oauth_token else ""
            if token_plain.startswith("sandbox-"):
                async with AsyncSessionLocal() as db:
                    acc_db = (
                        await db.execute(select(DerivAccount).where(DerivAccount.id == acc.id))
                    ).scalar_one_or_none()
                    balance_val = (
                        await bot_engine.get_sandbox_balance_db(db, acc_db)
                        if acc_db
                        else bot_engine.get_sandbox_balance(acc.login_id, acc.account_type)
                    )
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
            elif not token_plain:
                await _mark_account_reconnect(acc.id)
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
                    pooled_session = await deriv_ws_pool.get_session(token_plain)

                    async def _on_live_balance(login_id: str, bal: float, ccy: str) -> None:
                        await ws_manager.send_user_event(
                            "positions",
                            user.id,
                            {
                                "type": "account_snapshot",
                                "login_id": login_id or acc.login_id,
                                "account_type": acc.account_type,
                                "currency": ccy or acc.currency,
                                "balance": bal,
                                "needs_reconnect": False,
                                "sandbox": False,
                            },
                        )

                    await pooled_session.register_balance_callback(user.id, _on_live_balance)
                except DerivAuthError:
                    await _mark_account_reconnect(acc.id)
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
                except ValueError:
                    await websocket.send_json(
                        {
                            "type": "account_snapshot",
                            "login_id": acc.login_id,
                            "account_type": acc.account_type,
                            "currency": acc.currency,
                            "balance": 0.0,
                            "needs_reconnect": acc.needs_reconnect,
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
        pass
    finally:
        if pooled_session is not None:
            pooled_session.unregister_balance_callback(user.id)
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
        pass
    finally:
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
                async with AsyncSessionLocal() as db:
                    fresh_user = (
                        await db.execute(
                            select(User)
                            .options(selectinload(User.accounts))
                            .where(User.id == user.id)
                        )
                    ).scalar_one_or_none()
                if not fresh_user or not fresh_user.is_active:
                    await websocket.close(code=4401, reason="User inactive")
                    break

                acc = _active_account(fresh_user)
                if not acc:
                    await websocket.send_json({"type": "error", "message": "No active Deriv account"})
                    continue

                amount = float(msg.get("amount", 1.0))
                symbol = str(msg.get("symbol", "1HZ100V"))
                contract_type = str(msg.get("contract_type", "CALL"))
                duration = int(msg.get("duration", 5))
                duration_unit = str(msg.get("duration_unit", "t"))
                barrier = msg.get("barrier")
                growth_rate = float(msg["growth_rate"]) if msg.get("growth_rate") is not None else None

                token_plain = decrypt_secret(acc.encrypted_oauth_token) if acc.encrypted_oauth_token else ""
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
                elif not token_plain or acc.needs_reconnect:
                    await websocket.send_json(
                        {"type": "error", "message": "Deriv OAuth reconnect required"}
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
                            barrier=str(barrier) if barrier is not None else None,
                            growth_rate=growth_rate,
                        )
                        await websocket.send_json({"type": "proposal", **prop, "sandbox": False})
                    except ValueError as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect("proposal", user.id, websocket)


@router.websocket("/ws/bots")
async def ws_bots(
    websocket: WebSocket,
    access_token: Optional[str] = Query(default=None),
) -> None:
    """Tier-B authenticated stream for real-time bot status, stake step, and trade fills."""
    user = await _authenticate_ws(websocket, access_token)
    if not user:
        return

    await ws_manager.connect("bots", user.id, websocket)
    try:
        sids = bot_engine.get_active_session_ids(user.id)
        if sids:
            async with AsyncSessionLocal() as db:
                rows = (
                    await db.execute(
                        select(BotSession)
                        .where(BotSession.id.in_(sids), BotSession.user_id == user.id)
                        .order_by(BotSession.id.asc())
                    )
                ).scalars().all()
            for row in rows:
                rt = bot_engine.get_runtime_snapshot(row.id)
                await websocket.send_json(
                    {
                        "type": "bot_status",
                        "session_id": row.id,
                        "bot_slug": row.bot_slug,
                        "market": row.market,
                        "status": row.status,
                        "base_stake": row.stake,
                        "current_stake": rt["current_stake"] if rt else row.stake,
                        "step": rt["step"] if rt else 0,
                        "cum_loss": rt["cum_loss"] if rt else 0.0,
                        "take_profit": row.take_profit,
                        "stop_loss": row.stop_loss,
                        "net_pnl": round(row.net_pnl, 2),
                        "trades_count": row.trades_count,
                        "wins_count": row.wins_count,
                        "last_trade": None,
                    }
                )

        while True:
            msg = await websocket.receive_json()
            if msg.get("type") == "ping":
                await websocket.send_json(
                    {"type": "pong", "ts": datetime.now(timezone.utc).isoformat()}
                )
    except WebSocketDisconnect:
        pass
    finally:
        ws_manager.disconnect("bots", user.id, websocket)
