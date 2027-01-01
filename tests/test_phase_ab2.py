import asyncio
import os
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./test_phase_ab2.db"

from app.core.database import engine as app_engine  # noqa: E402
from app.core.rate_limiter import rate_limiter  # noqa: E402
from app.main import app  # noqa: E402


def test_ab2_catalog_presets_and_copy_trading_admin():
    try:
        rate_limiter.reset()
        with TestClient(app) as client:
            # 1. Authenticate Admin & Normal Trader
            admin_login = client.post(
                "/api/v1/admin/auth/login",
                json={
                    "email": "admin@tradeinsight.local",
                    "password": "Admin@TradeInsight2027",
                },
            )
            assert admin_login.status_code == 200
            admin_headers = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

            trader_login = client.post("/api/v1/deriv/oauth/demo-session")
            assert trader_login.status_code == 200
            trader_headers = {"Authorization": f"Bearer {trader_login.json()['access_token']}"}

            # RBAC: non-admin user must receive 403 on all AB2 routes
            assert client.get("/api/v1/admin/catalog", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/presets", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/copy-strategies", headers=trader_headers).status_code == 403
            assert client.get("/api/v1/admin/copy-subscriptions", headers=trader_headers).status_code == 403

            # 2. Catalog CMS: block legacy removed slugs on PUT and reorder
            for legacy in ("cloud-pilot", "tick-radar", "digit-pulse-pro"):
                blk = client.put(
                    f"/api/v1/admin/catalog/{legacy}",
                    headers=admin_headers,
                    json={"is_enabled": True},
                )
                assert blk.status_code == 400

            blk_reorder = client.post(
                "/api/v1/admin/catalog/reorder",
                headers=admin_headers,
                json={"slugs": ["digit-pulse", "cloud-pilot"]},
            )
            assert blk_reorder.status_code == 400

            # Toggle visibility + edit metadata, verify /platform/bootstrap reflects it
            orig_catalog = client.get("/api/v1/admin/catalog", headers=admin_headers).json()
            assert len(orig_catalog) == 9
            orig_order = [c["slug"] for c in orig_catalog]

            upd_cat = client.put(
                "/api/v1/admin/catalog/precision-classic",
                headers=admin_headers,
                json={"badge": "OPS-TEST", "is_enabled": False},
            )
            assert upd_cat.status_code == 200
            assert upd_cat.json()["is_enabled"] is False
            assert upd_cat.json()["badge"] == "OPS-TEST"

            boot_tools = client.get("/api/v1/platform/bootstrap").json()["tools"]
            assert len(boot_tools) == 8
            assert all(t["slug"] != "precision-classic" for t in boot_tools)

            # Admin catalog still shows all 9 including disabled
            assert len(client.get("/api/v1/admin/catalog", headers=admin_headers).json()) == 9

            # Reorder check
            reversed_order = list(reversed(orig_order))
            reordered = client.post(
                "/api/v1/admin/catalog/reorder",
                headers=admin_headers,
                json={"slugs": reversed_order},
            )
            assert reordered.status_code == 200
            assert [c["slug"] for c in reordered.json()] == reversed_order

            # Restore precision-classic + original order so downstream tests remain consistent
            assert (
                client.put(
                    "/api/v1/admin/catalog/precision-classic",
                    headers=admin_headers,
                    json={"badge": "CLASSIC", "is_enabled": True},
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/v1/admin/catalog/reorder",
                    headers=admin_headers,
                    json={"slugs": orig_order},
                ).status_code
                == 200
            )

            # 3. DB-backed Store Presets & Admin Presets CRUD
            public_presets = client.get("/api/v1/store/presets")
            assert public_presets.status_code == 200
            assert len(public_presets.json()) >= 5

            # Validation bounds: stake <= 5000, multiplier <= 50, max_steps <= 100, active bot_route
            base_preset = {
                "slug": "ab2-test-preset",
                "name": "AB2 Sniper Preset",
                "tier": "PRO",
                "category": "Digits",
                "market": "1HZ100V",
                "contract_type": "DIGITDIFF",
                "strategy": "martingale",
                "stake": 5.0,
                "take_profit": 25.0,
                "stop_loss": 20.0,
                "multiplier": 2.0,
                "max_steps": 5,
                "barrier": "7",
                "description": "DB-persisted preset created during Phase AB2 verification.",
                "bot_route": "/bots/precision-strike",
                "is_active": True,
            }
            assert (
                client.post(
                    "/api/v1/admin/presets",
                    headers=admin_headers,
                    json={**base_preset, "stake": 5001.0},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/v1/admin/presets",
                    headers=admin_headers,
                    json={**base_preset, "multiplier": 55.0},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/v1/admin/presets",
                    headers=admin_headers,
                    json={**base_preset, "max_steps": 101},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/v1/admin/presets",
                    headers=admin_headers,
                    json={**base_preset, "bot_route": "/bots/cloud-pilot"},
                ).status_code
                == 400
            )

            created_preset = client.post(
                "/api/v1/admin/presets",
                headers=admin_headers,
                json=base_preset,
            )
            assert created_preset.status_code == 201
            assert any(
                p["slug"] == "ab2-test-preset"
                for p in client.get("/api/v1/store/presets").json()
            )

            upd_preset = client.put(
                "/api/v1/admin/presets/ab2-test-preset",
                headers=admin_headers,
                json={"name": "AB2 Sniper Updated", "stake": 10.0, "is_active": False},
            )
            assert upd_preset.status_code == 200
            assert upd_preset.json()["stake"] == 10.0
            assert upd_preset.json()["is_active"] is False
            assert all(
                p["slug"] != "ab2-test-preset"
                for p in client.get("/api/v1/store/presets").json()
            )

            del_preset = client.delete(
                "/api/v1/admin/presets/ab2-test-preset",
                headers=admin_headers,
            )
            assert del_preset.status_code == 200

            # 4. Copy-Trading Admin: Strategies + Cross-User Subscriptions
            strats = client.get("/api/v1/admin/copy-strategies", headers=admin_headers)
            assert strats.status_code == 200
            assert len(strats.json()) >= 4
            first_strat_id = strats.json()[0]["id"]

            new_strat = client.post(
                "/api/v1/admin/copy-strategies",
                headers=admin_headers,
                json={
                    "slug": "ab2-admin-alpha",
                    "name": "AB2 Admin Alpha",
                    "description": "Created by admin test to verify strategy governance.",
                    "risk_level": "low",
                    "win_rate": 72.5,
                    "total_pnl": 410.0,
                    "drawdown": 3.5,
                    "is_featured": False,
                    "is_active": True,
                },
            )
            assert new_strat.status_code == 201

            upd_strat = client.put(
                "/api/v1/admin/copy-strategies/ab2-admin-alpha",
                headers=admin_headers,
                json={"is_active": False, "is_featured": True},
            )
            assert upd_strat.status_code == 200
            assert upd_strat.json()["is_active"] is False

            # Trader subscribes -> Admin inspects & toggles -> Trader cleans up
            sub_resp = client.post(
                "/api/v1/copy-trading/subscribe",
                headers=trader_headers,
                json={
                    "strategy_id": first_strat_id,
                    "stake_override": 2.0,
                    "take_profit": 20.0,
                    "stop_loss": 10.0,
                },
            )
            assert sub_resp.status_code == 200
            sub_id = sub_resp.json()["id"]

            admin_subs = client.get("/api/v1/admin/copy-subscriptions", headers=admin_headers)
            assert admin_subs.status_code == 200
            assert any(s["id"] == sub_id and s["status"] == "active" for s in admin_subs.json())

            admin_toggled = client.post(
                f"/api/v1/admin/copy-subscriptions/{sub_id}/toggle",
                headers=admin_headers,
                json={"reason": "Risk pause by admin"},
            )
            assert admin_toggled.status_code == 200
            assert admin_toggled.json()["status"] == "paused"

            assert (
                client.delete(
                    f"/api/v1/copy-trading/subscriptions/{sub_id}",
                    headers=trader_headers,
                ).status_code
                == 200
            )

        async def _verify_audit_logs():
            verify_engine = create_async_engine(app_engine.url)
            async with verify_engine.connect() as conn:
                actions = (
                    await conn.execute(text("SELECT action FROM audit_logs ORDER BY id ASC"))
                ).scalars().all()
                for expected in (
                    "admin_update_catalog",
                    "admin_reorder_catalog",
                    "admin_create_preset",
                    "admin_update_preset",
                    "admin_delete_preset",
                    "admin_create_copy_strategy",
                    "admin_update_copy_strategy",
                    "admin_toggle_copy_subscription",
                ):
                    assert expected in actions
            await verify_engine.dispose()

        asyncio.run(_verify_audit_logs())
    finally:
        db_file = Path("test_phase_ab2.db")
        if db_file.exists():
            try:
                db_file.unlink()
            except PermissionError:
                pass
