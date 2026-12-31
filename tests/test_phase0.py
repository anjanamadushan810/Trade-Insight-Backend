import os
from pathlib import Path

from fastapi.testclient import TestClient

# Use an isolated test database for Phase 0 verification
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase0.db"

from app.core.security import create_jwt_token, decrypt_secret, encrypt_secret  # noqa: E402
from app.main import app  # noqa: E402


def test_security_encryption_roundtrip():
    sample = "deriv_secret_token_abc123"
    encrypted = encrypt_secret(sample)
    assert encrypted != sample
    assert decrypt_secret(encrypted) == sample


def test_health_bootstrap_and_admin_stub():
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            bootstrap = client.get("/api/v1/platform/bootstrap")
            assert bootstrap.status_code == 200
            data = bootstrap.json()
            assert data["platform_name"] == "Trade Insight"
            assert len(data["tools"]) == 9
            slugs = {t["slug"] for t in data["tools"]}
            assert slugs == {
                "digit-pulse",
                "multi-strike",
                "matrix-grid",
                "digit-pad",
                "precision-strike",
                "twin-execution",
                "growth-engine",
                "strategy-vault",
                "precision-classic",
            }
            assert len(data["announcements"]) >= 2

            # Admin stub must block unauthenticated and non-admin callers
            assert client.get("/api/v1/admin/status").status_code == 401
            user_token = create_jwt_token("user-1", extra_claims={"role": "user"})
            assert (
                client.get(
                    "/api/v1/admin/status",
                    headers={"Authorization": f"Bearer {user_token}"},
                ).status_code
                == 403
            )
    finally:
        db_file = Path("test_phase0.db")
        if db_file.exists():
            db_file.unlink()
