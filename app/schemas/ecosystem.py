from typing import List, Optional
from pydantic import BaseModel, Field


class CopyStrategyOut(BaseModel):
    id: int
    slug: str
    name: str
    description: str
    risk_level: str
    win_rate: float
    total_pnl: float
    drawdown: float
    is_featured: bool
    sparkline: List[float] = []


class CopySubscribeIn(BaseModel):
    strategy_id: int
    stake_override: float = Field(default=1.0, ge=0.35, le=5000.0)
    take_profit: float = Field(default=15.0, gt=0, le=100000.0)
    stop_loss: float = Field(default=15.0, gt=0, le=100000.0)
    confirm_real: bool = False


class CopySubscriptionOut(BaseModel):
    id: int
    strategy_id: int
    strategy_name: str
    account_login_id: str
    stake_override: float
    take_profit: float
    stop_loss: float
    status: str
    net_pnl: float


class SignalOut(BaseModel):
    id: str
    market: str
    market_label: str
    contract_type: str
    barrier: Optional[str] = None
    confidence: int
    timeframe: str
    rationale: str
    source: str = "tick_hub"
    generated_at: str


class BotPresetOut(BaseModel):
    slug: str
    name: str
    tier: str
    category: str
    market: str
    contract_type: str
    strategy: str
    stake: float
    take_profit: float
    stop_loss: float
    multiplier: float
    max_steps: int
    barrier: Optional[str] = None
    description: str
    bot_route: str

    model_config = {"from_attributes": True}
