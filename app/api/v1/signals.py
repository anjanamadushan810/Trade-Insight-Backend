from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.deps import get_current_user
from app.models.domain import User
from app.schemas.ecosystem import SignalOut
from app.services.risk_guard import ALLOWED_MARKETS
from app.services.signal_engine import signal_engine

router = APIRouter(prefix="/signals", tags=["signals"])


@router.get("/live", response_model=List[SignalOut])
async def get_live_signals(
    market: Optional[str] = Query(default=None),
    window: int = Query(default=100, ge=15, le=1000),
) -> List[SignalOut]:
    """Return live confidence-scored synthetic-index trade signals computed from TickHub."""
    if market is not None and market not in ALLOWED_MARKETS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported market '{market}'.",
        )
    return signal_engine.generate_live_signals(symbol=market, window=window)


@router.post("/broadcast")
async def broadcast_live_signals(
    min_confidence: int = Query(default=80, ge=50, le=99),
    user: User = Depends(get_current_user),
) -> dict:
    """Push top high-confidence live signals into the authenticated user's WS console."""
    sent = await signal_engine.broadcast_top_signals_to_user(user.id, min_confidence=min_confidence)
    return {"broadcasted": sent}
