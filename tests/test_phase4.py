import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase4.db"

from app.main import app  # noqa: E402


def test_phase4_batch_execution_and_accumulator():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}

            # 1. Multi-Market Strike / Matrix Grid batch execution (4 markets)
            batch = client.post(
                "/api/v1/trades/execute-batch",
                json={
                    "trades": [
                        {"market": "1HZ100V", "contract_type": "DIGITOVER", "stake": 1.0, "duration": 1, "barrier": "3"},
                        {"market": "1HZ75V", "contract_type": "DIGITOVER", "stake": 1.0, "duration": 1, "barrier": "3"},
                        {"market": "R_100", "contract_type": "DIGITDIFF", "stake": 1.0, "duration": 1, "barrier": "4"},
                        {"market": "R_50", "contract_type": "DIGITDIFF", "stake": 1.0, "duration": 1, "barrier": "4"},
                    ]
                },
                headers=headers,
            )
            assert batch.status_code == 200
            bdata = batch.json()
            assert bdata["total"] == 4
            assert len(bdata["trades"]) == 4

            # 2. Single Accumulator (Growth Engine) trade
            accu = client.post(
                "/api/v1/trades/execute",
                json={"market": "1HZ100V", "contract_type": "ACCU", "stake": 2.0, "growth_rate": 0.03},
                headers=headers,
            )
            assert accu.status_code == 200
            assert accu.json()["contract_type"] == "ACCU"

            # 3. Strategy Vault bot start & stop
            vault_start = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "strategy-vault",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "strategy": "fixed",
                    "stake": 1.0,
                    "take_profit": 10.0,
                    "stop_loss": 10.0,
                    "duration": 1,
                    "barrier": "4",
                },
                headers=headers,
            )
            assert vault_start.status_code == 200
            sid = vault_start.json()["id"]
            assert client.post(f"/api/v1/bots/{sid}/stop", headers=headers).status_code == 200
    finally:
        db_file = Path("test_phase4.db")
        if db_file.exists():
            db_file.unlink()
