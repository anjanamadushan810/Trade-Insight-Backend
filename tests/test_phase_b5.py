import asyncio
import json
import os
import time
from pathlib import Path

import pytest
import websockets
from fastapi.testclient import TestClient

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_b5.db"

from app.main import app  # noqa: E402
from app.services.deriv_ws_pool import PooledDerivSession  # noqa: E402
from app.services.strategies import (  # noqa: E402
    CycleBasketManager,
    DigitFrequencyEvaluator,
    PatternVaultEvaluator,
    StraddleCompressionEvaluator,
    VirtualHookTracker,
)
from app.services.tick_hub import TickSample  # noqa: E402


def _make_ticks(digits_or_quotes, quotes_mode=False):
    out = []
    for idx, val in enumerate(digits_or_quotes):
        if quotes_mode:
            q = float(val)
            d = int(f"{q:.2f}"[-1])
        else:
            d = int(val)
            q = 100.0 + d / 100.0
        out.append(TickSample(symbol="1HZ100V", quote=q, pip_size=2, digit=d, epoch=1000 + idx))
    return out


def test_b5_evaluators_cycle_basket_and_virtual_hook():
    # 1. DigitFrequencyEvaluator: digit 7 absent across 20 ticks -> coldest_differs = 7
    ticks_no_7 = _make_ticks([0, 1, 2, 3, 4, 5, 6, 8, 9, 0, 1, 2, 3, 4, 5, 6, 8, 9, 0, 1])
    dec = DigitFrequencyEvaluator.evaluate(ticks_no_7, freq_mode="coldest_differs", min_confidence=0.80)
    assert dec.should_enter is True
    assert dec.contract_type == "DIGITDIFF"
    assert dec.barrier == "7"

    # 2. PatternVaultEvaluator: E,E,O sequence + Zigzag E,O,E,O
    seq_ticks = _make_ticks([1, 2, 4, 3])  # O, E, E, O
    pdec = PatternVaultEvaluator.match_sequence(
        seq_ticks, pattern_tokens=["E", "E", "O"], action_contract="DIGITODD", alphabet="EO"
    )
    assert pdec.should_enter is True and pdec.contract_type == "DIGITODD"

    zz_ticks = _make_ticks([2, 3, 4, 5])  # E, O, E, O
    zdec = PatternVaultEvaluator.match_zigzag(zz_ticks, zigzag_length=4, alphabet="EO", continue_zigzag=True)
    assert zdec.should_enter is True and zdec.contract_type == "DIGITEVEN"

    rf_ticks = _make_ticks([100.00, 100.10, 100.05], quotes_mode=True)  # R, F
    rf_dec = PatternVaultEvaluator.match_sequence(
        rf_ticks, pattern_tokens=["R", "F"], action_contract="CALL", alphabet="RF"
    )
    assert rf_dec.should_enter is True

    # 3. VirtualHookTracker shadow protection
    vh = VirtualHookTracker(threshold=2, back_to_virtual_on_win=True)
    assert vh.armed_live is False
    assert vh.record_virtual_outcome(False) is False
    assert vh.record_virtual_outcome(True) is False  # streak resets on virtual win
    assert vh.record_virtual_outcome(False) is False
    assert vh.record_virtual_outcome(False) is True   # 2 losses arms live
    vh.record_live_outcome(True)
    assert vh.armed_live is False  # returns to virtual hook after real win

    # 4. CycleBasketManager exact recovery & pause-won-markets
    basket = CycleBasketManager(
        ["1HZ100V", "1HZ75V", "R_100"],
        base_stake=2.0,
        contract_type="DIGITDIFF",
        barrier="4",
        cycle_recovery=True,
    )
    assert len(basket.get_active_legs()) == 3
    done1 = basket.record_outcomes({"1HZ100V": 0.19, "1HZ75V": -2.00, "R_100": 0.19})
    assert done1 is False
    round2 = basket.get_active_legs()
    assert [l.market for l in round2] == ["1HZ75V"]
    assert round2[0].next_stake >= 22.8  # (2.0 + 2.0*0.096) / 0.096

    done2 = basket.record_outcomes({"1HZ75V": 2.25})
    assert done2 is True  # all 3 markets won -> cycle complete & reset
    assert len(basket.get_active_legs()) == 3
    assert all(l.next_stake == 2.0 for l in basket.get_active_legs())

    # 5. StraddleCompressionEvaluator
    tight = _make_ticks([100.00, 100.01, 100.02, 100.01, 100.00, 100.02], quotes_mode=True)
    comp, up, low, width = StraddleCompressionEvaluator.evaluate(tight, offset="0.15", window=6, max_compression_pct=0.002)
    assert comp is True and up == "+0.15" and low == "-0.15" and width < 0.002


@pytest.mark.asyncio
async def test_b5_accumulator_live_auto_sell_on_target_ticks():
    sell_called = False

    async def mock_accu_server(ws):
        nonlocal sell_called
        async for raw in ws:
            msg = json.loads(raw)
            rid = msg.get("req_id")
            if "authorize" in msg:
                await ws.send(
                    json.dumps(
                        {
                            "req_id": rid,
                            "authorize": {"loginid": "VRTC999", "balance": 5000.0, "currency": "USD"},
                        }
                    )
                )
            elif "buy" in msg:
                await ws.send(json.dumps({"req_id": rid, "buy": {"contract_id": "55501", "buy_price": 2.0}}))
            elif "proposal_open_contract" in msg:
                await ws.send(
                    json.dumps(
                        {"req_id": rid, "proposal_open_contract": {"contract_id": "55501", "is_sold": 0, "tick_count": 1, "profit": 0.06}}
                    )
                )
                await asyncio.sleep(0.03)
                await ws.send(
                    json.dumps(
                        {"proposal_open_contract": {"contract_id": "55501", "is_sold": 0, "tick_count": 3, "profit": 0.19}}
                    )
                )
            elif "sell" in msg:
                sell_called = True
                await ws.send(json.dumps({"req_id": rid, "sell": {"contract_id": 55501, "sold_for": 2.19}}))
                await ws.send(
                    json.dumps(
                        {"proposal_open_contract": {"contract_id": "55501", "is_sold": 1, "profit": 0.19, "payout": 2.19}}
                    )
                )

    async with websockets.serve(mock_accu_server, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        sess = PooledDerivSession(ws_url=f"ws://127.0.0.1:{port}", oauth_token="accu-token")
        res = await sess.execute_contract(
            symbol="1HZ100V",
            contract_type="ACCU",
            amount=2.0,
            duration=1,
            growth_rate=0.03,
            accu_target_ticks=3,
        )
        assert sell_called is True
        assert res["status"] == "won" and res["profit"] == 0.19
        await sess.close()


def test_b5_strategy_config_api_execution_and_validation():
    try:
        with TestClient(app) as client:
            sess = client.post("/api/v1/deriv/oauth/demo-session").json()
            headers = {"Authorization": f"Bearer {sess['access_token']}"}
            client.post("/api/v1/accounts/switch", json={"login_id": "VRTC9001245"}, headers=headers)

            # Invalid basket market rejected by risk_guard
            bad_basket = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "matrix-grid",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "stake": 1.0,
                    "take_profit": 10.0,
                    "stop_loss": 10.0,
                    "barrier": "4",
                    "strategy_config": {
                        "driver": "matrix_cycle",
                        "basket_markets": ["1HZ100V", "FAKE_MKT"],
                    },
                },
                headers=headers,
            )
            assert bad_basket.status_code == 400

            # Start Matrix Grid with 2-market cycle basket driver + Pattern Vault concurrently
            mg = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "matrix-grid",
                    "market": "1HZ100V",
                    "contract_type": "DIGITDIFF",
                    "strategy": "martingale",
                    "stake": 1.0,
                    "take_profit": 25.0,
                    "stop_loss": 25.0,
                    "duration": 1,
                    "barrier": "4",
                    "multiplier": 11.42,
                    "max_steps": 4,
                    "strategy_config": {
                        "driver": "matrix_cycle",
                        "basket_markets": ["1HZ100V", "RDBEAR"],
                        "cycle_recovery": True,
                    },
                },
                headers=headers,
            )
            assert mg.status_code == 200
            mg_sid = mg.json()["id"]

            sv = client.post(
                "/api/v1/bots/start",
                json={
                    "bot_slug": "strategy-vault",
                    "market": "JD50",
                    "contract_type": "DIGITODD",
                    "strategy": "fixed",
                    "stake": 1.0,
                    "take_profit": 15.0,
                    "stop_loss": 15.0,
                    "duration": 1,
                    "strategy_config": {
                        "driver": "pattern_vault",
                        "pattern_tokens": ["E", "E", "O"],
                        "pattern_alphabet": "EO",
                        "virtual_loss_threshold": 1,
                    },
                },
                headers=headers,
            )
            assert sv.status_code == 200
            sv_sid = sv.json()["id"]

            time.sleep(2.2)

            assert client.post(f"/api/v1/bots/{mg_sid}/stop", headers=headers).status_code == 200
            assert client.post(f"/api/v1/bots/{sv_sid}/stop", headers=headers).status_code == 200

            mg_trades = client.get("/api/v1/trades?bot_slug=matrix-grid", headers=headers).json()
            assert mg_trades["total_trades"] >= 2
    finally:
        for leftover in (Path("test_phase_b5.db"),):
            if leftover.exists():
                try:
                    leftover.unlink()
                except PermissionError:
                    pass
