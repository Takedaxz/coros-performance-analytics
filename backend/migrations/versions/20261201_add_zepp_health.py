"""Store the desktop Zepp connection and wellness records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_add_zepp_health"
down_revision = "20260924_unique_activity_laps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "zepp_connections",
        sa.Column("user_id", postgresql.UUID(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("reference_id", sa.String(64), nullable=False, unique=True),
        sa.Column("terra_user_id", postgresql.UUID()),
        sa.Column("last_sync_at", sa.DateTime(timezone=True)),
        if_not_exists=True,
    )
    op.create_table(
        "zepp_health_days",
        sa.Column("user_id", postgresql.UUID(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("date", sa.Date(), primary_key=True),
        sa.Column("resting_hr_bpm", sa.Integer()),
        sa.Column("overnight_hrv_avg_ms", sa.Float()),
        sa.Column("steps", sa.Integer()),
        sa.Column("active_calories_kcal", sa.Integer()),
        sa.Column("sleep", postgresql.JSON(), nullable=False),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_table("zepp_health_days")
    op.drop_table("zepp_connections")
