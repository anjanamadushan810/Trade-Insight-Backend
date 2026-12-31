from typing import Optional

BOT_DISPLAY_NAMES: dict[str, str] = {
    "ai-auto-trader": "AI Auto Trader",
    "digit-pulse": "Digit Pulse",
    "multi-strike": "Multi-Market Strike",
    "matrix-grid": "Matrix Grid",
    "digit-pad": "Quick Digit Pad",
    "precision-strike": "Precision Strike",
    "twin-execution": "Twin Execution",
    "growth-engine": "Growth Engine",
    "strategy-vault": "Strategy Vault",
    "precision-classic": "Precision Classic",
    "signals": "AI Signals",
    "copy-trading": "Copy Trading",
}


def get_bot_display_name(slug: Optional[str]) -> Optional[str]:
    if not slug:
        return None
    if slug in BOT_DISPLAY_NAMES:
        return BOT_DISPLAY_NAMES[slug]
    parts = [p.capitalize() for p in slug.split("-") if p]
    return " ".join(parts) if parts else None
