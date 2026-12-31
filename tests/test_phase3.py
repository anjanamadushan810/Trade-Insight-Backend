import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase3.db"

from app.main import app  # noqa: E402


def test_phase3_instant_digit_execution_and_digit_pro_bot():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}

            # Missing barrier for DIGITDIFF must fail with 400
            bad_barrier = client.post(
                "/api/v1/trades/execute",
                json={"market": "1HZ100V", "contract_type": "DIGITDIFF", "stake": 1.0, "duration": 1},
                headers=headers,
            )
            assert bad_barrier.status_code == 400

            # Valid instant DIGITDIFF trade
            ok_trade = client.post(
                "/api/v1/trades/execute",
                json={
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 2.0,
                    "duration": 1,
                    "barrier": "4",
                },
                headers=headers,
            )
            assert ok_trade.status_code == 200
            trade_data = ok_trade.json()
            assert trade_data["contract_type"] == "DIGITDIFF"
            assert trade_data["buy_price"] == 2.0
            assert trade_data["status"] in ("won", "lost")

            # Valid instant CALL trade from Tick Radar
            call_trade = client.post(
                "/api/v1/trades/execute",
                json={"market": "1HZ100V", "contract_type": "CALL", "stake": 1.0, "duration": 5},
                headers=headers,
            )
            assert call_trade.status_code == 200

            # Journal reflects both trades
            journal = client.get("/api/v1/trades", headers=headers).json()
            assert journal["total_trades"] >= 2

            # Precision Strike automated DIGITMATCH session
            bot_start = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "market": "1HZ100V",
                    "contract_type": "DIGITMATCH",
                    "strategy": "fixed",
                    "stake": 1.0,
                    "take_profit": 20.0,
                    "stop_loss": 10.0,
                    "duration": 1,
                    "barrier": "7",
                },
                headers=headers,
            )
            assert bot_start.status_code == 200
            sid = bot_start.json()["id"]

            stop_resp = client.post(f"/api/v1/bots/{sid}/stop", headers=headers)
            assert stop_resp.status_code == 200
    finally:
        db_file = Path("test_phase3.db")
        if db_file.exists():
            db_file.unlink()
