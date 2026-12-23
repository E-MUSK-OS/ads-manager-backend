"""add target external_id, metrics target type, sync pending_reports, and account currency/tz

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-23 17:15:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "c9d0e1f2a3b4"
down_revision: Union[str, Sequence[str], None] = "b8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _col_names(insp: sa.Inspector, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)} if insp.has_table(table) else set()


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    # 1. targets.external_id
    if "external_id" not in _col_names(insp, "targets"):
        op.add_column("targets", sa.Column("external_id", sa.String(), nullable=True))
        op.create_index("ix_targets_external_id", "targets", ["external_id"])

    # 2. metrics_daily.check_entity_type -> allow 'target'
    if insp.has_table("metrics_daily"):
        with op.batch_alter_table("metrics_daily") as batch:
            try:
                batch.drop_constraint("check_entity_type", type_="check")
            except Exception:
                pass
            batch.create_check_constraint(
                "check_entity_type",
                "entity_type IN ('campaign', 'ad_group', 'keyword', 'target')",
            )

    # 3. search_terms: nullable keyword_id + target_id
    st_cols = _col_names(insp, "search_terms")
    if st_cols:
        with op.batch_alter_table("search_terms") as batch:
            batch.alter_column("keyword_id", existing_type=sa.Integer(), nullable=True)
            if "target_id" not in st_cols:
                batch.add_column(sa.Column("target_id", sa.Integer(), nullable=True))
                batch.create_foreign_key(
                    "fk_search_terms_target_id",
                    "targets",
                    ["target_id"],
                    ["id"],
                    ondelete="CASCADE",
                )
                batch.create_index("ix_search_terms_target_id", ["target_id"])

    # 4. sync_runs.pending_reports
    if "pending_reports" not in _col_names(insp, "sync_runs"):
        op.add_column("sync_runs", sa.Column("pending_reports", sa.JSON(), nullable=True))

    # 5. ads_accounts.currency_code & timezone (non-destructive backfill from amazon_profiles)
    aa_cols = _col_names(insp, "ads_accounts")
    if "currency_code" not in aa_cols:
        op.add_column("ads_accounts", sa.Column("currency_code", sa.String(), nullable=True))
    if "timezone" not in aa_cols:
        op.add_column("ads_accounts", sa.Column("timezone", sa.String(), nullable=True))

    if bind.dialect.name == "postgresql" and insp.has_table("amazon_profiles"):
        op.execute(
            """
            UPDATE ads_accounts a
            SET
                currency_code = COALESCE(a.currency_code, p.currency_code),
                timezone = COALESCE(a.timezone, p.timezone)
            FROM amazon_profiles p
            WHERE a.profile_id = p.profile_id
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    aa_cols = _col_names(insp, "ads_accounts")
    if "timezone" in aa_cols:
        op.drop_column("ads_accounts", "timezone")
    if "currency_code" in aa_cols:
        op.drop_column("ads_accounts", "currency_code")

    if "pending_reports" in _col_names(insp, "sync_runs"):
        op.drop_column("sync_runs", "pending_reports")

    if "target_id" in _col_names(insp, "search_terms"):
        with op.batch_alter_table("search_terms") as batch:
            batch.drop_index("ix_search_terms_target_id")
            batch.drop_constraint("fk_search_terms_target_id", type_="foreignkey")
            batch.drop_column("target_id")

    if "external_id" in _col_names(insp, "targets"):
        op.drop_index("ix_targets_external_id", table_name="targets")
        op.drop_column("targets", "external_id")
