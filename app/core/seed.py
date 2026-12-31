from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import BotCatalogItem, CopyStrategy, PlatformAnnouncement, SiteSetting

REMOVED_BOT_SLUGS = {"cloud-pilot", "tick-radar", "digit-pulse-pro"}

DEFAULT_BOT_CATALOG = [
    {
        "slug": "digit-pulse",
        "name": "Digit Pulse",
        "tagline": "Real-time 0–9 last-digit distribution, streak detector & frequency stats",
        "category": "analyzers",
        "contract_type": "DIGITS",
        "badge": "POPULAR",
        "risk_level": "low",
        "route": "/bots/digit-pulse",
        "icon_key": "radar",
        "sort_order": 1,
        "is_enabled": True,
    },
    {
        "slug": "multi-strike",
        "name": "Multi-Market Strike",
        "tagline": "Simultaneous 1-tick Over/Under execution across 10 synthetic markets",
        "category": "multi-market",
        "contract_type": "DIGITS",
        "badge": "MULTI",
        "risk_level": "medium",
        "route": "/bots/multi-strike",
        "icon_key": "layers",
        "sort_order": 2,
        "is_enabled": True,
    },
    {
        "slug": "matrix-grid",
        "name": "Matrix Grid",
        "tagline": "Live multi-market digit heatmap with Matches & Differs matrix execution",
        "category": "multi-market",
        "contract_type": "DIGITS",
        "badge": "NEW",
        "risk_level": "medium",
        "route": "/bots/matrix-grid",
        "icon_key": "grid",
        "sort_order": 3,
        "is_enabled": True,
    },
    {
        "slug": "digit-pad",
        "name": "Quick Digit Pad",
        "tagline": "Low-latency multi-market keypad engineered for rapid Digit Differs sniping",
        "category": "multi-market",
        "contract_type": "DIGITS",
        "badge": "FAST",
        "risk_level": "low",
        "route": "/bots/digit-pad",
        "icon_key": "keypad",
        "sort_order": 4,
        "is_enabled": True,
    },
    {
        "slug": "precision-strike",
        "name": "Precision Strike",
        "tagline": "Signal-triggered automated entry bot with configurable recovery & cooldown",
        "category": "auto-traders",
        "contract_type": "DIGITS",
        "badge": "PRO",
        "risk_level": "high",
        "route": "/bots/precision-strike",
        "icon_key": "crosshair",
        "sort_order": 5,
        "is_enabled": True,
    },
    {
        "slug": "twin-execution",
        "name": "Twin Execution",
        "tagline": "Dual-leg simultaneous contract firing for paired synthetic setups",
        "category": "multi-market",
        "contract_type": "DIGITS",
        "badge": "HOT",
        "risk_level": "medium",
        "route": "/bots/twin-execution",
        "icon_key": "split",
        "sort_order": 6,
        "is_enabled": True,
    },
    {
        "slug": "growth-engine",
        "name": "Growth Engine",
        "tagline": "Automated Deriv Accumulator engine with 1%–5% growth rate & TP target",
        "category": "accumulators",
        "contract_type": "ACCU",
        "badge": "TOP PICK",
        "risk_level": "medium",
        "route": "/bots/growth-engine",
        "icon_key": "trending-up",
        "sort_order": 7,
        "is_enabled": True,
    },
    {
        "slug": "strategy-vault",
        "name": "Strategy Vault",
        "tagline": "9 built-in digit & price-action strategies inside one configurable runner",
        "category": "auto-traders",
        "contract_type": "DIGITS",
        "badge": "9 MODES",
        "risk_level": "medium",
        "route": "/bots/strategy-vault",
        "icon_key": "shield",
        "sort_order": 8,
        "is_enabled": True,
    },
    {
        "slug": "precision-classic",
        "name": "Precision Classic",
        "tagline": "Lightweight digit signal bot with classic step-capped Martingale recovery",
        "category": "auto-traders",
        "contract_type": "DIGITS",
        "badge": "CLASSIC",
        "risk_level": "medium",
        "route": "/bots/precision-classic",
        "icon_key": "target",
        "sort_order": 9,
        "is_enabled": True,
    },
]

DEFAULT_ANNOUNCEMENTS = [
    {
        "title": "Trade Insight Terminal v1.0",
        "summary": "Backend-custody Deriv OAuth PKCE & real-time market pulse architecture active.",
        "tag": "NEW",
        "target_route": "/",
    },
    {
        "title": "Matrix Grid 10-Market Heatmap",
        "summary": "Track live 0–9 digit probabilities across 10 synthetic indices simultaneously.",
        "tag": "LIVE",
        "target_route": "/bots/matrix-grid",
    },
]

DEFAULT_SETTINGS = {
    "platform_name": "Trade Insight",
    "default_stake": "1.0",
    "max_stake": "5000.0",
    "default_take_profit": "10.0",
    "default_stop_loss": "10.0",
    "maintenance_mode": "false",
}


DEFAULT_COPY_STRATEGIES = [
    {
        "slug": "quantum-trend-alpha",
        "name": "Quantum Trend Alpha",
        "description": "Server-side Rise/Fall trend follower on V100 (1s) with disciplined 3-step recovery.",
        "risk_level": "medium",
        "win_rate": 64.8,
        "total_pnl": 1842.50,
        "drawdown": 8.4,
        "is_featured": True,
        "is_active": True,
    },
    {
        "slug": "digit-shield-conservative",
        "name": "Digit Shield Conservative",
        "description": "Low-drawdown Digit Differs strategy engineered for consistent daily yield.",
        "risk_level": "low",
        "win_rate": 89.2,
        "total_pnl": 965.40,
        "drawdown": 4.1,
        "is_featured": True,
        "is_active": True,
    },
    {
        "slug": "volatility-scalper-pro",
        "name": "Volatility Scalper Pro",
        "description": "High-frequency Over/Under momentum engine across V75 (1s) and V100 (1s).",
        "risk_level": "high",
        "win_rate": 58.4,
        "total_pnl": 2710.80,
        "drawdown": 16.2,
        "is_featured": False,
        "is_active": True,
    },
    {
        "slug": "evening-parity-pulse",
        "name": "Evening Parity Pulse",
        "description": "Balanced Even/Odd digit sequence trader with automatic TP/SL lock.",
        "risk_level": "medium",
        "win_rate": 61.5,
        "total_pnl": 1245.00,
        "drawdown": 9.7,
        "is_featured": False,
        "is_active": True,
    },
]


async def seed_initial_data(db: AsyncSession) -> None:
    """Idempotently sync the 9 active bots catalog, copy strategies, announcements, and settings."""
    existing_catalog = {
        row.slug: row
        for row in (await db.execute(select(BotCatalogItem))).scalars().all()
    }
    for slug in REMOVED_BOT_SLUGS:
        removed_row = existing_catalog.get(slug)
        if removed_row and removed_row.is_enabled:
            removed_row.is_enabled = False

    for item in DEFAULT_BOT_CATALOG:
        row = existing_catalog.get(item["slug"])
        if not row:
            db.add(BotCatalogItem(**item))
        else:
            row.name = item["name"]
            row.tagline = item["tagline"]
            row.category = item["category"]
            row.contract_type = item["contract_type"]
            row.badge = item["badge"]
            row.risk_level = item["risk_level"]
            row.route = item["route"]
            row.icon_key = item["icon_key"]
            row.sort_order = item["sort_order"]
            row.is_enabled = True

    existing_copy = (await db.execute(select(CopyStrategy.id).limit(1))).first()
    if not existing_copy:
        for item in DEFAULT_COPY_STRATEGIES:
            db.add(CopyStrategy(**item))

    existing_news = (await db.execute(select(PlatformAnnouncement.id).limit(1))).first()
    if not existing_news:
        for item in DEFAULT_ANNOUNCEMENTS:
            db.add(PlatformAnnouncement(**item))

    existing_settings = {
        row.key: row for row in (await db.execute(select(SiteSetting))).scalars().all()
    }
    for k, v in DEFAULT_SETTINGS.items():
        if k not in existing_settings:
            db.add(SiteSetting(key=k, value=v))
        elif k == "max_stake" and existing_settings[k].value == "500.0":
            existing_settings[k].value = v

    await db.commit()
