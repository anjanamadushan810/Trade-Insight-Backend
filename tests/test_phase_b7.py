import asyncio
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b7.db"

from app.api.v1 import deriv_oauth  # noqa: E402
from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402
from app.services.redis_bridge import redis_bridge  # noqa: E402
from app.ws.connection_manager import UserConnectionManager  # noqa: E402


def test_b7_oauth_pkce_state_anti_replay_and_prod_lock(monkeypatch):
    try:
        rate_limiter.reset()
        with TestClient(app) as client:
            # 1. Server-issued signed PKCE state
            st_resp = client.get("/api/v1/deriv/oauth/state")
            assert st_resp.status_code == 200
            signed_state = st_resp.json()["state"]
            assert len(signed_state.split(".")) == 3

            # 2. Tampered signature rejected
            tampered_state = signed_state[:-4] + "0000"
            with pytest.raises(HTTPException) as exc1:
                deriv_oauth.verify_and_consume_oauth_once(tampered_state, "auth-code-1")
            assert exc1.value.status_code == 400

            # 3. Valid single-use consumption succeeds once, replay fails cleanly
            deriv_oauth.verify_and_consume_oauth_once(signed_state, "auth-code-unique-1")
            with pytest.raises(HTTPException) as exc2:
                deriv_oauth.verify_and_consume_oauth_once(signed_state, "auth-code-unique-2")
            assert exc2.value.status_code == 400
            with pytest.raises(HTTPException) as exc3:
                fresh_state = deriv_oauth.issue_signed_oauth_state()
                deriv_oauth.verify_and_consume_oauth_once(fresh_state, "auth-code-unique-1")
            assert exc3.value.status_code == 400

            # 4. Untrusted redirect_uri rejected before exchange
            monkeypatch.setattr(deriv_oauth.settings, "DERIV_OAUTH_CLIENT_ID", "99999")
            bad_redir = client.post(
                "/api/v1/deriv/oauth/exchange",
                json={
                    "code": "code-abc-123",
                    "code_verifier": "v" * 40,
                    "state": deriv_oauth.issue_signed_oauth_state(),
                    "redirect_uri": "https://evil-phisher.example.com/callback",
                },
            )
            assert bad_redir.status_code == 400
            assert "redirect_uri" in bad_redir.json()["detail"].lower()

            # 5. Sandbox demo-session blocked outside development
            monkeypatch.setattr(deriv_oauth.settings, "ENVIRONMENT", "production")
            prod_block = client.post("/api/v1/deriv/oauth/demo-session")
            assert prod_block.status_code == 403
            monkeypatch.setattr(deriv_oauth.settings, "ENVIRONMENT", "development")

            # 6. Rate limiting returns 429 with Retry-After after burst
            rate_limiter.reset("ip:oauth_state")
            statuses = [client.get("/api/v1/deriv/oauth/state").status_code for _ in range(30)]
            assert all(s == 200 for s in statuses)
            blocked = client.get("/api/v1/deriv/oauth/state")
            assert blocked.status_code == 429
            assert blocked.headers.get("Retry-After") is not None
            rate_limiter.reset()
    finally:
        for leftover in (Path("test_phase_b7.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass


def test_b7_ws_manager_redis_bridge_hook_and_full_e2e_flow(monkeypatch):
    # Verify optional Redis bridge hook calls publish_user_event when active
    published = []

    async def fake_publish(channel: str, user_id: int, payload: dict) -> bool:
        published.append((channel, user_id, payload))
        return True

    monkeypatch.setattr(redis_bridge, "active", True)
    monkeypatch.setattr(redis_bridge, "publish_user_event", fake_publish)
    mgr = UserConnectionManager()
    asyncio.run(mgr.send_user_event("bots", 42, {"type": "bot_status", "status": "running"}))
    assert len(published) == 1 and published[0][1] == 42
    monkeypatch.setattr(redis_bridge, "active", False)

    try:
        rate_limiter.reset()
        with TestClient(app) as client:
            boot = client.get("/api/v1/platform/bootstrap").json()
            assert len(boot["tools"]) == 9 and boot["max_stake"] == 5000.0
            presets = client.get("/api/v1/store/presets").json()
            assert len(presets) >= 5

            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)

            # Single Jump Index trade + Straddle batch
            t1 = client.post(
                "/api/v1/trades/execute",
                json={
                    "bot_slug": "strategy-vault",
                    "market": "JD50",
                    "contract_type": "DIGITDIFF",
                    "stake": 1.0,
                    "barrier": "4",
                },
                headers=headers,
            )
            assert t1.status_code == 200

            b1 = client.post(
                "/api/v1/trades/execute-batch",
                json={
                    "bot_slug": "twin-execution",
                    "trades": [
                        {"market": "1HZ100V", "contract_type": "CALL", "stake": 1.5, "duration": 5, "barrier": "+0.25"},
                        {"market": "1HZ100V", "contract_type": "PUT", "stake": 1.5, "duration": 5, "barrier": "-0.25"},
                    ],
                },
                headers=headers,
            )
            assert b1.status_code == 200 and b1.json()["total"] == 2

            # Concurrent bots + active-all + summary + CSV export + stop
            s1 = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 1.0,
                    "take_profit": 20.0,
                    "stop_loss": 20.0,
                    "barrier": "5",
                    "multiplier": 11.42,
                    "max_steps": 4,
                },
                headers=headers,
            ).json()["id"]
            s2 = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "growth-engine",
                    "market": "1HZ75V",
                    "contract_type": "ACCU",
                    "stake": 2.0,
                    "take_profit": 20.0,
                    "stop_loss": 20.0,
                    "growth_rate": 0.03,
                },
                headers=headers,
            ).json()["id"]

            active = client.get("/api/v1/bots/active-all", headers=headers).json()
            assert {a["id"] for a in active} >= {s1, s2}

            summary = client.get("/api/v1/trades/summary-by-bot", headers=headers).json()
            slugs = {b["bot_slug"] for b in summary["buckets"]}
            assert "strategy-vault" in slugs and "twin-execution" in slugs

            csv_out = client.get("/api/v1/trades/export", headers=headers)
            assert csv_out.status_code == 200 and "Bot,Account" in csv_out.text

            assert client.post(f"/api/v1/bots/{s1}/stop", headers=headers).status_code == 200
            assert client.post(f"/api/v1/bots/{s2}/stop", headers=headers).status_code == 200
    finally:
        for leftover in (Path("test_phase_b7.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
