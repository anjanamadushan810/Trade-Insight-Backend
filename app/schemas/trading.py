from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field


ContractTypeLiteral = Literal[
    "CALL",
    "PUT",
    "DIGITEVEN",
    "DIGITODD",
    "DIGITOVER",
    "DIGITUNDER",
    "DIGITMATCH",
    "DIGITDIFF",
    "ACCU",
]


class BotStartIn(BaseModel):
    bot_slug: str = Field(default="ai-auto-trader", min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    mode: Literal["server", "cloud_pilot"] = "server"
    market: str = Field(default="1HZ100V", min_length=2, max_length=32)
    contract_type: ContractTypeLiteral = "CALL"
    strategy: Literal["martingale", "fixed", "anti_martingale"] = "martingale"
    stake: float = Field(default=1.0, gt=0, le=5000.0)
    take_profit: float = Field(default=10.0, gt=0, le=100000.0)
    stop_loss: float = Field(default=10.0, gt=0, le=100000.0)
    duration: int = Field(default=5, ge=1, le=3600)
    duration_unit: Literal["t", "s", "m", "h", "d"] = "t"
    multiplier: float = Field(default=2.1, ge=1.0, le=50.0)
    max_steps: int = Field(default=5, ge=1, le=100)
    barrier: Optional[str] = Field(default=None, max_length=32)
    growth_rate: Optional[float] = Field(default=None, ge=0.01, le=0.05)
    confirm_real: bool = False


class InstantTradeIn(BaseModel):
    bot_slug: Optional[str] = Field(default=None, min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    market: str = Field(default="1HZ100V", min_length=2, max_length=32)
    contract_type: ContractTypeLiteral
    stake: float = Field(default=1.0, gt=0, le=5000.0)
    duration: int = Field(default=1, ge=1, le=3600)
    duration_unit: Literal["t", "s", "m", "h", "d"] = "t"
    barrier: Optional[str] = Field(default=None, max_length=32)
    growth_rate: Optional[float] = Field(default=None, ge=0.01, le=0.05)
    confirm_real: bool = False


class BatchTradeIn(BaseModel):
    bot_slug: Optional[str] = Field(default=None, min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    trades: List[InstantTradeIn] = Field(..., min_length=1, max_length=20)
    confirm_real: bool = False


class BotSessionOut(BaseModel):
    id: int
    account_login_id: str
    bot_slug: str
    mode: str
    market: str
    status: str
    stake: float
    current_stake: Optional[float] = None
    step: int = 0
    cum_loss: float = 0.0
    take_profit: float
    stop_loss: float
    net_pnl: float
    trades_count: int
    wins_count: int
    started_at: datetime
    ended_at: Optional[datetime] = None
    config: Dict[str, Any] = {}

    model_config = {"from_attributes": True}


class TradeLogOut(BaseModel):
    id: int
    session_id: Optional[int] = None
    bot_slug: Optional[str] = None
    bot_name: Optional[str] = None
    account_login_id: Optional[str] = None
    deriv_contract_id: Optional[str] = None
    market: str
    contract_type: str
    barrier: Optional[str] = None
    duration: int = 1
    duration_unit: str = "t"
    buy_price: float
    payout: float
    profit: float
    status: str
    executed_at: datetime
    settled_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class TradeSummaryOut(BaseModel):
    total_trades: int
    wins: int
    losses: int
    win_rate: float
    net_pnl: float
    trades: List[TradeLogOut]


class BotStatsBucketOut(BaseModel):
    bot_slug: str
    bot_name: str
    account_login_id: Optional[str] = None
    trades_count: int
    wins_count: int
    losses_count: int
    win_rate: float
    net_pnl: float


class BotStatsSummaryOut(BaseModel):
    account_login_id: Optional[str] = None
    buckets: List[BotStatsBucketOut]


class BatchTradeOut(BaseModel):
    total: int
    wins: int
    total_profit: float
    trades: List[TradeLogOut]
