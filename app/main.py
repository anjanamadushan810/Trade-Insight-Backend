from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import (
    accounts,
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
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, Base, engine
from app.core.seed import seed_initial_data
from app.ws.router import router as ws_router

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.AUTO_CREATE_TABLES:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSessionLocal() as db:
            await seed_initial_data(db)
    yield
    await engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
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
