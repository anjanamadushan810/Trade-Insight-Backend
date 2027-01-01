from typing import List

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.domain import BotPreset
from app.schemas.ecosystem import BotPresetOut

router = APIRouter(prefix="/store", tags=["bot-store"])


@router.get("/presets", response_model=List[BotPresetOut])
async def list_bot_presets(db: AsyncSession = Depends(get_db)) -> List[BotPresetOut]:
    """Return active curated presets stored in the database."""
    rows = (
        await db.execute(
            select(BotPreset)
            .where(BotPreset.is_active.is_(True))
            .order_by(BotPreset.id.asc())
        )
    ).scalars().all()
    return [BotPresetOut.model_validate(row) for row in rows]
