import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional

from fastapi import Depends, HTTPException, Request, status

from app.core.config import get_settings
from app.core.deps import get_current_user
from app.models.domain import User
from app.services.audit_service import extract_client_ip

settings = get_settings()


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter keyed by scope + subject (user_id / IP)."""

    def __init__(self) -> None:
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)

    def check_and_consume(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        dq = self._buckets[key]
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
            return False, retry_after
        dq.append(now)
        return True, 0

    def reset(self, prefix: Optional[str] = None) -> None:
        if prefix is None:
            self._buckets.clear()
            return
        for k in list(self._buckets.keys()):
            if k.startswith(prefix):
                self._buckets.pop(k, None)


rate_limiter = SlidingWindowRateLimiter()


def enforce_ip_rate_limit(scope: str, limit: int, window_seconds: int = 60):
    """FastAPI dependency enforcing IP-based sliding-window limits."""

    async def _dependency(request: Request) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        ip = extract_client_ip(request) or "unknown"
        ok, retry_after = rate_limiter.check_and_consume(
            f"ip:{scope}:{ip}", limit=limit, window_seconds=window_seconds
        )
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded for {scope}. Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    return _dependency


def enforce_user_rate_limit(scope: str, limit: int, window_seconds: int = 60):
    """FastAPI dependency enforcing authenticated user + IP sliding-window limits."""

    async def _dependency(
        request: Request,
        user: User = Depends(get_current_user),
    ) -> User:
        if not settings.RATE_LIMIT_ENABLED:
            return user
        ip = extract_client_ip(request) or "unknown"
        ok, retry_after = rate_limiter.check_and_consume(
            f"user:{scope}:{user.id}:{ip}", limit=limit, window_seconds=window_seconds
        )
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many requests for {scope}. Retry after {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        return user

    return _dependency
