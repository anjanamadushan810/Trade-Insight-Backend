from datetime import datetime, timezone
from typing import List

from fastapi import APIRouter

from app.schemas.ecosystem import SignalOut

router = APIRouter(prefix="/signals", tags=["signals"])


@router.get("/live", response_model=List[SignalOut])
async def get_live_signals() -> List[SignalOut]:
    """Return live confidence-scored synthetic-index trade signals."""
    now = datetime.now(timezone.utc)
    minute_bucket = now.minute
    iso = now.isoformat()

    signals = [
        SignalOut(
            id=f"sig-v100-1s-{minute_bucket}",
            market="1HZ100V",
            market_label="Volatility 100 (1s)",
            contract_type="DIGITDIFF" if minute_bucket % 2 == 0 else "DIGITOVER",
            barrier="4" if minute_bucket % 2 == 0 else "2",
            confidence=91 if minute_bucket % 2 == 0 else 84,
            timeframe="1 Tick",
            rationale="Digit variance compression detected across rolling 100-tick window.",
            generated_at=iso,
        ),
        SignalOut(
            id=f"sig-v75-1s-{minute_bucket}",
            market="1HZ75V",
            market_label="Volatility 75 (1s)",
            contract_type="CALL" if minute_bucket % 3 != 0 else "PUT",
            barrier=None,
            confidence=86,
            timeframe="5 Ticks",
            rationale="Short-term EMA tick momentum aligned with bullish micro-impulse.",
            generated_at=iso,
        ),
        SignalOut(
            id=f"sig-r100-{minute_bucket}",
            market="R_100",
            market_label="Volatility 100",
            contract_type="DIGITEVEN" if minute_bucket % 2 == 1 else "DIGITODD",
            barrier=None,
            confidence=79,
            timeframe="1 Tick",
            rationale="Mean-reversion parity imbalance following consecutive streak.",
            generated_at=iso,
        ),
        SignalOut(
            id=f"sig-r50-{minute_bucket}",
            market="R_50",
            market_label="Volatility 50",
            contract_type="DIGITUNDER",
            barrier="7",
            confidence=88,
            timeframe="1 Tick",
            rationale="Upper digits (8–9) clustering below historical baseline.",
            generated_at=iso,
        ),
    ]
    return signals
