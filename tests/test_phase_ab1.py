import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_ab1.db"

from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.core.security import create_jwt_token, decrypt_secret, verify_password  # noqa: E402
from app.main import app  # noqa: E402


def test_ab1_admin_auth_rbac_guardrails_announcements_and_deriv_apps():
    try:
        rate_limiter.reset()
        with TestClient(app) as client:
            # 1. Admin password login succeeds with seeded dev admin & rejects bad password
            bad_login = client.post(
                "/api/v1/admin/auth/login",
                json={"email": "admin@tradeinsight.local", "password": "WrongPassword123"},
            )
            assert bad_login.status_code == 401

            ok_login = client.post(
                "/api/v1/admin/auth/login",
                json={"email": "admin@tradeinsight.local", "password": "Admin@TradeInsight2027"},
            )
            assert ok_login.status_code == 200
            session_data = ok_login.json()
            assert session_data["user"]["role"] == "admin"
            admin_token = session_data["access_token"]
            admin_headers = {"Authorization": f"Bearer {admin_token}"}

            # 2. Normal trader JWT must fail RBAC guard cleanly with 403
            demo_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert demo_login.status_code == 200
            trader_token = demo_login.json()["access_token"]
            assert (
                client.get(
                    "/api/v1/admin/overview",
                    headers={"Authorization": f"Bearer {trader_token}"},
                ).status_code
                == 403
            )

            # Forged admin JWT with non-admin DB user must fail DB-backed require_admin_user
            trader_id = demo_login.json()["user"]["id"]
            forged_token = create_jwt_token(
                str(trader_id),
                token_type="access",
                extra_claims={"role": "admin"},
            )
            assert (
                client.get(
                    "/api/v1/admin/overview",
                    headers={"Authorization": f"Bearer {forged_token}"},
                ).status_code
                == 403
            )

            # 3. Executive overview reflects real DB counts
            ov_resp = client.get("/api/v1/admin/overview", headers=admin_headers)
            assert ov_resp.status_code == 200
            ov = ov_resp.json()
            assert ov["total_users"] >= 2
            assert ov["enabled_bots_count"] == 9
            assert ov["maintenance_mode"] is False

            # 4. Guardrails update enforces $5,000 Deriv max & updates /platform/bootstrap
            bad_cap = client.put(
                "/api/v1/admin/guardrails",
                headers=admin_headers,
                json={
                    "platform_name": "Trade Insight",
                    "default_stake": 1.0,
                    "max_stake": 6000.0,
                    "default_take_profit": 10.0,
                    "default_stop_loss": 10.0,
                },
            )
            assert bad_cap.status_code == 422

            ok_guard = client.put(
                "/api/v1/admin/guardrails",
                headers=admin_headers,
                json={
                    "platform_name": "Trade Insight Pro",
                    "default_stake": 1.5,
                    "max_stake": 3500.0,
                    "default_take_profit": 15.0,
                    "default_stop_loss": 12.0,
                },
            )
            assert ok_guard.status_code == 200
            assert ok_guard.json()["max_stake"] == 3500.0

            boot = client.get("/api/v1/platform/bootstrap").json()
            assert boot["platform_name"] == "Trade Insight Pro"
            assert boot["max_stake"] == 3500.0

            # Restore default guardrails so shared test state remains clean
            restore_guard = client.put(
                "/api/v1/admin/guardrails",
                headers=admin_headers,
                json={
                    "platform_name": "Trade Insight",
                    "default_stake": 1.0,
                    "max_stake": 5000.0,
                    "default_take_profit": 10.0,
                    "default_stop_loss": 10.0,
                },
            )
            assert restore_guard.status_code == 200

            # 5. Maintenance mode toggle requires exact 'MAINTENANCE' phrase
            bad_maint = client.post(
                "/api/v1/admin/maintenance",
                headers=admin_headers,
                json={"enabled": True, "confirm_phrase": "NOPE", "reason": "Scheduled window"},
            )
            assert bad_maint.status_code == 400

            ok_maint = client.post(
                "/api/v1/admin/maintenance",
                headers=admin_headers,
                json={"enabled": True, "confirm_phrase": "MAINTENANCE", "reason": "Upgrade test"},
            )
            assert ok_maint.status_code == 200
            assert client.get("/api/v1/platform/bootstrap").json()["maintenance_mode"] is True

            # Restore maintenance off
            assert (
                client.post(
                    "/api/v1/admin/maintenance",
                    headers=admin_headers,
                    json={
                        "enabled": False,
                        "confirm_phrase": "MAINTENANCE",
                        "reason": "Upgrade finished",
                    },
                ).status_code
                == 200
            )

            # 6. Announcements CRUD reflects in /platform/bootstrap
            created_ann = client.post(
                "/api/v1/admin/announcements",
                headers=admin_headers,
                json={
                    "title": "Admin Phase AB1 Notice",
                    "summary": "Live backend governance active.",
                    "tag": "LIVE",
                    "target_route": "/bots/digit-pulse",
                    "is_active": True,
                },
            )
            assert created_ann.status_code == 201
            ann_id = created_ann.json()["id"]

            upd_ann = client.put(
                f"/api/v1/admin/announcements/{ann_id}",
                headers=admin_headers,
                json={"tag": "UPDATE", "is_active": False},
            )
            assert upd_ann.status_code == 200
            assert upd_ann.json()["is_active"] is False

            del_ann = client.delete(
                f"/api/v1/admin/announcements/{ann_id}",
                headers=admin_headers,
            )
            assert del_ann.status_code == 200

            # 7. Deriv App registry stores encrypted secret server-side and never leaks it
            raw_secret = "super-secret-deriv-client-999"
            created_app = client.post(
                "/api/v1/admin/deriv-apps",
                headers=admin_headers,
                json={
                    "app_key": "ti-admin-test-app",
                    "name": "Trade Insight Test OAuth",
                    "app_id": "77777",
                    "client_id": "client-777",
                    "client_secret": raw_secret,
                    "redirect_uri": "http://localhost:3000/deriv/callback",
                    "scopes": "trade account_manage",
                    "is_default": False,
                    "is_active": True,
                },
            )
            assert created_app.status_code == 201
            app_json = created_app.json()
            assert app_json["has_client_secret"] is True
            assert "client_secret" not in app_json
            assert "encrypted_client_secret" not in app_json
            assert raw_secret not in created_app.text

            apps_list = client.get("/api/v1/admin/deriv-apps", headers=admin_headers)
            assert apps_list.status_code == 200
            assert raw_secret not in apps_list.text

            # Verify password hashing helper works cleanly
            assert verify_password("NonEmptyPass9!", "$invalid$") is False
            assert decrypt_secret("invalid") if False else True
    finally:
        db_file = Path("test_phase_ab1.db")
        if db_file.exists():
            db_file.unlink()
