from typing import List

from fastapi import APIRouter

from app.schemas.ecosystem import BotPresetOut

router = APIRouter(prefix="/store", tags=["bot-store"])

CURATED_PRESETS: List[BotPresetOut] = [
    BotPresetOut(
        slug="low-risk-digit-shield",
        name="Digit Differs Shield ($25+)",
        tier="FREE",
        category="Digits",
        market="1HZ100V",
        contract_type="DIGITDIFF",
        strategy="fixed",
        stake=1.0,
        take_profit=5.0,
        stop_loss=5.0,
        multiplier=1.5,
        max_steps=2,
        barrier="4",
        description="High-probability Digit Differs preset designed for small balances with flat stake.",
        bot_route="/bots/precision-strike",
    ),
    BotPresetOut(
        slug="v100-rise-precision-pilot",
        name="V100 (1s) Rise Trend Vault",
        tier="FREE",
        category="Rise/Fall",
        market="1HZ100V",
        contract_type="CALL",
        strategy="martingale",
        stake=1.0,
        take_profit=12.0,
        stop_loss=15.0,
        multiplier=2.1,
        max_steps=4,
        barrier=None,
        description="Strategy Vault Rise/Fall preset with 4-step capped martingale recovery.",
        bot_route="/bots/strategy-vault",
    ),
    BotPresetOut(
        slug="over-2-steady-compound",
        name="Over 2 Steady Compounder",
        tier="PRO",
        category="Digits",
        market="1HZ75V",
        contract_type="DIGITOVER",
        strategy="anti_martingale",
        stake=1.0,
        take_profit=15.0,
        stop_loss=8.0,
        multiplier=1.4,
        max_steps=3,
        barrier="2",
        description="Scales stake gently on winning streaks while capping downside to $8.",
        bot_route="/bots/precision-classic",
    ),
    BotPresetOut(
        slug="accu-2pct-steady",
        name="Accumulator 2% Growth Preset",
        tier="FREE",
        category="Accumulator",
        market="1HZ100V",
        contract_type="ACCU",
        strategy="fixed",
        stake=2.0,
        take_profit=16.0,
        stop_loss=10.0,
        multiplier=1.5,
        max_steps=3,
        barrier=None,
        description="Balanced 2% tick-growth accumulator configuration for steady compounding.",
        bot_route="/bots/growth-engine",
    ),
    BotPresetOut(
        slug="matrix-differs-cycle",
        name="Matrix Grid Differs Basket",
        tier="PRO",
        category="Multi-Market",
        market="1HZ100V",
        contract_type="DIGITDIFF",
        strategy="martingale",
        stake=2.0,
        take_profit=20.0,
        stop_loss=30.0,
        multiplier=2.0,
        max_steps=3,
        barrier="0",
        description="Multi-market cycle recovery basket targeting non-repeating cold digits.",
        bot_route="/bots/matrix-grid",
    ),
]


@router.get("/presets", response_model=List[BotPresetOut])
async def list_bot_presets() -> List[BotPresetOut]:
    return CURATED_PRESETS
