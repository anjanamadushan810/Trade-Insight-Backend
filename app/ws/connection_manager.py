from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Set

from fastapi import WebSocket

from app.services.redis_bridge import redis_bridge


class UserConnectionManager:
    """Manages Tier-B authenticated WebSocket channels per user_id (with optional Redis fan-out)."""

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

    async def deliver_local(self, channel: str, user_id: int, payload: Dict[str, Any]) -> None:
        conns = list(self._channels[channel].get(user_id, set()))
        for ws in conns:
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(channel, user_id, ws)

    async def send_user_event(self, channel: str, user_id: int, payload: Dict[str, Any]) -> None:
        if redis_bridge.active:
            published = await redis_bridge.publish_user_event(channel, user_id, payload)
            if published:
                return
        await self.deliver_local(channel, user_id, payload)

    async def broadcast_channel_event(self, channel: str, payload: Dict[str, Any]) -> int:
        user_ids = list(self._channels.get(channel, {}).keys())
        for uid in user_ids:
            await self.send_user_event(channel, uid, payload)
        return len(user_ids)

    async def disconnect_user(self, user_id: int, code: int = 4401) -> None:
        """Close all open WebSocket connections belonging to a suspended/locked user."""
        for channel in list(self._channels.keys()):
            conns = list(self._channels[channel].get(user_id, set()))
            for ws in conns:
                try:
                    await ws.close(code=code, reason="Account suspended")
                except Exception:
                    pass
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
