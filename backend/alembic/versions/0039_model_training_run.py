"""model_training_run: storico addestramenti + registro modelli in produzione

Revision ID: 0039_model_training_run
Revises: 0038_admin_password_enc
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision: str = "0039_model_training_run"
down_revision: str | None = "0038_admin_password_enc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if "model_training_run" in set(inspect(op.get_bind()).get_table_names()):
        return
    op.create_table(
        "model_training_run",
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("artifact", sa.String(length=128), nullable=False),
        sa.Column("market", sa.String(length=64), nullable=False),
        sa.Column("variant", sa.String(length=64), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(length=16), nullable=False),
        sa.Column("in_production", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("promoted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=True),
        sa.Column("model_name", sa.String(length=128), nullable=True),
        sa.Column("log_loss", sa.Float(), nullable=True),
        sa.Column("brier", sa.Float(), nullable=True),
        sa.Column("ece", sa.Float(), nullable=True),
        sa.Column("auc", sa.Float(), nullable=True),
        sa.Column("accuracy", sa.Float(), nullable=True),
        sa.Column("decision", sa.String(length=32), nullable=True),
        sa.Column("rows", sa.Integer(), nullable=True),
        sa.Column("rows_by_year", sa.JSON(), nullable=True),
        sa.Column("date_from", sa.String(length=10), nullable=True),
        sa.Column("date_to", sa.String(length=10), nullable=True),
        sa.Column("n_features", sa.Integer(), nullable=True),
        sa.Column("feature_names", sa.JSON(), nullable=True),
        sa.Column("params", sa.JSON(), nullable=True),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column("gate", sa.JSON(), nullable=True),
        sa.Column("promotions", sa.JSON(), nullable=True),
        sa.Column("bucket_key", sa.String(length=255), nullable=True),
        sa.Column("model_sha256", sa.String(length=64), nullable=True),
        sa.Column("model_bytes", sa.Integer(), nullable=True),
        sa.Column("git_sha", sa.String(length=40), nullable=True),
        sa.Column("data_note", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index("ix_model_training_run_artifact", "model_training_run", ["artifact"])
    op.create_index("ix_model_training_run_market", "model_training_run", ["market"])
    op.create_index("ix_model_training_run_in_production", "model_training_run", ["in_production"])
    op.create_index("ix_model_training_run_created_at", "model_training_run", ["created_at"])


def downgrade() -> None:
    op.drop_table("model_training_run")
