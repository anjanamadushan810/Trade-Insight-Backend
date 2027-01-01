from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator


class AdminLoginIn(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)
    password: str = Field(..., min_length=6, max_length=255)


class AdminGuardrailsUpdateIn(BaseModel):
    platform_name: str = Field(..., min_length=2, max_length=120)
    default_stake: float = Field(..., ge=0.35, le=5000.0)
    max_stake: float = Field(..., ge=0.35, le=5000.0)
    default_take_profit: float = Field(..., gt=0, le=100000.0)
    default_stop_loss: float = Field(..., gt=0, le=100000.0)

    @model_validator(mode="after")
    def _validate_stake_bounds(self) -> "AdminGuardrailsUpdateIn":
        if self.default_stake > self.max_stake:
            raise ValueError("default_stake cannot exceed max_stake")
        return self


class AdminGuardrailsOut(BaseModel):
    platform_name: str
    maintenance_mode: bool
    default_stake: float
    max_stake: float
    default_take_profit: float
    default_stop_loss: float
    deriv_public_ws_url: str


class AdminMaintenanceToggleIn(BaseModel):
    enabled: bool
    confirm_phrase: str = Field(..., min_length=4, max_length=32)
    reason: str = Field(..., min_length=4, max_length=300)


class AdminAnnouncementCreateIn(BaseModel):
    title: str = Field(..., min_length=2, max_length=160)
    summary: str = Field(..., min_length=4, max_length=400)
    tag: str = Field(default="NEW", min_length=2, max_length=32)
    target_route: str = Field(default="/", min_length=1, max_length=200)
    is_active: bool = True


class AdminAnnouncementUpdateIn(BaseModel):
    title: Optional[str] = Field(default=None, min_length=2, max_length=160)
    summary: Optional[str] = Field(default=None, min_length=4, max_length=400)
    tag: Optional[str] = Field(default=None, min_length=2, max_length=32)
    target_route: Optional[str] = Field(default=None, min_length=1, max_length=200)
    is_active: Optional[bool] = None


class AdminAnnouncementOut(BaseModel):
    id: int
    title: str
    summary: str
    tag: str
    target_route: str
    is_active: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class AdminDerivAppCreateIn(BaseModel):
    app_key: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9-_]+$")
    name: str = Field(..., min_length=2, max_length=120)
    app_id: str = Field(..., min_length=1, max_length=32)
    client_id: str = Field(default="", max_length=128)
    client_secret: Optional[str] = Field(default=None, max_length=256)
    redirect_uri: str = Field(..., min_length=4, max_length=512)
    scopes: str = Field(default="trade account_manage", min_length=2, max_length=255)
    is_default: bool = False
    is_active: bool = True


class AdminDerivAppUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    app_id: Optional[str] = Field(default=None, min_length=1, max_length=32)
    client_id: Optional[str] = Field(default=None, max_length=128)
    client_secret: Optional[str] = Field(default=None, max_length=256)
    redirect_uri: Optional[str] = Field(default=None, min_length=4, max_length=512)
    scopes: Optional[str] = Field(default=None, min_length=2, max_length=255)
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None


class AdminDerivAppOut(BaseModel):
    app_key: str
    name: str
    app_id: str
    client_id: str
    redirect_uri: str
    scopes: str
    is_default: bool
    is_active: bool
    has_client_secret: bool


class AdminBotMetricOut(BaseModel):
    bot_slug: str
    bot_name: str
    trades_count: int
    wins_count: int
    losses_count: int
    win_rate: float
    net_pnl: float
    active_sessions: int


class AdminOverviewOut(BaseModel):
    total_users: int
    active_users: int
    suspended_users: int
    total_accounts: int
    real_accounts: int
    demo_accounts: int
    reconnect_flagged_accounts: int
    running_sessions: int
    paused_sessions: int
    total_trades: int
    won_trades: int
    platform_net_pnl: float
    copy_strategies_count: int
    active_copy_subscriptions: int
    enabled_bots_count: int
    active_announcements_count: int
    maintenance_mode: bool
    max_stake: float
    bot_metrics: List[AdminBotMetricOut]


class AdminActionReasonIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=300)


class AdminBotCatalogOut(BaseModel):
    id: int
    slug: str
    name: str
    tagline: str
    category: str
    contract_type: str
    badge: Optional[str] = None
    risk_level: str
    route: str
    icon_key: str
    sort_order: int
    is_enabled: bool

    model_config = {"from_attributes": True}


class AdminBotCatalogUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=100)
    tagline: Optional[str] = Field(default=None, min_length=4, max_length=200)
    badge: Optional[str] = Field(default=None, max_length=32)
    risk_level: Optional[Literal["low", "medium", "high"]] = None
    sort_order: Optional[int] = Field(default=None, ge=0, le=1000)
    is_enabled: Optional[bool] = None


class AdminBotCatalogReorderIn(BaseModel):
    slugs: List[str] = Field(..., min_length=1, max_length=100)


class AdminBotPresetCreateIn(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    name: str = Field(..., min_length=2, max_length=120)
    tier: Literal["FREE", "PRO", "VIP"] = "FREE"
    category: str = Field(..., min_length=2, max_length=48)
    market: str = Field(..., min_length=2, max_length=32)
    contract_type: str = Field(..., min_length=2, max_length=48)
    strategy: str = Field(default="fixed", min_length=2, max_length=32)
    stake: float = Field(..., ge=0.35, le=5000.0)
    take_profit: float = Field(..., gt=0, le=100000.0)
    stop_loss: float = Field(..., gt=0, le=100000.0)
    multiplier: float = Field(default=2.0, ge=1.0, le=50.0)
    max_steps: int = Field(default=3, ge=0, le=100)
    barrier: Optional[str] = Field(default=None, max_length=32)
    description: str = Field(..., min_length=4, max_length=1000)
    bot_route: str = Field(..., min_length=2, max_length=120)
    is_active: bool = True


class AdminBotPresetUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    tier: Optional[Literal["FREE", "PRO", "VIP"]] = None
    category: Optional[str] = Field(default=None, min_length=2, max_length=48)
    market: Optional[str] = Field(default=None, min_length=2, max_length=32)
    contract_type: Optional[str] = Field(default=None, min_length=2, max_length=48)
    strategy: Optional[str] = Field(default=None, min_length=2, max_length=32)
    stake: Optional[float] = Field(default=None, ge=0.35, le=5000.0)
    take_profit: Optional[float] = Field(default=None, gt=0, le=100000.0)
    stop_loss: Optional[float] = Field(default=None, gt=0, le=100000.0)
    multiplier: Optional[float] = Field(default=None, ge=1.0, le=50.0)
    max_steps: Optional[int] = Field(default=None, ge=0, le=100)
    barrier: Optional[str] = Field(default=None, max_length=32)
    description: Optional[str] = Field(default=None, min_length=4, max_length=1000)
    bot_route: Optional[str] = Field(default=None, min_length=2, max_length=120)
    is_active: Optional[bool] = None


class AdminBotPresetOut(BaseModel):
    id: int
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
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class AdminCopyStrategyCreateIn(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9-]+$")
    name: str = Field(..., min_length=2, max_length=120)
    description: str = Field(..., min_length=4, max_length=1000)
    risk_level: Literal["low", "medium", "high"] = "medium"
    win_rate: float = Field(default=60.0, ge=0.0, le=100.0)
    total_pnl: float = Field(default=0.0, ge=-1000000.0, le=10000000.0)
    drawdown: float = Field(default=0.0, ge=0.0, le=100.0)
    is_featured: bool = False
    is_active: bool = True


class AdminCopyStrategyUpdateIn(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, min_length=4, max_length=1000)
    risk_level: Optional[Literal["low", "medium", "high"]] = None
    win_rate: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    total_pnl: Optional[float] = Field(default=None, ge=-1000000.0, le=10000000.0)
    drawdown: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    is_featured: Optional[bool] = None
    is_active: Optional[bool] = None


class AdminCopyStrategyOut(BaseModel):
    id: int
    slug: str
    name: str
    description: str
    risk_level: str
    win_rate: float
    total_pnl: float
    drawdown: float
    is_featured: bool
    is_active: bool
    subscribers_count: int = 0
    active_subscribers_count: int = 0
    sparkline: List[float] = []


class AdminCopySubscriptionOut(BaseModel):
    id: int
    user_id: int
    user_display_name: Optional[str] = None
    user_deriv_id: Optional[str] = None
    strategy_id: int
    strategy_slug: str
    strategy_name: str
    account_login_id: str
    stake_override: float
    take_profit: float
    stop_loss: float
    status: str
    net_pnl: float
