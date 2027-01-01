import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_ab3.db"

from app.core.database import engine as app_engine  # noqa: E402
from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402


def test_ab3_users_360_moderation_and_account_controls():
    try:
        rate_limiter.reset()
        with TestClient(app) as client:
            admin_login = client.post(
                "/api/v1/admin/auth/login",
                json={
                    "email": "admin@tradeinsight.local",
                    "password": "Admin@TradeInsight2027",
                },
            )
            assert admin_login.status_code == 200
            admin_id = admin_login.json()["user"]["id"]
            admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

            trader_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert trader_login.status_code == 200
            trader_id = trader_login.json()["user"]["id"]
            trader_deriv_id = trader_login.json()["user"]["deriv_user_id"]
            trader_headers = {"Authorization": f"Bearer {trader_login.json()['access_token']}"}

            # Generate a trader instant trade so 360 inspector has trade + audit records
            tr_resp = client.post(
                "/api/v1/trades/execute",
                headers=trader_headers,
                json={
                    "bot_slug": "digit-pad",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 1.0,
                    "duration": 1,
                    "duration_unit": "t",
                    "barrier": "4",
                },
            )
            assert tr_resp.status_code == 200

            # 1. RBAC: normal user blocked from all AB3 routes
            assert client.get("/api/v1/admin/users", headers=trader_headers).status_code == 403
            assert (
                client.get(f"/api/v1/admin/users/{trader_id}", headers=trader_headers).status_code
                == 403
            )
            assert (
                client.patch(
                    f"/api/v1/admin/users/{trader_id}/status",
                    headers=trader_headers,
                    json={"is_active": False, "reason": "Unauthorized attempt"},
                ).status_code
                == 403
            )
            assert (
                client.patch(
                    f"/api/v1/admin/users/{trader_id}/role",
                    headers=trader_headers,
                    json={"role": "admin", "reason": "Self promote attempt"},
                ).status_code
                == 403
            )

            # 2. Directory search + filters + secret hygiene
            all_users = client.get("/api/v1/admin/users?limit=20&offset=0", headers=admin_headers)
            assert all_users.status_code == 200
            assert all_users.json()["total"] >= 2
            assert "encrypted_oauth_token" not in all_users.text
            assert "password_hash" not in all_users.text

            by_login = client.get(
                "/api/v1/admin/users?search=VRTC9001245&account_type=demo",
                headers=admin_headers,
            )
            assert by_login.status_code == 200
            items = by_login.json()["items"]
            assert len(items) >= 1
            trader_row = next(u for u in items if u["id"] == trader_id)
            assert trader_row["active_account"]["masked_login_id"].startswith("VRTC")
            assert "••••" in trader_row["active_account"]["masked_login_id"]

            by_deriv = client.get(
                f"/api/v1/admin/users?search={trader_deriv_id}",
                headers=admin_headers,
            )
            assert by_deriv.status_code == 200
            assert any(u["id"] == trader_id for u in by_deriv.json()["items"])

            only_admins = client.get("/api/v1/admin/users?role=admin", headers=admin_headers)
            assert only_admins.status_code == 200
            assert all(u["role"] == "admin" for u in only_admins.json()["items"])

            # 3. 360° User Inspector
            u360 = client.get(f"/api/v1/admin/users/{trader_id}", headers=admin_headers)
            assert u360.status_code == 200
            u360_json = u360.json()
            assert u360_json["user"]["id"] == trader_id
            assert len(u360_json["accounts"]) >= 2
            assert len(u360_json["trades"]) >= 1
            assert len(u360_json["audit_logs"]) >= 1
            assert "encrypted_oauth_token" not in u360.text

            # 4. Self-suspension & self-demotion safeguards
            self_suspend = client.patch(
                f"/api/v1/admin/users/{admin_id}/status",
                headers=admin_headers,
                json={"is_active": False, "reason": "Attempt self lockout"},
            )
            assert self_suspend.status_code == 400

            self_demote = client.patch(
                f"/api/v1/admin/users/{admin_id}/role",
                headers=admin_headers,
                json={"role": "user", "reason": "Attempt self demote"},
            )
            assert self_demote.status_code == 400

            # 5. Suspend & reactivate trader; confirm JWT rejected while suspended
            bad_reason = client.patch(
                f"/api/v1/admin/users/{trader_id}/status",
                headers=admin_headers,
                json={"is_active": False, "reason": "no"},
            )
            assert bad_reason.status_code == 422

            susp = client.patch(
                f"/api/v1/admin/users/{trader_id}/status",
                headers=admin_headers,
                json={"is_active": False, "reason": "Manual compliance suspension check"},
            )
            assert susp.status_code == 200
            assert susp.json()["is_active"] is False
            assert client.get("/api/v1/auth/me", headers=trader_headers).status_code == 401

            react = client.patch(
                f"/api/v1/admin/users/{trader_id}/status",
                headers=admin_headers,
                json={"is_active": True, "reason": "Compliance review cleared"},
            )
            assert react.status_code == 200
            assert react.json()["is_active"] is True
            assert client.get("/api/v1/auth/me", headers=trader_headers).status_code == 200

            # 6. Role promote -> re-issue session -> verify DB-backed admin access -> demote -> confirm old admin JWT revoked
            prom = client.patch(
                f"/api/v1/admin/users/{trader_id}/role",
                headers=admin_headers,
                json={"role": "admin", "reason": "Temporary ops elevation"},
            )
            assert prom.status_code == 200
            assert prom.json()["role"] == "admin"

            elevated_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert elevated_login.status_code == 200
            elevated_headers = {"Authorization": f"Bearer {elevated_login.json()['access_token']}"}
            assert client.get("/api/v1/admin/overview", headers=elevated_headers).status_code == 200

            dem = client.patch(
                f"/api/v1/admin/users/{trader_id}/role",
                headers=admin_headers,
                json={"role": "user", "reason": "Restore standard trader role"},
            )
            assert dem.status_code == 200
            assert dem.json()["role"] == "user"
            assert client.get("/api/v1/admin/overview", headers=elevated_headers).status_code == 403

            # 7. Force-reconnect & sandbox balance moderation (real account must 400)
            reconn = client.post(
                "/api/v1/admin/accounts/VRTC9001245/force-reconnect",
                headers=admin_headers,
                json={"reason": "Token rotation audit"},
            )
            assert reconn.status_code == 200
            assert reconn.json()["needs_reconnect"] is True

            real_reject = client.patch(
                "/api/v1/admin/accounts/CR4408812/sandbox-balance",
                headers=admin_headers,
                json={"sandbox_balance": 5000.0, "reason": "Should fail on real"},
            )
            assert real_reject.status_code == 400

            over_cap = client.patch(
                "/api/v1/admin/accounts/VRTC9001245/sandbox-balance",
                headers=admin_headers,
                json={"sandbox_balance": 200000.0},
            )
            assert over_cap.status_code == 422

            demo_bal = client.patch(
                "/api/v1/admin/accounts/VRTC9001245/sandbox-balance",
                headers=admin_headers,
                json={"sandbox_balance": 12500.5, "reason": "QA sandbox top-up"},
            )
            assert demo_bal.status_code == 200
            assert demo_bal.json()["sandbox_balance"] == 12500.5

        async def _verify_ab3_audit():
            verify_engine = create_async_engine(app_engine.url)
            async with verify_engine.begin() as conn:
                actions = (
                    await conn.execute(text("SELECT action FROM audit_logs ORDER BY id ASC"))
                ).scalars().all()
                for expected in (
                    "admin_suspend_user",
                    "admin_reactivate_user",
                    "admin_change_user_role",
                    "admin_force_reconnect_account",
                    "admin_set_sandbox_balance",
                ):
                    assert expected in actions

                # Restore shared sandbox account flags so downstream E2E tests stay clean
                await conn.execute(
                    text(
                        "UPDATE deriv_accounts SET needs_reconnect = 0, sandbox_balance = 10000.0 "
                        "WHERE login_id = 'VRTC9001245'"
                    )
                )
            await verify_engine.dispose()

        asyncio.run(_verify_ab3_audit())
    finally:
        db_file = Path("test_phase_ab3.db")
        if db_file.exists():
            try:
                db_file.unlink()
            except PermissionError:
                pass
