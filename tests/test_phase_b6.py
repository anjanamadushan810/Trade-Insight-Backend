import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b6.db"

from app.main import app  # noqa: E402
from app.services.copy_engine import copy_engine  # noqa: E402
from app.services.tick_hub import tick_hub  # noqa: E402


def test_b6_tick_driven_signals_and_copy_trading_dispatcher():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            access = sess["access_token"]
            headers = {"Authorization": f"Bearer {access}"}
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)

            # 1. Inject live ticks into tick_hub (1HZ100V with zero occurrences of digit '7')
            prices_no_7 = [
                100.00, 100.01, 100.02, 100.03, 100.04, 100.05, 100.06, 100.08, 100.09, 100.10,
                100.11, 100.12, 100.13, 100.14, 100.15, 100.16, 100.18, 100.19, 100.20, 100.21,
                100.22, 100.23, 100.24, 100.25, 100.26,
            ]
            tick_hub.ingest_history("1HZ100V", prices_no_7, pip_size=2)

            sigs = client.get("/api/v1/signals/live?market=1HZ100V")
            assert sigs.status_code == 200
            items = sigs.json()
            assert len(items) == 1
            assert items[0]["source"] == "tick_hub"
            assert items[0]["contract_type"] == "DIGITDIFF"
            assert items[0]["barrier"] == "7"
            assert items[0]["confidence"] >= 90

            assert client.get("/api/v1/signals/live?market=INVALID_MKT").status_code == 400

            # Broadcast live high-confidence alerts to /ws/console
            with client.websocket_connect(f"/ws/console?access_token={access}") as ws:
                _welcome = ws.receive_json()
                bcast = client.post("/api/v1/signals/broadcast?min_confidence=80", headers=headers)
                assert bcast.status_code == 200 and bcast.json()["broadcasted"] >= 1
                sig_log = ws.receive_json()
                assert sig_log["category"] == "signals"

            # 2. Stop loss < stake_override blocked (400), valid TP/SL allowed
            strats = client.get("/api/v1/copy-trading/strategies").json()
            target_strat = strats[0]
            bad_sub = client.post(
                "/api/v1/copy-trading/subscribe",
                json={
                    "strategy_id": target_strat["id"],
                    "stake_override": 2.0,
                    "take_profit": 1.0,
                    "stop_loss": 0.5,
                },
                headers=headers,
            )
            assert bad_sub.status_code == 400

            sub_resp = client.post(
                "/api/v1/copy-trading/subscribe",
                json={
                    "strategy_id": target_strat["id"],
                    "stake_override": 2.0,
                    "take_profit": 0.15,
                    "stop_loss": 2.0,
                },
                headers=headers,
            )
            assert sub_resp.status_code == 200
            sub_id = sub_resp.json()["id"]

            dispatch1 = asyncio.run(
                copy_engine.dispatch_master_signal(
                    strategy_slug=target_strat["slug"],
                    market="1HZ100V",
                    contract_type="DIGITDIFF",
                    barrier="7",
                )
            )
            assert dispatch1["executed"] == 1
            assert dispatch1["paused_limits"] == 1

            # Verify subscription auto-paused cleanly and second dispatch executes 0 trades
            subs_now = client.get("/api/v1/copy-trading/subscriptions", headers=headers).json()
            my_sub = next(s for s in subs_now if s["id"] == sub_id)
            assert my_sub["status"] in ("paused_tp", "paused_sl")

            dispatch2 = asyncio.run(
                copy_engine.dispatch_master_signal(
                    strategy_slug=target_strat["slug"],
                    market="1HZ100V",
                    contract_type="DIGITDIFF",
                    barrier="7",
                )
            )
            assert dispatch2["executed"] == 0

            # Toggle resumes from paused_tp/sl and resets net_pnl cleanly
            resumed = client.post(
                f"/api/v1/copy-trading/subscriptions/{sub_id}/toggle", headers=headers
            ).json()
            assert resumed["status"] == "active"
            assert resumed["net_pnl"] == 0.0

            # Copy-trading journal attribution verified
            copy_journal = client.get("/api/v1/trades?bot_slug=copy-trading", headers=headers).json()
            assert copy_journal["total_trades"] >= 1
            assert copy_journal["trades"][0]["bot_name"] == "Copy Trading"

            assert (
                client.delete(f"/api/v1/copy-trading/subscriptions/{sub_id}", headers=headers).status_code
                == 200
            )
    finally:
        for leftover in (Path("test_phase_b6.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
