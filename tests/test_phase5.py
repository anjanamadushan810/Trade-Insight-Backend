import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase5.db"

from app.main import app  # noqa: E402


def test_phase5_cloud_pilot_copy_trading_signals_and_store():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}

            # 1. Server-side Cloud Mode Start -> Pause -> Resume -> Stop (using active bot slug)
            cp = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "mode": "cloud_pilot",
                    "market": "1HZ100V",
                    "contract_type": "CALL",
                    "strategy": "martingale",
                    "stake": 1.0,
                    "take_profit": 25.0,
                    "stop_loss": 25.0,
                    "duration": 5,
                },
                headers=headers,
            )
            assert cp.status_code == 200
            sid = cp.json()["id"]
            assert cp.json()["mode"] == "cloud_pilot"

            paused = client.post(f"/api/v1/bots/{sid}/pause", headers=headers)
            assert paused.status_code == 200
            assert paused.json()["status"] == "paused"

            resumed = client.post(f"/api/v1/bots/{sid}/resume", headers=headers)
            assert resumed.status_code == 200
            assert resumed.json()["status"] == "running"

            stopped = client.post(f"/api/v1/bots/{sid}/stop", headers=headers)
            assert stopped.status_code == 200

            # 2. Copy Trading Leaderboard & Subscriptions
            strats = client.get("/api/v1/copy-trading/strategies").json()
            assert len(strats) == 4
            assert len(strats[0]["sparkline"]) >= 5

            sub = client.post(
                "/api/v1/copy-trading/subscribe",
                json={
                    "strategy_id": strats[0]["id"],
                    "stake_override": 1.5,
                    "take_profit": 20.0,
                    "stop_loss": 15.0,
                },
                headers=headers,
            )
            assert sub.status_code == 200
            sub_id = sub.json()["id"]
            assert sub.json()["status"] == "active"

            toggled = client.post(f"/api/v1/copy-trading/subscriptions/{sub_id}/toggle", headers=headers)
            assert toggled.status_code == 200
            assert toggled.json()["status"] == "paused"

            assert len(client.get("/api/v1/copy-trading/subscriptions", headers=headers).json()) == 1
            assert client.delete(f"/api/v1/copy-trading/subscriptions/{sub_id}", headers=headers).status_code == 200

            # 3. AI Signals & Bot Store Presets
            sigs = client.get("/api/v1/signals/live")
            assert sigs.status_code == 200
            assert len(sigs.json()) >= 4

            presets = client.get("/api/v1/store/presets")
            assert presets.status_code == 200
            assert len(presets.json()) >= 4
    finally:
        db_file = Path("test_phase5.db")
        if db_file.exists():
            db_file.unlink()
