import json
import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_ab4.db"

from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402


def test_ab4_fleet_kill_switch_surveillance_and_audit_logs():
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
            admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

            trader_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert trader_login.status_code == 200
            trader_id = trader_login.json()["user"]["id"]
            trader_headers = {"Authorization": f"Bearer {trader_login.json()['access_token']}"}

            # Ensure trader active account is sandbox demo VRTC9001245
            assert (
                client.post(
                    "/api/v1/accounts/switch",
                    headers=trader_headers,
                    json={"login_id": "VRTC9001245"},
                ).status_code
                == 200
            )

            # 1. Start two concurrent bots for trader
            b1 = client.post(
                "/api/v1/bots/start",
                headers=trader_headers,
                json={
                    "bot_slug": "precision-strike",
                    "mode": "cloud_pilot",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "strategy": "martingale",
                    "stake": 2.0,
                    "take_profit": 40.0,
                    "stop_loss": 30.0,
                    "duration": 5,
                    "barrier": "4",
                },
            )
            assert b1.status_code == 200
            sid1 = b1.json()["id"]

            b2 = client.post(
                "/api/v1/bots/start",
                headers=trader_headers,
                json={
                    "bot_slug": "growth-engine",
                    "mode": "server",
                    "market": "1HZ75V",
                    "contract_type": "ACCU",
                    "strategy": "fixed",
                    "stake": 3.0,
                    "take_profit": 50.0,
                    "stop_loss": 25.0,
                    "duration": 5,
                    "growth_rate": 0.02,
                },
            )
            assert b2.status_code == 200
            sid2 = b2.json()["id"]

            # 2. RBAC: normal user blocked from all AB4 routes
            assert client.get("/api/v1/admin/bots/sessions", headers=trader_headers).status_code == 403
            assert client.post(f"/api/v1/admin/bots/{sid1}/pause", headers=trader_headers).status_code == 403
            assert (
                client.post(
                    "/api/v1/admin/bots/kill-switch",
                    headers=trader_headers,
                    json={"confirm_phrase": "KILLSWITCH", "reason": "Unauthorized"},
                ).status_code
                == 403
            )
            assert client.get("/api/v1/admin/trades", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/trades/export", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/audit-logs", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/audit-logs/export", headers=trader_headers).status_code == 403

            # 3. Cross-user fleet listing & filters
            fleet = client.get(
                f"/api/v1/admin/bots/sessions?user_id={trader_id}",
                headers=admin_headers,
            )
            assert fleet.status_code == 200
            fleet_ids = {s["id"] for s in fleet.json()}
            assert sid1 in fleet_ids and sid2 in fleet_ids

            # 4. Admin pause -> resume -> stop on sid1
            p1 = client.post(
                f"/api/v1/admin/bots/{sid1}/pause",
                headers=admin_headers,
                json={"reason": "Volatility spike inspection"},
            )
            assert p1.status_code == 200
            assert p1.json()["status"] == "paused"

            r1 = client.post(
                f"/api/v1/admin/bots/{sid1}/resume",
                headers=admin_headers,
                json={"reason": "Inspection clear"},
            )
            assert r1.status_code == 200
            assert r1.json()["status"] == "running"

            st1 = client.post(
                f"/api/v1/admin/bots/{sid1}/stop",
                headers=admin_headers,
                json={"reason": "Admin halt single bot"},
            )
            assert st1.status_code == 200
            assert st1.json()["status"] == "stopped_admin"

            # 5. Global Kill-Switch stops remaining running bot (sid2)
            bad_ks = client.post(
                "/api/v1/admin/bots/kill-switch",
                headers=admin_headers,
                json={"confirm_phrase": "WRONG", "reason": "Test reject"},
            )
            assert bad_ks.status_code == 400

            ok_ks = client.post(
                "/api/v1/admin/bots/kill-switch",
                headers=admin_headers,
                json={"confirm_phrase": "KILLSWITCH", "reason": "Emergency market halt test"},
            )
            assert ok_ks.status_code == 200
            assert ok_ks.json()["status"] == "executed"
            assert ok_ks.json()["stopped_count"] >= 1

            fleet_after = client.get(
                f"/api/v1/admin/bots/sessions?bot_slug=growth-engine&user_id={trader_id}",
                headers=admin_headers,
            ).json()
            s2_row = next(s for s in fleet_after if s["id"] == sid2)
            assert s2_row["status"] == "stopped_admin_killswitch"

            # 6. Trade surveillance & high-risk flagging + CSV export
            t_low = client.post(
                "/api/v1/trades/execute",
                headers=trader_headers,
                json={
                    "bot_slug": "digit-pad",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 5.0,
                    "duration": 1,
                    "duration_unit": "t",
                    "barrier": "3",
                },
            )
            assert t_low.status_code == 200

            t_high = client.post(
                "/api/v1/trades/execute",
                headers=trader_headers,
                json={
                    "bot_slug": "precision-strike",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 1200.0,
                    "duration": 1,
                    "duration_unit": "t",
                    "barrier": "8",
                },
            )
            assert t_high.status_code == 200

            all_trades = client.get("/api/v1/admin/trades", headers=admin_headers)
            assert all_trades.status_code == 200
            assert all_trades.json()["total"] >= 2
            assert all_trades.json()["flagged_count"] >= 1

            risky = client.get(
                "/api/v1/admin/trades?high_risk_only=true&min_stake=1000",
                headers=admin_headers,
            )
            assert risky.status_code == 200
            assert len(risky.json()["items"]) >= 1
            assert all(t["high_risk_flag"] is True for t in risky.json()["items"])

            trades_csv = client.get(
                "/api/v1/admin/trades/export?high_risk_only=true",
                headers=admin_headers,
            )
            assert trades_csv.status_code == 200
            assert "text/csv" in trades_csv.headers["content-type"]
            assert "Risk Alert" in trades_csv.text
            assert "1200.00" in trades_csv.text

            # 7. Compliance Audit Logs + CSV/JSON exports
            audits = client.get("/api/v1/admin/audit-logs?category=admin", headers=admin_headers)
            assert audits.status_code == 200
            audit_actions = {a["action"] for a in audits.json()["items"]}
            for expected in (
                "admin_pause_bot",
                "admin_resume_bot",
                "admin_stop_bot",
                "admin_bot_kill_switch",
                "admin_export_trades",
            ):
                assert expected in audit_actions

            audit_csv = client.get(
                "/api/v1/admin/audit-logs/export?format=csv&category=admin",
                headers=admin_headers,
            )
            assert audit_csv.status_code == 200
            assert "text/csv" in audit_csv.headers["content-type"]
            assert "admin_bot_kill_switch" in audit_csv.text

            audit_json = client.get(
                "/api/v1/admin/audit-logs/export?format=json&category=admin",
                headers=admin_headers,
            )
            assert audit_json.status_code == 200
            parsed_json = json.loads(audit_json.text)
            assert isinstance(parsed_json, list) and len(parsed_json) >= 5
    finally:
        db_file = Path("test_phase_ab4.db")
        if db_file.exists():
            try:
                db_file.unlink()
            except PermissionError:
                pass
