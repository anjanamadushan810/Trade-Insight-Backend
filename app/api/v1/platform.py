from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.models.domain import BotCatalogItem, PlatformAnnouncement, SiteSetting
from app.schemas.platform import PlatformBootstrapOut

router = APIRouter(prefix="/platform", tags=["platform"])
settings = get_settings()


@router.get("/bootstrap", response_model=PlatformBootstrapOut)
async def get_platform_bootstrap(db: AsyncSession = Depends(get_db)) -> PlatformBootstrapOut:
    """Public bootstrap payload: enabled bots catalog, announcements, and safe defaults."""
    tools = (
        await db.execute(
            select(BotCatalogItem)
            .where(BotCatalogItem.is_enabled.is_(True))
            .order_by(BotCatalogItem.sort_order.asc())
        )
    ).scalars().all()

    announcements = (
        await db.execute(
            select(PlatformAnnouncement)
            .where(PlatformAnnouncement.is_active.is_(True))
            .order_by(PlatformAnnouncement.id.desc())
            .limit(10)
        )
    ).scalars().all()

    raw_settings = (await db.execute(select(SiteSetting))).scalars().all()
    kv = {row.key: row.value for row in raw_settings}

    return PlatformBootstrapOut(
        platform_name=kv.get("platform_name", "Trade Insight"),
        maintenance_mode=kv.get("maintenance_mode", "false").lower() == "true",
        default_stake=float(kv.get("default_stake", "1.0")),
        max_stake=float(kv.get("max_stake", "500.0")),
        default_take_profit=float(kv.get("default_take_profit", "10.0")),
        default_stop_loss=float(kv.get("default_stop_loss", "10.0")),
        deriv_public_ws_url=f"{settings.DERIV_WS_V3_URL}?app_id={settings.DERIV_APP_ID}",
        tools=list(tools),
        announcements=list(announcements),
    )
