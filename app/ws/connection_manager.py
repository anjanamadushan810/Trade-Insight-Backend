from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Set

from fastapi import WebSocket


class UserConnectionManager:
    """Manages Tier-B authenticated WebSocket channels per user_id."""

    def __init__(self) -> None:
        self._channels: Dict[str, Dict[int, Set[WebSocket]]] = defaultdict(lambda: defaultdict(set))

    async def connect(self, channel: str, user_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        self._channels[channel][user_id].add(websocket)

    def disconnect(self, channel: str, user_id: int, websocket: WebSocket) -> None:
        conns = self._channels[channel].get(user_id)
        if conns and websocket in conns:
            conns.discard(websocket)
            if not conns:
                self._channels[channel].pop(user_id, None)

    async def send_user_event(self, channel: str, user_id: int, payload: Dict[str, Any]) -> None:
        conns = list(self._channels[channel].get(user_id, set()))
        for ws in conns:
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(channel, user_id, ws)

    async def emit_console_log(
        self,
        user_id: int,
        message: str,
        level: str = "info",
        category: str = "system",
    ) -> None:
        await self.send_user_event(
            "console",
            user_id,
            {
                "type": "console_log",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "category": category,
                "message": message,
            },
        )


ws_manager = UserConnectionManager()
