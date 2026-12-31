import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b4.db"

from app.core.database import AsyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.domain import BotSession  # noqa: E402
from app.services.bot_engine import bot_engine  # noqa: E402


def test_b4_concurrent_bots_ws_snapshot_sandbox_persistence_and_restart_recovery():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            access = sess["access_token"]
            user_id = sess["user"]["id"]
            headers = {"Authorization": f"Bearer {access}"}
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)

            # 1. Start two distinct bots concurrently
            b1 = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "strategy": "martingale",
                    "stake": 1.0,
                    "take_profit": 20.0,
                    "stop_loss": 20.0,
                    "duration": 1,
                    "barrier": "4",
                    "multiplier": 11.42,
                    "max_steps": 5,
                },
                headers=headers,
            )
            assert b1.status_code == 200
            sid1 = b1.json()["id"]

            b2 = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "growth-engine",
                    "market": "1HZ75V",
                    "contract_type": "ACCU",
                    "strategy": "fixed",
                    "stake": 2.0,
                    "take_profit": 15.0,
                    "stop_loss": 15.0,
                    "growth_rate": 0.03,
                },
                headers=headers,
            )
            assert b2.status_code == 200
            sid2 = b2.json()["id"]

            # 2. Duplicate start of already-running precision-strike must return 409
            dup = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "market": "1HZ100V",
                    "contract_type": "CALL",
                    "stake": 1.0,
                    "take_profit": 10.0,
                    "stop_loss": 10.0,
                },
                headers=headers,
            )
            assert dup.status_code == 409

            # 3. /active-all returns both sessions; /active?bot_slug=... filters accurately
            all_active = client.get("/api/v1/bots/active-all", headers=headers).json()
            assert {s["id"] for s in all_active} >= {sid1, sid2}

            only_ge = client.get("/api/v1/bots/active?bot_slug=growth-engine", headers=headers).json()
            assert only_ge is not None and only_ge["id"] == sid2

            # 4. Pause precision-strike without affecting growth-engine
            p1 = client.post(f"/api/v1/bots/{sid1}/pause", headers=headers)
            assert p1.status_code == 200 and p1.json()["status"] == "paused"
            ge_still = client.get("/api/v1/bots/active?bot_slug=growth-engine", headers=headers).json()
            assert ge_still["status"] in ("running", "analyzing", "open_trade")

            # 5. /ws/bots initial connect pushes snapshots for BOTH concurrent bots
            with client.websocket_connect(f"/ws/bots?access_token={access}") as ws:
                ev1 = ws.receive_json()
                ev2 = ws.receive_json()
                seen_slugs = {ev1["bot_slug"], ev2["bot_slug"]}
                assert "precision-strike" in seen_slugs
                assert "growth-engine" in seen_slugs

            assert client.post(f"/api/v1/bots/{sid1}/resume", headers=headers).status_code == 200
            assert client.post(f"/api/v1/bots/{sid1}/stop", headers=headers).status_code == 200
            assert client.post(f"/api/v1/bots/{sid2}/stop", headers=headers).status_code == 200

            # 6. Sandbox balance persists in DB even after clearing in-memory cache
            exec_res = client.post(
                "/api/v1/trades/execute",
                json={
                    "bot_slug": "digit-pad",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 3.0,
                    "barrier": "5",
                },
                headers=headers,
            )
            assert exec_res.status_code == 200
            profit = exec_res.json()["profit"]
            bot_engine._sandbox_balances.clear()

            with client.websocket_connect(f"/ws/positions?access_token={access}") as ws:
                snap = ws.receive_json()
                assert snap["type"] == "account_snapshot"
                assert snap["sandbox"] is True
                # Verify balance equals persisted DB balance (not reset cleanly to 10000 when profit != 0)
                if profit != 0:
                    assert snap["balance"] != 10000.0 or profit == 0

            # 7. Orphaned DB session cleanup on restart
            async def _seed_and_recover_orphan():
                async with AsyncSessionLocal() as db:
                    orphan = BotSession(
                        user_id=user_id,
                        account_login_id="VRTC9001245",
                        bot_slug="strategy-vault",
                        mode="server",
                        market="1HZ100V",
                        status="running",
                        stake=1.0,
                        take_profit=10.0,
                        stop_loss=10.0,
                    )
                    db.add(orphan)
                    await db.commit()
                    await db.refresh(orphan)
                    oid = orphan.id
                cleaned = await bot_engine.recover_orphaned_sessions()
                assert cleaned >= 1
                async with AsyncSessionLocal() as db:
                    refreshed = await db.get(BotSession, oid)
                    assert refreshed is not None
                    assert refreshed.status == "stopped_server_restart"
                    assert refreshed.ended_at is not None

            asyncio.run(_seed_and_recover_orphan())
    finally:
        for leftover in (Path("test_phase_b4.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
