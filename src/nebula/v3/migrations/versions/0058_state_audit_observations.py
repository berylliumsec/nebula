"""Durable observations of the state auditor (docs/design/state-verification.md).

``state_audit_observations`` keeps each claim the auditor could not prove (a
violation, or a proof it could not read), keyed by claim kind and entity. Its
grace runs from ``first_seen_at_ms``, which survives supervisor restarts, and
an observation is replaced only when its proof inputs change.

``state_audit_workers`` keeps the auditor's last reading of each execution
worker: the live project execution state its RPC reported and the worker's
unproven and unknown claim counts. Deployment status reads it next to the
process row.

Additive and rollback-safe: older releases never read these tables; downgrade
drops them.
"""

from alembic import op
import sqlalchemy as sa

revision = "0058_state_audit_observations"
down_revision = "0057_open_claim_rows"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "state_audit_observations",
        sa.Column("claim_kind", sa.String(40), primary_key=True),
        sa.Column("entity_id", sa.String(200), primary_key=True),
        sa.Column("project_id", sa.String(200), nullable=False),
        sa.Column("runtime_id", sa.String(200), nullable=True),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("proof_digest", sa.String(64), nullable=False),
        sa.Column("first_seen_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("last_seen_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("grace_ms", sa.BigInteger(), nullable=False),
        sa.Column("reported_at_ms", sa.BigInteger(), nullable=True),
        sa.Column("evidence", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_state_audit_observation_project",
        "state_audit_observations",
        ["project_id", "claim_kind"],
    )
    op.create_table(
        "state_audit_workers",
        sa.Column("runtime_id", sa.String(200), primary_key=True),
        sa.Column("project_id", sa.String(200), nullable=True),
        sa.Column("execution_state", sa.String(40), nullable=True),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("observed_at_ms", sa.BigInteger(), nullable=False),
        sa.Column("unproven", sa.Integer(), nullable=False),
        sa.Column("unknown", sa.Integer(), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("state_audit_workers")
    op.drop_index(
        "ix_state_audit_observation_project", table_name="state_audit_observations"
    )
    op.drop_table("state_audit_observations")
