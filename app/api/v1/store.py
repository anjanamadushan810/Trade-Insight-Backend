from typing import List

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.domain import BotCatalogItem, BotPreset
from app.schemas.ecosystem import BotPresetOut

router = APIRouter(prefix="/store", tags=["bot-store"])


@router.get("/presets", response_model=List[BotPresetOut])
async def list_bot_presets(db: AsyncSession = Depends(get_db)) -> List[BotPresetOut]:
    """Return active curated presets whose target catalog bot is enabled."""
    enabled_routes = {
        r
        for r in (
            await db.execute(
                select(BotCatalogItem.route).where(BotCatalogItem.is_enabled.is_(True))
            )
        ).scalars().all()
    }
    rows = (
        await db.execute(
            select(BotPreset)
            .where(BotPreset.is_active.is_(True))
            .order_by(BotPreset.id.asc())
        )
    ).scalars().all()
    return [
        BotPresetOut.model_validate(row)
        for row in rows
        if not enabled_routes or row.bot_route in enabled_routes
    ]
