import asyncio
import json

import pytest
import websockets

from app.services.deriv_ws_pool import DerivAuthError, PooledDerivSession
from app.services.tick_hub import PublicTickHub, extract_last_digit


def test_b3_extract_last_digit_precision():
    assert extract_last_digit(1234.56, 2) == 6
    assert extract_last_digit(1234.50, 2) == 0
    assert extract_last_digit(987.6543, 4) == 3
    assert extract_last_digit(100.123, 3) == 3


@pytest.mark.asyncio
async def test_b3_tick_hub_streams_history_and_live_ticks():
    hub = PublicTickHub(max_buffer=50)
    seen = []
    unsub = hub.subscribe_listener("1HZ100V", lambda sample: seen.append(sample.digit))

    async def mock_deriv_public(ws):
        async for raw in ws:
            msg = json.loads(raw)
            if "ping" in msg:
                await ws.send(json.dumps({"pong": 1}))
            elif "ticks_history" in msg:
                sym = msg["ticks_history"]
                await ws.send(
                    json.dumps(
                        {
                            "echo_req": {"ticks_history": sym},
                            "pip_size": 2,
                            "history": {"prices": [100.12, 100.19], "times": [1000, 1001]},
                        }
                    )
                )
                if sym == "1HZ100V":
                    await ws.send(
                        json.dumps(
                            {
                                "tick": {
                                    "symbol": "1HZ100V",
                                    "quote": 100.27,
                                    "pip_size": 2,
                                    "epoch": 1002,
                                }
                            }
                        )
                    )

    async with websockets.serve(mock_deriv_public, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        hub.start(ws_url=f"ws://127.0.0.1:{port}")
        for _ in range(40):
            if hub.get_recent_digits("1HZ100V", 5) == [2, 9, 7]:
                break
            await asyncio.sleep(0.05)

        assert hub.get_recent_digits("1HZ100V", 5) == [2, 9, 7]
        assert seen[-1] == 7
        snap = hub.get_snapshot("1HZ100V")
        assert snap is not None and snap["digit"] == 7 and snap["buffer_size"] == 3

    unsub()
    await hub.stop()


@pytest.mark.asyncio
async def test_b3_pooled_deriv_session_multiplexes_and_handles_auth_errors():
    authorize_count = 0
    contract_seq = 100

    async def mock_deriv_auth(ws):
        nonlocal authorize_count, contract_seq
        async for raw in ws:
            msg = json.loads(raw)
            rid = msg.get("req_id")
            if "authorize" in msg:
                authorize_count += 1
                if msg["authorize"] == "bad-expired-token":
                    await ws.send(
                        json.dumps(
                            {
                                "req_id": rid,
                                "error": {"code": "InvalidToken", "message": "Token is invalid"},
                            }
                        )
                    )
                else:
                    await ws.send(
                        json.dumps(
                            {
                                "req_id": rid,
                                "authorize": {
                                    "loginid": "VRTC777",
                                    "balance": 9500.0,
                                    "currency": "USD",
                                    "is_virtual": 1,
                                },
                            }
                        )
                    )
            elif "balance" in msg:
                await ws.send(
                    json.dumps(
                        {
                            "req_id": rid,
                            "balance": {"loginid": "VRTC777", "balance": 9525.5, "currency": "USD"},
                        }
                    )
                )
            elif "buy" in msg:
                contract_seq += 1
                cid = str(contract_seq)
                price = float(msg["price"])
                await ws.send(
                    json.dumps({"req_id": rid, "buy": {"contract_id": cid, "buy_price": price}})
                )
            elif "proposal_open_contract" in msg:
                cid = str(msg["contract_id"])
                await ws.send(json.dumps({"req_id": rid, "proposal_open_contract": {"contract_id": cid, "is_sold": 0}}))
                await asyncio.sleep(0.05)
                await ws.send(
                    json.dumps(
                        {
                            "proposal_open_contract": {
                                "contract_id": cid,
                                "is_sold": 1,
                                "profit": 1.95,
                                "payout": 2.95,
                            }
                        }
                    )
                )
            elif "sell" in msg:
                await ws.send(
                    json.dumps({"req_id": rid, "sell": {"sold_for": 3.45, "contract_id": msg["sell"]}})
                )

    async with websockets.serve(mock_deriv_auth, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://127.0.0.1:{port}"

        session = PooledDerivSession(ws_url=ws_url, oauth_token="valid-token")
        balance_events = []

        async def _on_bal(login_id: str, bal: float, ccy: str) -> None:
            balance_events.append((login_id, bal, ccy))

        await session.register_balance_callback(1, _on_bal)

        # Execute 4 concurrent contracts over ONE authorized WebSocket
        results = await asyncio.gather(
            *[
                session.execute_contract(
                    symbol="1HZ100V",
                    contract_type="DIGITDIFF",
                    amount=1.0,
                    duration=1,
                    barrier="4",
                )
                for _ in range(4)
            ]
        )
        assert len(results) == 4
        assert all(r["status"] == "won" and r["profit"] == 1.95 for r in results)
        assert authorize_count == 1  # single authorize reused across all concurrent legs!
        assert len(balance_events) >= 1 and balance_events[0][1] == 9525.5

        sell_res = await session.sell_contract("101", 0)
        assert sell_res["sold_for"] == 3.45
        await session.close()

        # Invalid/expired token raises DerivAuthError explicitly
        bad_session = PooledDerivSession(ws_url=ws_url, oauth_token="bad-expired-token")
        with pytest.raises(DerivAuthError):
            await bad_session.ensure_connected()
        await bad_session.close()
