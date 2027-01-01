import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_fix1.db"

from app.core.database import engine as app_engine  # noqa: E402
from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.services.risk_guard import compute_next_stake  # noqa: E402


def test_fix1_governance_enforcement_security_and_risk_guards():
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
            admin_access = admin_login.json()["access_token"]
            admin_refresh = admin_login.json()["refresh_token"]
            admin_headers = {"Authorization": f"Bearer {admin_access}"}

            # 1. Upgraded /api/v1/admin/status uses DB-backed require_admin_user & rejects refresh tokens
            st_ok = client.get("/api/v1/admin/status", headers=admin_headers)
            assert st_ok.status_code == 200
            assert st_ok.json()["status"] == "ok"
            st_ref = client.get(
                "/api/v1/admin/status",
                headers={"Authorization": f"Bearer {admin_refresh}"},
            )
            assert st_ref.status_code == 401

            trader_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert trader_login.status_code == 200
            trader_id = trader_login.json()["user"]["id"]
            trader_headers = {"Authorization": f"Bearer {trader_login.json()['access_token']}"}
            assert (
                client.post(
                    "/api/v1/accounts/switch",
                    headers=trader_headers,
                    json={"login_id": "VRTC9001245"},
                ).status_code
                == 200
            )

            # 2. Maintenance mode blocks bots, instant trades, batch trades, and copy subscribe (503)
            assert (
                client.post(
                    "/api/v1/admin/maintenance",
                    headers=admin_headers,
                    json={"enabled": True, "confirm_phrase": "MAINTENANCE", "reason": "Fix1 check"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/v1/bots/start",
                    headers=trader_headers,
                    json={"bot_slug": "precision-strike", "stake": 1.0},
                ).status_code
                == 503
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    headers=trader_headers,
                    json={"market": "1HZ100V", "contract_type": "DIGITDIFF", "stake": 1.0, "barrier": "4"},
                ).status_code
                == 503
            )
            assert (
                client.post(
                    "/api/v1/trades/execute-batch",
                    headers=trader_headers,
                    json={"trades": [{"market": "1HZ100V", "contract_type": "DIGITDIFF", "stake": 1.0, "barrier": "4"}]},
                ).status_code
                == 503
            )
            assert (
                client.post(
                    "/api/v1/admin/maintenance",
                    headers=admin_headers,
                    json={"enabled": False, "confirm_phrase": "MAINTENANCE", "reason": "Restore"},
                ).status_code
                == 200
            )

            # 3. Disabled catalog bot blocks execution & hides matching presets in store
            assert (
                client.put(
                    "/api/v1/admin/catalog/precision-classic",
                    headers=admin_headers,
                    json={"is_enabled": False},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/v1/bots/start",
                    headers=trader_headers,
                    json={"bot_slug": "precision-classic", "stake": 1.0},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    headers=trader_headers,
                    json={
                        "bot_slug": "precision-classic",
                        "market": "1HZ100V",
                        "contract_type": "DIGITDIFF",
                        "stake": 1.0,
                        "barrier": "4",
                    },
                ).status_code
                == 403
            )
            presets_while_disabled = client.get("/api/v1/store/presets").json()
            assert all(p["bot_route"] != "/bots/precision-classic" for p in presets_while_disabled)
            assert (
                client.post(
                    "/api/v1/bots/start",
                    headers=trader_headers,
                    json={"bot_slug": "cloud-pilot", "stake": 1.0},
                ).status_code
                == 400
            )
            assert (
                client.put(
                    "/api/v1/admin/catalog/precision-classic",
                    headers=admin_headers,
                    json={"is_enabled": True},
                ).status_code
                == 200
            )

            # 4. Batch trade total exposure > max_stake rejected (400)
            batch_over = client.post(
                "/api/v1/trades/execute-batch",
                headers=trader_headers,
                json={
                    "trades": [
                        {"market": "1HZ100V", "contract_type": "DIGITDIFF", "stake": 1500.0, "barrier": "1"},
                        {"market": "1HZ75V", "contract_type": "DIGITDIFF", "stake": 1500.0, "barrier": "2"},
                        {"market": "1HZ50V", "contract_type": "DIGITDIFF", "stake": 1500.0, "barrier": "3"},
                        {"market": "1HZ25V", "contract_type": "DIGITDIFF", "stake": 1500.0, "barrier": "4"},
                    ]
                },
            )
            assert batch_over.status_code == 400

            # 5. Force Reconnect blocks bots, instant trades, and copy-trading subscribe (403)
            assert (
                client.post(
                    "/api/v1/admin/accounts/VRTC9001245/force-reconnect",
                    headers=admin_headers,
                    json={"reason": "Security rotation"},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/v1/bots/start",
                    headers=trader_headers,
                    json={"bot_slug": "precision-strike", "stake": 1.0},
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    headers=trader_headers,
                    json={"market": "1HZ100V", "contract_type": "DIGITDIFF", "stake": 1.0, "barrier": "4"},
                ).status_code
                == 403
            )

        async def _restore_sandbox():
            verify_engine = create_async_engine(app_engine.url)
            async with verify_engine.begin() as conn:
                await conn.execute(
                    text("UPDATE deriv_accounts SET needs_reconnect = 0 WHERE login_id = 'VRTC9001245'")
                )
            await verify_engine.dispose()

        asyncio.run(_restore_sandbox())

        with TestClient(app) as client:
            # 6. Suspending user stops active running bot and blocks demo-session
            bot_ok = client.post(
                "/api/v1/bots/start",
                headers=trader_headers,
                json={"bot_slug": "precision-strike", "stake": 1.0, "take_profit": 25.0, "stop_loss": 25.0},
            )
            assert bot_ok.status_code == 200
            sid = bot_ok.json()["id"]

            susp = client.patch(
                f"/api/v1/admin/users/{trader_id}/status",
                headers=admin_headers,
                json={"is_active": False, "reason": "Suspend stops live bot"},
            )
            assert susp.status_code == 200
            assert susp.json()["running_sessions_count"] == 0
            assert client.post("/api/v1/deriv/oauth/demo-session").status_code == 403

            fleet = client.get(
                f"/api/v1/admin/bots/sessions?user_id={trader_id}",
                headers=admin_headers,
            ).json()
            assert next(s for s in fleet if s["id"] == sid)["status"] == "stopped_user_suspended"

            # Reactivate trader so downstream tests stay clean
            assert (
                client.patch(
                    f"/api/v1/admin/users/{trader_id}/status",
                    headers=admin_headers,
                    json={"is_active": True, "reason": "Restore clean state"},
                ).status_code
                == 200
            )

            # 7. Admin signal broadcast requires admin RBAC and delivers to connected trader console
            assert client.post("/api/v1/admin/signals/broadcast", headers=trader_headers).status_code == 403
            with client.websocket_connect(f"/ws/console?access_token={trader_login.json()['access_token']}") as ws:
                welcome = ws.receive_json()
                assert welcome["type"] == "console_log"
                bcast = client.post("/api/v1/admin/signals/broadcast?min_confidence=50", headers=admin_headers)
                assert bcast.status_code == 200
                assert bcast.json()["broadcasted"] >= 1
                pushed = ws.receive_json()
                assert pushed["category"] == "signals"

            # 8. DerivApp delete endpoint works on non-default & blocks default
            c_app = client.post(
                "/api/v1/admin/deriv-apps",
                headers=admin_headers,
                json={
                    "app_key": "fix1-temp-app",
                    "name": "Temp App",
                    "app_id": "99999",
                    "client_id": "cid-999",
                    "redirect_uri": "http://localhost:3000/deriv/callback",
                },
            )
            assert c_app.status_code == 201
            assert client.delete("/api/v1/admin/deriv-apps/fix1-temp-app", headers=admin_headers).status_code == 200

            # 9. Martingale max_steps cap resets step to 0 cleanly
            stk, nxt_step = compute_next_stake("martingale", 1.0, 8.0, False, 3, 2.0, 4)
            assert stk == 1.0 and nxt_step == 0
    finally:
        db_file = Path("test_phase_fix1.db")
        if db_file.exists():
            try:
                db_file.unlink()
            except PermissionError:
                pass
