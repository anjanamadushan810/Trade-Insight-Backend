import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Dict, Optional

import websockets
from websockets.asyncio.client import ClientConnection

from app.core.config import get_settings
from app.core.security import hash_fingerprint

settings = get_settings()

_AUTH_ERROR_CODES = {"AuthorizationRequired", "InvalidToken", "SelfExclusion"}


class DerivAuthError(ValueError):
    """Raised when Deriv rejects or invalidates an OAuth token so DB can flag needs_reconnect."""


BalancePushCallback = Callable[[str, float, str], Awaitable[None]]


class PooledDerivSession:
    """
    Persistent, req_id-multiplexed WebSocket session for a single encrypted Deriv account token.
    Shares one authorized socket across concurrent reads, proposals, and batch buys.
    """

    def __init__(self, ws_url: str, oauth_token: str, idle_ttl: float = 600.0) -> None:
        self.ws_url = ws_url
        self._oauth_token = oauth_token
        self.idle_ttl = idle_ttl
        self.last_used = time.monotonic()

        self._ws: Optional[ClientConnection] = None
        self._conn_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._ping_task: Optional[asyncio.Task[None]] = None

        self._next_req_id = 1
        self._pending: Dict[int, asyncio.Future[Dict[str, Any]]] = {}
        self._contract_queues: Dict[str, asyncio.Queue[Dict[str, Any]]] = {}
        self._balance_callbacks: Dict[int, BalancePushCallback] = {}
        self._balance_subscribed = False
        self.auth_info: Dict[str, Any] = {}

    def _allocate_req_id(self) -> int:
        rid = self._next_req_id
        self._next_req_id += 1
        return rid

    async def ensure_connected(self) -> Dict[str, Any]:
        self.last_used = time.monotonic()
        if self._ws is not None and self._reader_task is not None and not self._reader_task.done():
            return self.auth_info

        async with self._conn_lock:
            if self._ws is not None and self._reader_task is not None and not self._reader_task.done():
                return self.auth_info
            await self._close_internal()
            ws = await websockets.connect(
                self.ws_url,
                open_timeout=settings.DERIV_WS_TIMEOUT_SECONDS,
                close_timeout=5,
            )
            self._ws = ws
            self._reader_task = asyncio.create_task(self._reader_loop(ws))
            self._ping_task = asyncio.create_task(self._ping_loop(ws))

            auth_resp = await self._send_raw({"authorize": self._oauth_token}, timeout=12.0)
            self.auth_info = auth_resp.get("authorize", {})
            self._balance_subscribed = False
            return self.auth_info

    async def _send_raw(self, payload: Dict[str, Any], timeout: float = 15.0) -> Dict[str, Any]:
        self.last_used = time.monotonic()
        if self._ws is None:
            raise ValueError("Deriv WebSocket is not connected")

        rid = self._allocate_req_id()
        req = {**payload, "req_id": rid}
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending[rid] = fut
        try:
            async with self._send_lock:
                if self._ws is None:
                    raise ValueError("Deriv WebSocket closed before send")
                await self._ws.send(json.dumps(req))
            resp = await asyncio.wait_for(fut, timeout=timeout)
            if "error" in resp:
                err = resp["error"]
                code = str(err.get("code", ""))
                msg = str(err.get("message", "Deriv WS request failed"))
                if code in _AUTH_ERROR_CODES or "authorize" in msg.lower() or "token" in msg.lower():
                    raise DerivAuthError(msg)
                raise ValueError(msg)
            return resp
        finally:
            self._pending.pop(rid, None)

    async def request(
        self,
        payload: Dict[str, Any],
        *,
        allow_reconnect_retry: bool = True,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        await self.ensure_connected()
        try:
            return await self._send_raw(payload, timeout=timeout)
        except DerivAuthError:
            await self.close()
            raise
        except Exception as exc:
            # Never auto-retry a buy payload after send to prevent duplicate purchases
            if not allow_reconnect_retry or "buy" in payload:
                raise
            await self._close_internal()
            await self.ensure_connected()
            try:
                return await self._send_raw(payload, timeout=timeout)
            except DerivAuthError:
                await self.close()
                raise
            except Exception as retry_exc:
                raise ValueError(str(retry_exc)) from exc

    async def register_balance_callback(
        self, user_id: int, callback: BalancePushCallback
    ) -> None:
        self._balance_callbacks[user_id] = callback
        await self.ensure_connected()
        if not self._balance_subscribed:
            await self.request({"balance": 1, "subscribe": 1}, allow_reconnect_retry=True)
            self._balance_subscribed = True

    def unregister_balance_callback(self, user_id: int) -> None:
        self._balance_callbacks.pop(user_id, None)

    async def execute_contract(
        self,
        *,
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
        settlement_timeout: float = 90.0,
    ) -> Dict[str, Any]:
        await self.ensure_connected()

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

        buy_resp = await self.request(
            {"buy": 1, "price": amount, "parameters": parameters},
            allow_reconnect_retry=False,
            timeout=15.0,
        )
        buy_data = buy_resp.get("buy", {})
        contract_id = str(buy_data.get("contract_id"))
        buy_price = float(buy_data.get("buy_price", amount))

        queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._contract_queues[contract_id] = queue
        sell_sent = False
        try:
            sub_resp = await self.request(
                {
                    "proposal_open_contract": 1,
                    "contract_id": int(contract_id) if contract_id.isdigit() else contract_id,
                    "subscribe": 1,
                },
                allow_reconnect_retry=True,
                timeout=15.0,
            )
            initial_poc = sub_resp.get("proposal_open_contract")
            if initial_poc and int(initial_poc.get("is_sold", 0)) == 1:
                return self._format_settled_contract(contract_id, buy_price, initial_poc)

            deadline = time.monotonic() + settlement_timeout
            while True:
                remaining = max(0.5, deadline - time.monotonic())
                poc = await asyncio.wait_for(queue.get(), timeout=remaining)
                if "error" in poc:
                    raise ValueError(poc["error"].get("message", "Contract tracking error"))
                if int(poc.get("is_sold", 0)) == 1:
                    return self._format_settled_contract(contract_id, buy_price, poc)

                if contract_type == "ACCU" and not sell_sent and (
                    accu_target_profit is not None or accu_target_ticks is not None
                ):
                    cur_profit = float(poc.get("profit", 0.0))
                    tick_cnt = int(
                        poc.get("tick_count")
                        or len(poc.get("tick_stream") or [])
                    )
                    hit_tp = accu_target_profit is not None and cur_profit >= accu_target_profit
                    hit_ticks = accu_target_ticks is not None and tick_cnt >= accu_target_ticks
                    if hit_tp or hit_ticks:
                        sell_sent = True
                        try:
                            await self.sell_contract(contract_id, price=0.0)
                        except ValueError:
                            # Contract may have settled simultaneously; keep awaiting is_sold
                            pass
        except asyncio.TimeoutError as exc:
            raise ValueError(f"Timed out awaiting settlement for contract {contract_id}") from exc
        finally:
            self._contract_queues.pop(contract_id, None)

    async def sell_contract(self, contract_id: str, price: float = 0.0) -> Dict[str, Any]:
        cid: Any = int(contract_id) if contract_id.isdigit() else contract_id
        resp = await self.request({"sell": cid, "price": price}, allow_reconnect_retry=False)
        return resp.get("sell", {})

    @staticmethod
    def _format_settled_contract(
        contract_id: str, buy_price: float, poc: Dict[str, Any]
    ) -> Dict[str, Any]:
        profit = float(poc.get("profit", 0.0))
        payout = float(poc.get("payout", 0.0))
        return {
            "contract_id": contract_id,
            "buy_price": buy_price,
            "payout": payout if profit >= 0 else 0.0,
            "profit": round(profit, 2),
            "status": "won" if profit >= 0 else "lost",
        }

    async def _ping_loop(self, ws: ClientConnection) -> None:
        try:
            while self._ws is ws:
                await asyncio.sleep(25.0)
                if self._ws is not ws:
                    break
                async with self._send_lock:
                    if self._ws is ws:
                        await ws.send(json.dumps({"ping": 1}))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _reader_loop(self, ws: ClientConnection) -> None:
        try:
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                rid = msg.get("req_id")
                if isinstance(rid, int) and rid in self._pending:
                    fut = self._pending[rid]
                    if not fut.done():
                        fut.set_result(msg)

                poc = msg.get("proposal_open_contract")
                if poc:
                    cid = str(poc.get("contract_id"))
                    q = self._contract_queues.get(cid)
                    if q is not None:
                        await q.put(poc)

                bal = msg.get("balance")
                if bal and self._balance_callbacks:
                    login_id = str(bal.get("loginid") or self.auth_info.get("loginid") or "")
                    balance_val = float(bal.get("balance", 0.0))
                    currency = str(bal.get("currency") or "USD")
                    for cb in list(self._balance_callbacks.values()):
                        try:
                            await cb(login_id, balance_val, currency)
                        except Exception:
                            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ValueError(f"Deriv WebSocket disconnected: {exc}"))
        finally:
            if self._ws is ws:
                self._ws = None

    async def _close_internal(self) -> None:
        if self._ping_task and not self._ping_task.done():
            self._ping_task.cancel()
            try:
                await self._ping_task
            except asyncio.CancelledError:
                pass
        self._ping_task = None

        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        self._reader_task = None

        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

    async def close(self) -> None:
        async with self._conn_lock:
            await self._close_internal()


class DerivSessionPool:
    """Manages pooled, fingerprint-keyed authorized Deriv sessions across requests and bots."""

    def __init__(self) -> None:
        self._sessions: Dict[str, PooledDerivSession] = {}
        self._pool_lock = asyncio.Lock()

    def _build_ws_url(self, app_id: Optional[str] = None) -> str:
        target_app_id = app_id or settings.DERIV_APP_ID
        return f"{settings.DERIV_WS_V3_URL}?app_id={target_app_id}"

    async def get_session(self, oauth_token: str, app_id: Optional[str] = None) -> PooledDerivSession:
        ws_url = self._build_ws_url(app_id)
        key = hash_fingerprint(f"{ws_url}:{oauth_token}")
        async with self._pool_lock:
            sess = self._sessions.get(key)
            if sess is None:
                sess = PooledDerivSession(ws_url=ws_url, oauth_token=oauth_token)
                self._sessions[key] = sess
            return sess

    async def authorize(self, oauth_token: str, app_id: Optional[str] = None) -> Dict[str, Any]:
        sess = await self.get_session(oauth_token, app_id=app_id)
        return await sess.ensure_connected()

    async def get_balance_snapshot(
        self, oauth_token: str, app_id: Optional[str] = None
    ) -> Dict[str, Any]:
        auth_data = await self.authorize(oauth_token, app_id=app_id)
        sess = await self.get_session(oauth_token, app_id=app_id)
        bal_resp = await sess.request({"balance": 1}, allow_reconnect_retry=True)
        bal_data = bal_resp.get("balance", {})
        return {
            "loginid": bal_data.get("loginid") or auth_data.get("loginid"),
            "balance": float(bal_data.get("balance", auth_data.get("balance", 0.0))),
            "currency": bal_data.get("currency") or auth_data.get("currency", "USD"),
            "is_virtual": bool(auth_data.get("is_virtual", 1)),
        }

    async def get_proposal(
        self,
        *,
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
        sess = await self.get_session(oauth_token, app_id=app_id)
        req: Dict[str, Any] = {
            "proposal": 1,
            "amount": amount,
            "basis": "stake",
            "contract_type": contract_type,
            "currency": currency,
            "symbol": symbol,
        }
        if contract_type == "ACCU":
            req["growth_rate"] = growth_rate or 0.02
        else:
            req["duration"] = duration
            req["duration_unit"] = duration_unit
            if barrier is not None:
                req["barrier"] = barrier

        resp = await sess.request(req, allow_reconnect_retry=True)
        return resp.get("proposal", {})

    async def execute_contract(
        self,
        *,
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
        sess = await self.get_session(oauth_token, app_id=app_id)
        return await sess.execute_contract(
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
        )

    async def sell_contract(
        self,
        *,
        oauth_token: str,
        contract_id: str,
        price: float = 0.0,
        app_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sess = await self.get_session(oauth_token, app_id=app_id)
        return await sess.sell_contract(contract_id=contract_id, price=price)

    async def evict_session(self, oauth_token: str, app_id: Optional[str] = None) -> None:
        ws_url = self._build_ws_url(app_id)
        key = hash_fingerprint(f"{ws_url}:{oauth_token}")
        async with self._pool_lock:
            sess = self._sessions.pop(key, None)
        if sess:
            await sess.close()

    async def close_all(self) -> None:
        async with self._pool_lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            await sess.close()


deriv_ws_pool = DerivSessionPool()
