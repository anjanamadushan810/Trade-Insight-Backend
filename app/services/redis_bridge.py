import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, Optional

import redis.asyncio as aioredis

from app.core.config import get_settings

settings = get_settings()

EventDeliverFn = Callable[[str, int, Dict[str, Any]], Awaitable[None]]


class RedisPubSubBridge:
    """
    Optional Redis Pub/Sub bridge for multi-worker WebSocket fan-out.
    Zero-cost no-op in single-worker SQLite development unless ENABLE_REDIS_PUBSUB=True.
    """

    CHANNEL_PREFIX = "ti:ws:events"

    def __init__(self) -> None:
        self._client: Optional[aioredis.Redis] = None
        self._sub_task: Optional[asyncio.Task[None]] = None
        self._deliver_fn: Optional[EventDeliverFn] = None
        self.active = False

    async def start(self, deliver_fn: EventDeliverFn, redis_url: Optional[str] = None) -> bool:
        if self.active:
            return True
        target_url = redis_url or settings.REDIS_URL
        self._deliver_fn = deliver_fn
        try:
            client = aioredis.from_url(target_url, decode_responses=True)
            await client.ping()
            self._client = client
            self.active = True
            self._sub_task = asyncio.create_task(self._listen_loop(client))
            return True
        except Exception:
            self.active = False
            self._client = None
            return False

    async def publish_user_event(self, channel: str, user_id: int, payload: Dict[str, Any]) -> bool:
        if not self.active or self._client is None:
            return False
        envelope = json.dumps({"channel": channel, "user_id": user_id, "payload": payload})
        try:
            await self._client.publish(self.CHANNEL_PREFIX, envelope)
            return True
        except Exception:
            return False

    async def _listen_loop(self, client: aioredis.Redis) -> None:
        pubsub = client.pubsub()
        await pubsub.subscribe(self.CHANNEL_PREFIX)
        try:
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                try:
                    data = json.loads(message["data"])
                    if self._deliver_fn:
                        await self._deliver_fn(
                            str(data["channel"]),
                            int(data["user_id"]),
                            dict(data["payload"]),
                        )
                except Exception:
                    pass
        except asyncio.CancelledError:
            raise
        finally:
            try:
                await pubsub.unsubscribe(self.CHANNEL_PREFIX)
                await pubsub.close()
            except Exception:
                pass

    async def stop(self) -> None:
        self.active = False
        if self._sub_task and not self._sub_task.done():
            self._sub_task.cancel()
            try:
                await self._sub_task
            except asyncio.CancelledError:
                pass
        self._sub_task = None
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None


redis_bridge = RedisPubSubBridge()
