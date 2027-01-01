"""phase_ab2_bot_presets

Revision ID: c2d9a4f8b110
Revises: 7b91e2a5c3d0
Create Date: 2027-01-01 16:58:00.000000
"""

from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "c2d9a4f8b110"
down_revision: Union[str, None] = "7b91e2a5c3d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bot_presets_table = op.create_table(
        "bot_presets",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("tier", sa.String(length=24), nullable=False),
        sa.Column("category", sa.String(length=48), nullable=False),
        sa.Column("market", sa.String(length=32), nullable=False),
        sa.Column("contract_type", sa.String(length=48), nullable=False),
        sa.Column("strategy", sa.String(length=32), nullable=False),
        sa.Column("stake", sa.Float(), nullable=False),
        sa.Column("take_profit", sa.Float(), nullable=False),
        sa.Column("stop_loss", sa.Float(), nullable=False),
        sa.Column("multiplier", sa.Float(), nullable=False),
        sa.Column("max_steps", sa.Integer(), nullable=False),
        sa.Column("barrier", sa.String(length=32), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("bot_route", sa.String(length=120), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("bot_presets", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_bot_presets_slug"), ["slug"], unique=True)

    now = datetime.now(timezone.utc)
    op.bulk_insert(
        bot_presets_table,
        [
            {
                "slug": "low-risk-digit-shield",
                "name": "Digit Differs Shield ($25+)",
                "tier": "FREE",
                "category": "Digits",
                "market": "1HZ100V",
                "contract_type": "DIGITDIFF",
                "strategy": "fixed",
                "stake": 1.0,
                "take_profit": 5.0,
                "stop_loss": 5.0,
                "multiplier": 1.5,
                "max_steps": 2,
                "barrier": "4",
                "description": "High-probability Digit Differs preset designed for small balances with flat stake.",
                "bot_route": "/bots/precision-strike",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
            {
                "slug": "v100-rise-precision-pilot",
                "name": "V100 (1s) Rise Trend Vault",
                "tier": "FREE",
                "category": "Rise/Fall",
                "market": "1HZ100V",
                "contract_type": "CALL",
                "strategy": "martingale",
                "stake": 1.0,
                "take_profit": 12.0,
                "stop_loss": 15.0,
                "multiplier": 2.1,
                "max_steps": 4,
                "barrier": None,
                "description": "Strategy Vault Rise/Fall preset with 4-step capped martingale recovery.",
                "bot_route": "/bots/strategy-vault",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
            {
                "slug": "over-2-steady-compound",
                "name": "Over 2 Steady Compounder",
                "tier": "PRO",
                "category": "Digits",
                "market": "1HZ75V",
                "contract_type": "DIGITOVER",
                "strategy": "anti_martingale",
                "stake": 1.0,
                "take_profit": 15.0,
                "stop_loss": 8.0,
                "multiplier": 1.4,
                "max_steps": 3,
                "barrier": "2",
                "description": "Scales stake gently on winning streaks while capping downside to $8.",
                "bot_route": "/bots/precision-classic",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
            {
                "slug": "accu-2pct-steady",
                "name": "Accumulator 2% Growth Preset",
                "tier": "FREE",
                "category": "Accumulator",
                "market": "1HZ100V",
                "contract_type": "ACCU",
                "strategy": "fixed",
                "stake": 2.0,
                "take_profit": 16.0,
                "stop_loss": 10.0,
                "multiplier": 1.5,
                "max_steps": 3,
                "barrier": None,
                "description": "Balanced 2% tick-growth accumulator configuration for steady compounding.",
                "bot_route": "/bots/growth-engine",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
            {
                "slug": "matrix-differs-cycle",
                "name": "Matrix Grid Differs Basket",
                "tier": "PRO",
                "category": "Multi-Market",
                "market": "1HZ100V",
                "contract_type": "DIGITDIFF",
                "strategy": "martingale",
                "stake": 2.0,
                "take_profit": 20.0,
                "stop_loss": 30.0,
                "multiplier": 2.0,
                "max_steps": 3,
                "barrier": "0",
                "description": "Multi-market cycle recovery basket targeting non-repeating cold digits.",
                "bot_route": "/bots/matrix-grid",
                "is_active": True,
                "created_at": now,
                "updated_at": now,
            },
        ],
    )


def downgrade() -> None:
    with op.batch_alter_table("bot_presets", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_bot_presets_slug"))
    op.drop_table("bot_presets")
