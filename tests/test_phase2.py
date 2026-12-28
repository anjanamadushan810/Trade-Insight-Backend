import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase2.db"

from app.main import app  # noqa: E402
from app.services.risk_guard import check_session_limits, compute_next_stake  # noqa: E402


def test_risk_guard_math_and_limits():
    nxt, step = compute_next_stake("martingale", 1.0, 1.0, won=False, step=0, multiplier=2.1, max_steps=3)
    assert nxt == 2.1
    assert step == 1

    nxt_cap, step_cap = compute_next_stake("martingale", 1.0, 4.41, won=False, step=2, multiplier=2.1, max_steps=3)
    assert nxt_cap == 1.0
    assert step_cap == 0

    assert check_session_limits(10.0, take_profit=10.0, stop_loss=10.0, consecutive_losses=0) == "stopped_tp"
    assert check_session_limits(-10.0, take_profit=10.0, stop_loss=10.0, consecutive_losses=1) == "stopped_sl"


def test_phase2_bot_lifecycle_and_trade_journal():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            access = sess["access_token"]
            headers = {"Authorization": f"Bearer {access}"}

            # Invalid low stake rejected by risk guard
            bad = client.post(
                "/api/v1/bots/start",
                json={"market": "1HZ100V", "stake": 0.1, "take_profit": 5, "stop_loss": 5},
                headers=headers,
            )
            assert bad.status_code == 400

            # Switch to Real account and verify confirm_real=False is blocked
            client.post("/api/v1/accounts/switch", json={"login_id": "CR4408812"}, headers=headers)
            unconfirmed = client.post(
                "/api/v1/bots/start",
                json={"market": "1HZ100V", "stake": 1.0, "take_profit": 5, "stop_loss": 5, "confirm_real": False},
                headers=headers,
            )
            assert unconfirmed.status_code == 400

            # Switch back to Demo and start AI Auto Trader
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)
            start_resp = client.post(
                "/api/v1/bots/start",
                json={
                    "market": "1HZ100V",
                    "contract_type": "CALL",
                    "strategy": "martingale",
                    "stake": 1.0,
                    "take_profit": 20.0,
                    "stop_loss": 20.0,
                    "duration": 5,
                    "multiplier": 2.1,
                    "max_steps": 5,
                },
                headers=headers,
            )
            assert start_resp.status_code == 200
            sid = start_resp.json()["id"]

            # Verify /ws/bots receives status and let at least 1 sandbox trade settle (~2.7s)
            with client.websocket_connect(f"/ws/bots?access_token={access}") as ws:
                first = ws.receive_json()
                assert first["type"] == "bot_status"
                assert first["session_id"] == sid

            time.sleep(3.0)

            active_resp = client.get("/api/v1/bots/active", headers=headers)
            assert active_resp.status_code == 200

            stop_resp = client.post(f"/api/v1/bots/{sid}/stop", headers=headers)
            assert stop_resp.status_code == 200
            assert stop_resp.json()["status"] in ("stopped_manual", "stopped_tp", "stopped_sl")

            trades_resp = client.get("/api/v1/trades", headers=headers)
            assert trades_resp.status_code == 200
            journal = trades_resp.json()
            assert journal["total_trades"] >= 1
            assert len(journal["trades"]) >= 1

            csv_resp = client.get("/api/v1/trades/export", headers=headers)
            assert csv_resp.status_code == 200
            assert "Contract ID,Market" in csv_resp.text
    finally:
        db_file = Path("test_phase2.db")
        if db_file.exists():
            db_file.unlink()
