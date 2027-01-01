from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

from app.api.v1 import (
    accounts,
    admin,
    admin_stub,
    auth,
    bots,
    copy_trading,
    deriv_oauth,
    platform,
    signals,
    store,
    trades,
)
from app.core.config import get_settings, validate_runtime_security
from app.core.database import AsyncSessionLocal, Base, engine
from app.core.seed import seed_initial_data
from app.services.bot_engine import bot_engine
from app.services.deriv_ws_pool import deriv_ws_pool
from app.services.redis_bridge import redis_bridge
from app.services.tick_hub import tick_hub
from app.ws.connection_manager import ws_manager
from app.ws.router import router as ws_router

settings = get_settings()

_NO_STORE_PREFIXES = (
    f"{settings.API_V1_PREFIX}/auth",
    f"{settings.API_V1_PREFIX}/deriv",
    f"{settings.API_V1_PREFIX}/accounts",
    f"{settings.API_V1_PREFIX}/admin",
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Attach defensive HTTP security headers on all API responses."""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if any(request.url.path.startswith(prefix) for prefix in _NO_STORE_PREFIXES):
            response.headers["Cache-Control"] = "no-store"
        if settings.ENVIRONMENT.strip().lower() != "development":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_runtime_security(settings)
    if settings.AUTO_CREATE_TABLES:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSessionLocal() as db:
            await seed_initial_data(db)
        await bot_engine.recover_orphaned_sessions()
    if settings.ENABLE_REDIS_PUBSUB:
        await redis_bridge.start(ws_manager.deliver_local)
    if settings.ENABLE_LIVE_TICK_HUB:
        tick_hub.start()
    yield
    await bot_engine.stop_all_sessions()
    await tick_hub.stop()
    await deriv_ws_pool.close_all()
    await redis_bridge.stop()
    await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    version="0.2.0",
    lifespan=lifespan,
)

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
)

api_v1 = APIRouter(prefix=settings.API_V1_PREFIX)
api_v1.include_router(platform.router)
api_v1.include_router(deriv_oauth.router)
api_v1.include_router(auth.router)
api_v1.include_router(accounts.router)
api_v1.include_router(bots.router)
api_v1.include_router(trades.router)
api_v1.include_router(copy_trading.router)
api_v1.include_router(signals.router)
api_v1.include_router(store.router)
api_v1.include_router(admin.router)
api_v1.include_router(admin_stub.router)
app.include_router(api_v1)
app.include_router(ws_router)


@app.get("/health", tags=["system"])
async def health_check() -> dict:
    return {
        "status": "ok",
        "service": "trade-insight-backend",
        "environment": settings.ENVIRONMENT,
    }
