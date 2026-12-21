"""Keep single-wait history while admitting explicitly linked later foreground waits."""

from alembic import op
import sqlalchemy as sa

revision = "0426_foreground_approval_successors"
down_revision = "0425_authoring_assignment_provenance"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.add_column("foreground_approval_checkpoints", sa.Column("predecessor_job_id", sa.String(), nullable=True))
    op.create_foreign_key(
        "fk_foreground_approval_predecessor",
        "foreground_approval_checkpoints",
        "foreground_approval_checkpoints",
        ["predecessor_job_id"],
        ["job_id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_foreground_approval_successor", "foreground_approval_checkpoints", ["predecessor_job_id"]
    )
    op.create_check_constraint(
        "foreground_approval_successor_not_self",
        "foreground_approval_checkpoints",
        "predecessor_job_id IS NULL OR predecessor_job_id <> job_id",
    )
    op.create_index(
        "uq_foreground_approval_initial_run",
        "foreground_approval_checkpoints",
        ["run_id"],
        unique=True,
        postgresql_where=sa.text("predecessor_job_id IS NULL"),
    )
    op.create_index("ix_foreground_approval_run", "foreground_approval_checkpoints", ["run_id"])
    op.drop_constraint("foreground_approval_checkpoints_run_id_key", "foreground_approval_checkpoints", type_="unique")


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM foreground_approval_checkpoints WHERE predecessor_job_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Retain foreground successor history; disable new admission and keep compatible readers';
        END IF;
    END $$""")
    op.create_unique_constraint(
        "foreground_approval_checkpoints_run_id_key", "foreground_approval_checkpoints", ["run_id"]
    )
    op.drop_index("ix_foreground_approval_run", table_name="foreground_approval_checkpoints")
    op.drop_index("uq_foreground_approval_initial_run", table_name="foreground_approval_checkpoints")
    op.drop_constraint("foreground_approval_successor_not_self", "foreground_approval_checkpoints", type_="check")
    op.drop_constraint("uq_foreground_approval_successor", "foreground_approval_checkpoints", type_="unique")
    op.drop_constraint("fk_foreground_approval_predecessor", "foreground_approval_checkpoints", type_="foreignkey")
    op.drop_column("foreground_approval_checkpoints", "predecessor_job_id")
