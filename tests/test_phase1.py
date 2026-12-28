import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase1.db"

from app.main import app  # noqa: E402


def test_phase1_oauth_accounts_and_tier_b_websockets():
    try:
        with TestClient(app) as client:
            # 1. OAuth client config endpoint (no hardcoded client_id in frontend)
            oauth_cfg = client.get("/api/v1/deriv/oauth/client")
            assert oauth_cfg.status_code == 200
            assert oauth_cfg.json()["configured"] is False
            assert oauth_cfg.json()["authorize_url"].startswith("https://auth.deriv.com")

            apps_resp = client.get("/api/v1/deriv/apps")
            assert apps_resp.status_code == 200
            assert isinstance(apps_resp.json(), list)

            # 2. Dev sandbox session (simulates post-exchange JWT session)
            sess_resp = client.post("/api/v1/deriv/oauth/demo-session")
            assert sess_resp.status_code == 200
            sess = sess_resp.json()
            access = sess["access_token"]
            refresh = sess["refresh_token"]
            assert sess["user"]["active_account"]["login_id"] == "VRTC9001245"
            assert len(sess["user"]["accounts"]) == 2

            # 3. Auth /me and /refresh
            me_resp = client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {access}"}
            )
            assert me_resp.status_code == 200
            assert me_resp.json()["deriv_user_id"] == "SANDBOX_TRADER_01"

            ref_resp = client.post("/api/v1/auth/refresh", json={"refresh_token": refresh})
            assert ref_resp.status_code == 200
            access = ref_resp.json()["access_token"]

            # 4. Switch Demo -> Real account
            sw_resp = client.post(
                "/api/v1/accounts/switch",
                json={"login_id": "CR4408812"},
                headers={"Authorization": f"Bearer {access}"},
            )
            assert sw_resp.status_code == 200
            assert sw_resp.json()["active_account"]["login_id"] == "CR4408812"
            assert sw_resp.json()["active_account"]["account_type"] == "real"

            # 5. Tier-B WebSocket rejects invalid token
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect("/ws/positions?access_token=bad-token"):
                    pass
            assert exc_info.value.code == 4401

            # 6. Tier-B /ws/positions snapshot & ping/pong
            with client.websocket_connect(f"/ws/positions?access_token={access}") as ws:
                snap = ws.receive_json()
                assert snap["type"] == "account_snapshot"
                assert snap["login_id"] == "CR4408812"
                assert snap["account_type"] == "real"
                ws.send_json({"type": "ping"})
                pong = ws.receive_json()
                assert pong["type"] == "pong"

            # 7. Tier-B /ws/console
            with client.websocket_connect(f"/ws/console?access_token={access}") as ws:
                log_msg = ws.receive_json()
                assert log_msg["type"] == "console_log"

            # 8. Tier-B /ws/proposal
            with client.websocket_connect(f"/ws/proposal?access_token={access}") as ws:
                ws.send_json(
                    {
                        "type": "quote",
                        "symbol": "1HZ100V",
                        "contract_type": "CALL",
                        "amount": 2.0,
                        "duration": 5,
                        "duration_unit": "t",
                    }
                )
                prop = ws.receive_json()
                assert prop["type"] == "proposal"
                assert prop["ask_price"] == 2.0
    finally:
        db_file = Path("test_phase1.db")
        if db_file.exists():
            db_file.unlink()
