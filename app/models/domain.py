from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    deriv_user_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    display_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    password_hash: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(24), default="user", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

    accounts: Mapped[list["DerivAccount"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class DerivAccount(Base):
    __tablename__ = "deriv_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    login_id: Mapped[str] = mapped_column(String(64), index=True)
    account_type: Mapped[str] = mapped_column(String(16), default="demo")  # demo | real
    currency: Mapped[str] = mapped_column(String(16), default="USD")
    encrypted_oauth_token: Mapped[str] = mapped_column(Text, default="")
    token_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    needs_reconnect: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    sandbox_balance: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    user: Mapped["User"] = relationship(back_populates="accounts")


class DerivApp(Base):
    """Registered Deriv OAuth apps managed server-side (supports per-app consent)."""

    __tablename__ = "deriv_apps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    app_id: Mapped[str] = mapped_column(String(32))
    client_id: Mapped[str] = mapped_column(String(128))
    encrypted_client_secret: Mapped[str] = mapped_column(Text, default="")
    redirect_uri: Mapped[str] = mapped_column(String(512))
    scopes: Mapped[str] = mapped_column(String(255), default="trade account_manage")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class BotSession(Base):
    __tablename__ = "bot_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    account_login_id: Mapped[str] = mapped_column(String(64), index=True)
    bot_slug: Mapped[str] = mapped_column(String(64), index=True)
    mode: Mapped[str] = mapped_column(String(24), default="server")  # server | cloud_pilot
    market: Mapped[str] = mapped_column(String(32), default="1HZ100V")
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    strategy_config_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    recovery_state_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stake: Mapped[float] = mapped_column(Float, default=1.0)
    take_profit: Mapped[float] = mapped_column(Float, default=10.0)
    stop_loss: Mapped[float] = mapped_column(Float, default=10.0)
    status: Mapped[str] = mapped_column(String(32), default="idle", index=True)
    net_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    trades_count: Mapped[int] = mapped_column(Integer, default=0)
    wins_count: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class TradeLog(Base):
    __tablename__ = "trade_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    session_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("bot_sessions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    bot_slug: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    account_login_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    deriv_contract_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    market: Mapped[str] = mapped_column(String(32))
    contract_type: Mapped[str] = mapped_column(String(32))
    barrier: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    duration: Mapped[int] = mapped_column(Integer, default=1)
    duration_unit: Mapped[str] = mapped_column(String(8), default="t")
    buy_price: Mapped[float] = mapped_column(Float)
    payout: Mapped[float] = mapped_column(Float, default=0.0)
    profit: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(24), default="open")  # open | won | lost
    executed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    settled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class CopyStrategy(Base):
    __tablename__ = "copy_strategies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    risk_level: Mapped[str] = mapped_column(String(24), default="medium")
    win_rate: Mapped[float] = mapped_column(Float, default=0.0)
    total_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    drawdown: Mapped[float] = mapped_column(Float, default=0.0)
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class CopySubscription(Base):
    __tablename__ = "copy_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    strategy_id: Mapped[int] = mapped_column(ForeignKey("copy_strategies.id", ondelete="CASCADE"), index=True)
    account_login_id: Mapped[str] = mapped_column(String(64))
    stake_override: Mapped[float] = mapped_column(Float, default=1.0)
    take_profit: Mapped[float] = mapped_column(Float, default=10.0)
    stop_loss: Mapped[float] = mapped_column(Float, default=10.0)
    status: Mapped[str] = mapped_column(String(24), default="paused")
    net_pnl: Mapped[float] = mapped_column(Float, default=0.0)


class BotCatalogItem(Base):
    """Admin-ready catalog metadata controlling tools displayed on Trade Insight."""

    __tablename__ = "bot_catalog_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(100))
    tagline: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32))  # analyzers | multi-market | auto-traders | accumulators
    contract_type: Mapped[str] = mapped_column(String(48))  # DIGITS | RISE_FALL | ACCU
    badge: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)  # POPULAR | NEW | PRO | CLOUD | MULTI
    risk_level: Mapped[str] = mapped_column(String(24), default="medium")
    route: Mapped[str] = mapped_column(String(120))
    icon_key: Mapped[str] = mapped_column(String(48))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class BotPreset(Base):
    """DB-backed curated presets displayed in the Bot Store and managed by Admin."""

    __tablename__ = "bot_presets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120))
    tier: Mapped[str] = mapped_column(String(24), default="FREE")
    category: Mapped[str] = mapped_column(String(48))
    market: Mapped[str] = mapped_column(String(32))
    contract_type: Mapped[str] = mapped_column(String(48))
    strategy: Mapped[str] = mapped_column(String(32), default="fixed")
    stake: Mapped[float] = mapped_column(Float, default=1.0)
    take_profit: Mapped[float] = mapped_column(Float, default=10.0)
    stop_loss: Mapped[float] = mapped_column(Float, default=10.0)
    multiplier: Mapped[float] = mapped_column(Float, default=2.0)
    max_steps: Mapped[int] = mapped_column(Integer, default=3)
    barrier: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    bot_route: Mapped[str] = mapped_column(String(120))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class PlatformAnnouncement(Base):
    __tablename__ = "platform_announcements"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    summary: Mapped[str] = mapped_column(String(400))
    tag: Mapped[str] = mapped_column(String(32), default="NEW")
    target_route: Mapped[str] = mapped_column(String(200), default="/")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class SiteSetting(Base):
    __tablename__ = "site_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class AuditLog(Base):
    """Immutable audit log for security- and money-critical user actions."""

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(64), index=True)
    resource_type: Mapped[str] = mapped_column(String(48))
    resource_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    account_login_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True)
