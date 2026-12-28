import csv
import io

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.domain import TradeLog, User
from app.schemas.trading import TradeLogOut, TradeSummaryOut

router = APIRouter(prefix="/trades", tags=["trades"])


@router.get("", response_model=TradeSummaryOut)
async def list_trades(
    limit: int = 40,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TradeSummaryOut:
    all_rows = (
        await db.execute(
            select(TradeLog)
            .where(TradeLog.user_id == user.id)
            .order_by(TradeLog.id.desc())
        )
    ).scalars().all()

    total = len(all_rows)
    wins = sum(1 for t in all_rows if t.status == "won")
    losses = sum(1 for t in all_rows if t.status == "lost")
    net_pnl = round(sum(t.profit for t in all_rows), 2)
    win_rate = round((wins / total) * 100, 1) if total > 0 else 0.0

    limited = all_rows[: min(100, max(1, limit))]
    return TradeSummaryOut(
        total_trades=total,
        wins=wins,
        losses=losses,
        win_rate=win_rate,
        net_pnl=net_pnl,
        trades=[TradeLogOut.model_validate(t) for t in limited],
    )


@router.get("/export")
async def export_trades_csv(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    rows = (
        await db.execute(
            select(TradeLog)
            .where(TradeLog.user_id == user.id)
            .order_by(TradeLog.id.desc())
        )
    ).scalars().all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["ID", "Contract ID", "Market", "Contract Type", "Stake", "Payout", "Profit", "Status", "Executed At"]
    )
    for r in rows:
        writer.writerow(
            [
                r.id,
                r.deriv_contract_id or "",
                r.market,
                r.contract_type,
                f"{r.buy_price:.2f}",
                f"{r.payout:.2f}",
                f"{r.profit:.2f}",
                r.status,
                r.executed_at.isoformat(),
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=trade_insight_journal.csv"},
    )
