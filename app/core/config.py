from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SECRET_MARKERS = {
    "dev-only-change-this-trade-insight-jwt-secret-key",
    "dev-only-change-this-32-byte-aes-gcm-secret-key!",
    "changeme",
    "secret",
    "",
}


class Settings(BaseSettings):
    """Typed environment configuration for Trade Insight Backend."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Trade Insight API"
    ENVIRONMENT: str = "development"
    DEBUG: bool = True
    AUTO_CREATE_TABLES: bool = True
    API_V1_PREFIX: str = "/api/v1"

    DATABASE_URL: str = "sqlite+aiosqlite:///./trade_insight.db"
    REDIS_URL: str = "redis://localhost:6379/0"

    CORS_ORIGINS: str = (
        "http://localhost:3000,http://127.0.0.1:3000,"
        "http://localhost:3001,http://127.0.0.1:3001"
    )

    JWT_SECRET_KEY: str = "dev-only-change-this-trade-insight-jwt-secret-key"
    JWT_ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "trade-insight-api"
    JWT_ACCESS_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_EXPIRE_DAYS: int = 7
    AUTH_ENCRYPTION_KEY: str = "dev-only-change-this-32-byte-aes-gcm-secret-key!"
    ADMIN_SEED_EMAIL: str = "admin@tradeinsight.local"
    ADMIN_SEED_PASSWORD: str = "Admin@TradeInsight2027"

    DERIV_APP_ID: str = "1089"
    DERIV_OAUTH_CLIENT_ID: str = ""
    DERIV_OAUTH_CLIENT_SECRET: str = ""
    DERIV_OAUTH_REDIRECT_URI: str = "http://localhost:3000/deriv/callback"
    DERIV_OAUTH_SCOPES: str = "trade account_manage"
    DERIV_WS_V3_URL: str = "wss://ws.derivws.com/websockets/v3"
    DERIV_WS_TIMEOUT_SECONDS: float = 12.0
    ENABLE_LIVE_TICK_HUB: bool = False
    ENABLE_REDIS_PUBSUB: bool = False
    RATE_LIMIT_ENABLED: bool = True

    @property
    def cors_origin_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


def validate_runtime_security(cfg: Settings) -> None:
    """Fail closed if insecure development secrets or flags are left enabled outside development."""
    if cfg.ENVIRONMENT.strip().lower() == "development":
        return

    if cfg.JWT_SECRET_KEY.strip() in _INSECURE_SECRET_MARKERS or len(cfg.JWT_SECRET_KEY.strip()) < 32:
        raise RuntimeError(
            "Security error: JWT_SECRET_KEY must be replaced with a >=32-character secret outside development."
        )
    if cfg.AUTH_ENCRYPTION_KEY.strip() in _INSECURE_SECRET_MARKERS or len(cfg.AUTH_ENCRYPTION_KEY.strip()) < 32:
        raise RuntimeError(
            "Security error: AUTH_ENCRYPTION_KEY must be replaced with a >=32-character secret outside development."
        )
    if cfg.DEBUG:
        raise RuntimeError("Security error: DEBUG must be False outside development.")
    if "*" in cfg.cors_origin_list:
        raise RuntimeError("Security error: Wildcard CORS origin '*' is forbidden outside development.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
