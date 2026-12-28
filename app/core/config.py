from functools import lru_cache
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    JWT_SECRET_KEY: str = "dev-only-change-this-trade-insight-jwt-secret-key"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_EXPIRE_DAYS: int = 7
    AUTH_ENCRYPTION_KEY: str = "dev-only-change-this-32-byte-aes-gcm-secret-key!"

    DERIV_APP_ID: str = "1089"
    DERIV_OAUTH_CLIENT_ID: str = ""
    DERIV_OAUTH_CLIENT_SECRET: str = ""
    DERIV_OAUTH_REDIRECT_URI: str = "http://localhost:3000/deriv/callback"
    DERIV_OAUTH_SCOPES: str = "trade account_manage"
    DERIV_WS_V3_URL: str = "wss://ws.derivws.com/websockets/v3"

    @property
    def cors_origin_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
