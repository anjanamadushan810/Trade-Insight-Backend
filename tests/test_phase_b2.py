import os
from pathlib import Path

from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b2.db"

from app.main import app  # noqa: E402
from app.services.recovery_math import (  # noqa: E402
    MAX_DERIV_STAKE,
    compute_max_feasible_steps,
    compute_next_cumulative_recovery_stake,
    get_contract_profit_factor,
    get_suggested_multiplier,
)
from app.services.risk_guard import compute_next_stake  # noqa: E402


def test_b2_cumulative_recovery_math_and_deriv_cap():
    diff_factor = get_contract_profit_factor("DIGITDIFF")
    assert diff_factor == 0.096
    assert get_suggested_multiplier(diff_factor) >= 11.4

    # Cumulative recovery for $2 DIGITDIFF after $2 loss: (2 + 2*0.096)/0.096 = 22.84
    next_diff = compute_next_cumulative_recovery_stake(2.0, 2.0, diff_factor)
    assert next_diff >= 22.8

    # Hard capped at $5,000 Deriv ceiling
    capped = compute_next_cumulative_recovery_stake(100.0, 10000.0, diff_factor)
    assert capped == MAX_DERIV_STAKE

    # Feasible steps respect $5,000 ceiling
    steps_diff = compute_max_feasible_steps(1.0, 11.42, diff_factor, True, MAX_DERIV_STAKE)
    assert 2 <= steps_diff <= 5

    # risk_guard compute_next_stake cumulative mode uses suggested multiplier > 5 cleanly
    nxt, st = compute_next_stake(
        strategy="martingale",
        base_stake=1.0,
        current_stake=1.0,
        won=False,
        step=0,
        multiplier=11.42,
        max_steps=4,
        max_stake=5000.0,
        cum_loss=1.0,
        contract_type="DIGITDIFF",
        use_cumulative_recovery=True,
    )
    assert st == 1
    assert nxt >= 11.4


def test_b2_markets_straddle_barriers_bot_attribution_and_summary():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)

            # 1. Jump Indices & Bear/Bull markets allowed
            jd = client.post(
                "/api/v1/trades/execute",
                json={
                    "bot_slug": "strategy-vault",
                    "market": "JD75",
                    "contract_type": "DIGITEVEN",
                    "stake": 1.0,
                    "duration": 1,
                },
                headers=headers,
            )
            assert jd.status_code == 200
            assert jd.json()["bot_slug"] == "strategy-vault"
            assert jd.json()["bot_name"] == "Strategy Vault"
            assert jd.json()["account_login_id"] == "VRTC9001245"

            bear = client.post(
                "/api/v1/trades/execute",
                json={
                    "bot_slug": "digit-pad",
                    "market": "RDBEAR",
                    "contract_type": "DIGITDIFF",
                    "stake": 2.0,
                    "duration": 1,
                    "barrier": "4",
                },
                headers=headers,
            )
            assert bear.status_code == 200
            assert bear.json()["bot_slug"] == "digit-pad"

            # Unsupported market rejected
            bad_mkt = client.post(
                "/api/v1/trades/execute",
                json={"market": "UNKNOWN_IDX", "contract_type": "CALL", "stake": 1.0},
                headers=headers,
            )
            assert bad_mkt.status_code == 400

            # 2. Barrier edge security checks
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    json={"market": "1HZ100V", "contract_type": "DIGITOVER", "stake": 1.0, "barrier": "9"},
                    headers=headers,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    json={"market": "1HZ100V", "contract_type": "DIGITUNDER", "stake": 1.0, "barrier": "0"},
                    headers=headers,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    json={"market": "1HZ100V", "contract_type": "ACCU", "stake": 1.0, "barrier": "4"},
                    headers=headers,
                ).status_code
                == 400
            )
            assert (
                client.post(
                    "/api/v1/trades/execute",
                    json={"market": "1HZ100V", "contract_type": "CALL", "stake": 1.0, "barrier": "bad;sql"},
                    headers=headers,
                ).status_code
                == 400
            )

            # 3. Twin Execution CALL/PUT relative barrier offsets + 12-leg batch support
            straddle = client.post(
                "/api/v1/trades/execute-batch",
                json={
                    "bot_slug": "twin-execution",
                    "trades": [
                        {
                            "market": "1HZ100V",
                            "contract_type": "CALL",
                            "stake": 2.0,
                            "duration": 5,
                            "barrier": "+0.45",
                        },
                        {
                            "market": "1HZ100V",
                            "contract_type": "PUT",
                            "stake": 2.0,
                            "duration": 5,
                            "barrier": "-0.45",
                        },
                    ],
                },
                headers=headers,
            )
            assert straddle.status_code == 200
            s_trades = straddle.json()["trades"]
            assert len(s_trades) == 2
            assert all(t["bot_slug"] == "twin-execution" for t in s_trades)
            assert s_trades[0]["barrier"] == "+0.45"

            # 12-leg batch (previously blocked at max_length=10)
            batch_12 = client.post(
                "/api/v1/trades/execute-batch",
                json={
                    "bot_slug": "digit-pad",
                    "trades": [
                        {"market": mkt, "contract_type": "DIGITDIFF", "stake": 1.0, "barrier": "5"}
                        for mkt in (
                            "1HZ10V", "1HZ25V", "1HZ50V", "1HZ75V", "1HZ100V",
                            "R_10", "R_25", "R_50", "R_75", "R_100", "RDBEAR", "RDBULL",
                        )
                    ],
                },
                headers=headers,
            )
            assert batch_12.status_code == 200
            assert batch_12.json()["total"] == 12

            # 4. Stake > $5,000 blocked; multiplier > 5 (11.42x) and max_steps > 10 (20) allowed
            over_cap = client.post(
                "/api/v1/trades/execute",
                json={"market": "1HZ100V", "contract_type": "CALL", "stake": 5001.0},
                headers=headers,
            )
            assert over_cap.status_code == 422

            bot_high_mult = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "precision-strike",
                    "market": "RDBULL",
                    "contract_type": "DIGITDIFF",
                    "strategy": "martingale",
                    "stake": 0.5,
                    "take_profit": 25.0,
                    "stop_loss": 25.0,
                    "duration": 1,
                    "barrier": "3",
                    "multiplier": 11.42,
                    "max_steps": 20,
                },
                headers=headers,
            )
            assert bot_high_mult.status_code == 200
            sid = bot_high_mult.json()["id"]
            assert client.post(f"/api/v1/bots/{sid}/stop", headers=headers).status_code == 200

            # 5. Per-bot journal filtering + summary-by-bot + CSV columns
            twin_journal = client.get("/api/v1/trades?bot_slug=twin-execution", headers=headers).json()
            assert twin_journal["total_trades"] == 2
            assert all(t["bot_slug"] == "twin-execution" for t in twin_journal["trades"])

            summary = client.get(
                "/api/v1/trades/summary-by-bot?account_login_id=VRTC9001245", headers=headers
            ).json()
            by_slug = {b["bot_slug"]: b for b in summary["buckets"]}
            assert by_slug["twin-execution"]["trades_count"] >= 2
            assert by_slug["digit-pad"]["trades_count"] >= 13
            assert by_slug["strategy-vault"]["trades_count"] >= 1

            csv_resp = client.get("/api/v1/trades/export?bot_slug=twin-execution", headers=headers)
            assert csv_resp.status_code == 200
            assert "ID,Bot,Account,Contract ID,Market" in csv_resp.text
            assert "Twin Execution" in csv_resp.text
    finally:
        for leftover in (Path("test_phase_b2.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
