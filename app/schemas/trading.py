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


class StrategyConfigIn(BaseModel):
    driver: Literal[
        "immediate",
        "digit_frequency",
        "pattern_vault",
        "zigzag",
        "straddle",
        "matrix_cycle",
        "accumulator",
    ] = "immediate"
    tick_window: int = Field(default=100, ge=5, le=1000)
    freq_mode: Literal["coldest_differs", "hot_matches", "over_under_bias", "even_odd_bias"] = "coldest_differs"
    min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)
    pattern_tokens: Optional[List[str]] = Field(default=None, max_length=12)
    pattern_alphabet: Literal["EO", "RF", "OU"] = "EO"
    zigzag_length: int = Field(default=4, ge=2, le=12)
    virtual_loss_threshold: int = Field(default=0, ge=0, le=10)
    back_to_virtual_on_win: bool = True
    basket_markets: Optional[List[str]] = Field(default=None, max_length=20)
    cycle_recovery: bool = True
    straddle_offset: Optional[str] = Field(default=None, max_length=20)
    max_compression_pct: float = Field(default=0.003, gt=0, le=0.25)
    accu_target_profit: Optional[float] = Field(default=None, gt=0, le=5000.0)
    accu_target_ticks: Optional[int] = Field(default=None, ge=1, le=100)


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
    strategy_config: Optional[StrategyConfigIn] = None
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
    accu_target_profit: Optional[float] = Field(default=None, gt=0, le=5000.0)
    accu_target_ticks: Optional[int] = Field(default=None, ge=1, le=100)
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
