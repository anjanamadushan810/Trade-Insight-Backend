import asyncio
import json
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional

import websockets

from app.core.config import get_settings
from app.services.risk_guard import ALLOWED_MARKETS

settings = get_settings()

DEFAULT_PIP_SIZES: Dict[str, int] = {
    "1HZ10V": 2,
    "1HZ25V": 2,
    "1HZ50V": 2,
    "1HZ75V": 2,
    "1HZ100V": 2,
    "R_10": 3,
    "R_25": 3,
    "R_50": 4,
    "R_75": 4,
    "R_100": 2,
    "RDBEAR": 4,
    "RDBULL": 4,
    "JD10": 2,
    "JD25": 2,
    "JD50": 2,
    "JD75": 2,
    "JD100": 2,
}


@dataclass(frozen=True)
class TickSample:
    symbol: str
    quote: float
    pip_size: int
    digit: int
    epoch: int


def extract_last_digit(quote: float, pip_size: int) -> int:
    """Match Frontend tickStore extractLastDigit precision exactly."""
    precision = max(0, min(8, int(pip_size)))
    formatted = f"{quote:.{precision}f}"
    ch = formatted[-1]
    return int(ch) if ch.isdigit() else 0


class PublicTickHub:
    """
    Shared single-socket public market tick buffer across all Deriv synthetic indices.
    Supplies rolling 1,000-tick histories to server strategy bots and live signals.
    """

    def __init__(self, max_buffer: int = 1000) -> None:
        self.max_buffer = max_buffer
        self._buffers: Dict[str, Deque[TickSample]] = {
            sym: deque(maxlen=max_buffer) for sym in sorted(ALLOWED_MARKETS)
        }
        self._pip_sizes: Dict[str, int] = dict(DEFAULT_PIP_SIZES)
        self._listeners: Dict[str, List[Callable[[TickSample], None]]] = defaultdict(list)
        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self.connected = False

    def ingest_tick(
        self,
        symbol: str,
        quote: float,
        pip_size: Optional[int] = None,
        epoch: Optional[int] = None,
    ) -> TickSample:
        resolved_pip = pip_size if pip_size is not None else self._pip_sizes.get(symbol, 2)
        self._pip_sizes[symbol] = resolved_pip
        sample = TickSample(
            symbol=symbol,
            quote=float(quote),
            pip_size=resolved_pip,
            digit=extract_last_digit(float(quote), resolved_pip),
            epoch=int(epoch if epoch is not None else time.time()),
        )
        if symbol not in self._buffers:
            self._buffers[symbol] = deque(maxlen=self.max_buffer)
        self._buffers[symbol].append(sample)

        for cb in list(self._listeners.get(symbol, [])):
            try:
                cb(sample)
            except Exception:
                pass
        return sample

    def ingest_history(
        self,
        symbol: str,
        prices: List[float],
        times: Optional[List[int]] = None,
        pip_size: Optional[int] = None,
    ) -> int:
        resolved_pip = pip_size if pip_size is not None else self._pip_sizes.get(symbol, 2)
        self._pip_sizes[symbol] = resolved_pip
        buf = self._buffers.setdefault(symbol, deque(maxlen=self.max_buffer))
        buf.clear()
        total = len(prices)
        base_ts = int(time.time())
        for idx, price in enumerate(prices[-self.max_buffer :]):
            ep = (
                int(times[idx])
                if times and idx < len(times)
                else base_ts - (total - idx)
            )
            buf.append(
                TickSample(
                    symbol=symbol,
                    quote=float(price),
                    pip_size=resolved_pip,
                    digit=extract_last_digit(float(price), resolved_pip),
                    epoch=ep,
                )
            )
        return len(buf)

    def get_recent_ticks(self, symbol: str, count: int = 100) -> List[TickSample]:
        buf = self._buffers.get(symbol)
        if not buf:
            return []
        safe_count = max(1, min(self.max_buffer, count))
        return list(buf)[-safe_count:]

    def get_recent_digits(self, symbol: str, count: int = 100) -> List[int]:
        return [t.digit for t in self.get_recent_ticks(symbol, count)]

    def get_snapshot(self, symbol: str) -> Optional[Dict[str, object]]:
        buf = self._buffers.get(symbol)
        if not buf:
            return None
        latest = buf[-1]
        return {
            "symbol": symbol,
            "spot": latest.quote,
            "digit": latest.digit,
            "pip_size": latest.pip_size,
            "epoch": latest.epoch,
            "buffer_size": len(buf),
        }

    def subscribe_listener(self, symbol: str, callback: Callable[[TickSample], None]) -> Callable[[], None]:
        self._listeners[symbol].append(callback)

        def _unsubscribe() -> None:
            cbs = self._listeners.get(symbol)
            if cbs and callback in cbs:
                cbs.remove(callback)

        return _unsubscribe

    def start(self, ws_url: Optional[str] = None) -> None:
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        target_url = ws_url or f"{settings.DERIV_WS_V3_URL}?app_id={settings.DERIV_APP_ID}"
        self._task = asyncio.create_task(self._run_loop(target_url))

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self.connected = False

    async def _run_loop(self, ws_url: str) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    ws_url,
                    open_timeout=settings.DERIV_WS_TIMEOUT_SECONDS,
                    close_timeout=5,
                ) as ws:
                    self.connected = True
                    backoff = 1.0
                    for sym in sorted(ALLOWED_MARKETS):
                        await ws.send(
                            json.dumps(
                                {
                                    "ticks_history": sym,
                                    "end": "latest",
                                    "count": self.max_buffer,
                                    "style": "ticks",
                                    "subscribe": 1,
                                }
                            )
                        )

                    last_ping = time.monotonic()
                    while not self._stop_event.is_set():
                        if time.monotonic() - last_ping >= 25.0:
                            await ws.send(json.dumps({"ping": 1}))
                            last_ping = time.monotonic()
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        if "history" in msg and "echo_req" in msg:
                            sym = msg["echo_req"].get("ticks_history")
                            hist = msg["history"]
                            pip_sz = msg.get("pip_size")
                            if sym and isinstance(hist.get("prices"), list):
                                self.ingest_history(
                                    sym,
                                    [float(p) for p in hist["prices"]],
                                    [int(t) for t in hist.get("times", [])] or None,
                                    pip_size=int(pip_sz) if pip_sz is not None else None,
                                )
                        elif "tick" in msg:
                            t = msg["tick"]
                            sym = t.get("symbol")
                            if sym and t.get("quote") is not None:
                                self.ingest_tick(
                                    sym,
                                    float(t["quote"]),
                                    pip_size=int(t["pip_size"]) if t.get("pip_size") is not None else None,
                                    epoch=int(t["epoch"]) if t.get("epoch") is not None else None,
                                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected = False
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 2.0)


tick_hub = PublicTickHub()
