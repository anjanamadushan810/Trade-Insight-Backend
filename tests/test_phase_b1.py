import asyncio
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b1.db"

from app.core.config import Settings, validate_runtime_security  # noqa: E402
from app.core.database import engine as app_engine  # noqa: E402
from app.core.security import (  # noqa: E402
    create_jwt_token,
    decrypt_secret,
    decode_jwt_token,
    encrypt_secret,
    extract_token_subject_id,
)
from app.main import app  # noqa: E402


def test_b1_security_validation_and_token_hygiene():
    # Production must reject default weak keys, DEBUG=True, and wildcard CORS
    insecure_prod = Settings(ENVIRONMENT="production")
    with pytest.raises(RuntimeError):
        validate_runtime_security(insecure_prod)

    weak_key_prod = Settings(
        ENVIRONMENT="production",
        DEBUG=False,
        JWT_SECRET_KEY="short",
        AUTH_ENCRYPTION_KEY="a" * 40,
        CORS_ORIGINS="https://app.tradeinsight.io",
    )
    with pytest.raises(RuntimeError):
        validate_runtime_security(weak_key_prod)

    wildcard_cors_prod = Settings(
        ENVIRONMENT="production",
        DEBUG=False,
        JWT_SECRET_KEY="x" * 48,
        AUTH_ENCRYPTION_KEY="y" * 48,
        CORS_ORIGINS="*",
    )
    with pytest.raises(RuntimeError):
        validate_runtime_security(wildcard_cors_prod)

    valid_prod = Settings(
        ENVIRONMENT="production",
        DEBUG=False,
        JWT_SECRET_KEY="x" * 48,
        AUTH_ENCRYPTION_KEY="y" * 48,
        CORS_ORIGINS="https://app.tradeinsight.io",
    )
    validate_runtime_security(valid_prod)

    # AES-256-GCM tamper detection
    cipher = encrypt_secret("my-deriv-oauth-token")
    tampered = cipher[:-4] + "ZZZZ"
    with pytest.raises(ValueError):
        decrypt_secret(tampered)

    # Malformed JWT sub extraction safely returns None
    bad_sub_token = create_jwt_token("not-an-integer")
    decoded = decode_jwt_token(bad_sub_token)
    assert decoded is not None and "jti" in decoded
    assert extract_token_subject_id(decoded) is None


def test_b1_headers_catalog_presets_and_audit_trail():
    try:
        with TestClient(app) as client:
            # 1. Security headers + no-store on auth/deriv routes
            boot = client.get("/api/v1/platform/bootstrap")
            assert boot.status_code == 200
            assert boot.headers.get("X-Content-Type-Options") == "nosniff"
            assert boot.headers.get("X-Frame-Options") == "DENY"
            assert boot.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"

            data = boot.json()
            assert data["max_stake"] == 5000.0
            slugs = [t["slug"] for t in data["tools"]]
            assert len(slugs) == 9
            assert "cloud-pilot" not in slugs
            assert "tick-radar" not in slugs
            assert "digit-pulse-pro" not in slugs

            # 2. Store presets no longer point to removed routes
            presets = client.get("/api/v1/store/presets").json()
            assert len(presets) >= 5
            assert all(p["bot_route"] != "/bots/cloud-pilot" for p in presets)

            # 3. Demo session & account switch create immutable audit logs + no-store header
            sess_resp = client.post("/api/v1/deriv/oauth/demo-session")
            assert sess_resp.status_code == 200
            assert sess_resp.headers.get("Cache-Control") == "no-store"
            headers = {"Authorization": f"Bearer {sess_resp.json()['access_token']}"}

            sw = client.post("/api/v1/accounts/switch", json={"login_id": "CR4408812"}, headers=headers)
            assert sw.status_code == 200
            sw_back = client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)
            assert sw_back.status_code == 200

        async def _verify_schema_and_audit():
            verify_engine = create_async_engine(app_engine.url)
            async with verify_engine.connect() as conn:
                actions = (
                    await conn.execute(text("SELECT action FROM audit_logs ORDER BY id ASC"))
                ).scalars().all()
                assert "auth.demo_session" in actions
                assert "account.switch" in actions

                trade_cols = [
                    row[1]
                    for row in (await conn.execute(text("PRAGMA table_info(trade_logs)"))).fetchall()
                ]
                assert "bot_slug" in trade_cols
                assert "account_login_id" in trade_cols
                assert "barrier" in trade_cols
                assert "duration" in trade_cols
                assert "duration_unit" in trade_cols

                acc_cols = [
                    row[1]
                    for row in (await conn.execute(text("PRAGMA table_info(deriv_accounts)"))).fetchall()
                ]
                assert "sandbox_balance" in acc_cols
            await verify_engine.dispose()

        asyncio.run(_verify_schema_and_audit())
    finally:
        for leftover in (Path("test_phase_b1.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
