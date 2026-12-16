"""Held-balance evidence: one immutable ERP row per held account Billing admitted after the seal (C5).

One additive table, `erp_ar_opening_hold_admissions` (RLS forced, tenant policy). Held accounts (ruling L-5) are a
second population, disjoint from `erp_ar_opening_admissions`; the holdings anchor and per-account positions read both.

Posture, mirroring e2_0029 (and the e2_0038 grant lines):
- `REVOKE ALL FROM PUBLIC, app_user, platform_api`, then `GRANT SELECT TO app_user` (the mapper reads it); the runtime
  role gets no write.
- Triggers refuse UPDATE, DELETE and TRUNCATE even for the owner role (append-only).
- INSERT is by the operator/migration session after `RESET ROLE`, in the same transaction as Billing's hold admission
  (`admit-holds`), exactly as for the originals. NOTHING is granted to the restricted opening writer
  `erp_billing_opening_writer`: this migration does not touch that role, its privileges or any membership. The
  writer's hold-audit grant (`HOLD_ADMISSION_PRIVILEGES`) stays a separate, reviewed decision.

The downgrade refuses while any row exists (it is the evidence of what the hold admissions carried).

Revision chain: e2_0039_ar_opening_writer_a17 -> this. e2_0040 stays reserved for the separate writer grant.
"""

from __future__ import annotations

# All identifiers are closed literals (the table names of this package).
# ruff: noqa: S608
import sqlalchemy as sa
from alembic import op

from erp_v2.importer.ar_opening_models import HOLD_TABLE

revision = "e2_0041_ar_hold_admissions"
down_revision = "e2_0039_ar_opening_writer_a17"
branch_labels = None
depends_on = None

_SHA = "'^[0-9a-f]{64}$'"


def upgrade() -> None:
    t = HOLD_TABLE
    op.create_table(
        t,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("source_account_key", sa.String(255), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("billing_account_id", sa.Uuid(), nullable=False),
        sa.Column("billing_receipt_id", sa.Uuid(), nullable=False),
        sa.Column("posting_group_id", sa.Uuid(), nullable=False),
        sa.Column("window_id", sa.Uuid(), nullable=False),
        sa.Column("plan_sha256", sa.String(64), nullable=False),
        sa.Column("census_sha256", sa.String(64), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("manifest_fingerprint", sa.String(64), nullable=False),
        sa.Column("plan_command_digest", sa.String(64), nullable=False),
        sa.Column("command_digest", sa.String(64), nullable=False),
        sa.Column("disposition_digest", sa.String(71), nullable=False),
        sa.Column("receivable_minor", sa.BigInteger(), nullable=False),
        sa.Column("credit_minor", sa.BigInteger(), nullable=False),
        sa.Column("applied_by", sa.String(120), nullable=False),
        sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", "billing_account_id", name=f"uq_{t}_account"),
        sa.UniqueConstraint("tenant_id", "billing_receipt_id", name=f"uq_{t}_receipt"),
        sa.CheckConstraint("length(btrim(source_account_key)) > 0", name=f"ck_{t}_key"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name=f"ck_{t}_currency"),
        sa.CheckConstraint(f"plan_command_digest ~ {_SHA}", name=f"ck_{t}_plan_command_digest"),
        sa.CheckConstraint(f"command_digest ~ {_SHA}", name=f"ck_{t}_command_digest"),
        sa.CheckConstraint("disposition_digest ~ '^sha256:[0-9a-f]{64}$'", name=f"ck_{t}_disposition"),
        sa.CheckConstraint(f"manifest_fingerprint ~ {_SHA}", name=f"ck_{t}_manifest"),
        sa.CheckConstraint(f"census_sha256 ~ {_SHA}", name=f"ck_{t}_census"),
        sa.CheckConstraint(f"snapshot_sha256 ~ {_SHA}", name=f"ck_{t}_snapshot"),
        sa.CheckConstraint(f"plan_sha256 ~ {_SHA}", name=f"ck_{t}_plan"),
    )
    op.execute(f"ALTER TABLE public.{t} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{t} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {t}_tenant_isolation ON public.{t} "
        "USING (tenant_id = public.app_current_tenant_id()) "
        "WITH CHECK (tenant_id = public.app_current_tenant_id())"
    )
    op.execute(
        f"""
        CREATE FUNCTION public.{t}_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'AR opening hold admission evidence is immutable'
                USING ERRCODE = 'integrity_constraint_violation';
        END
        $$
        """
    )
    op.execute(
        f"CREATE TRIGGER {t}_guard BEFORE UPDATE OR DELETE ON public.{t} "
        f"FOR EACH ROW EXECUTE FUNCTION public.{t}_guard()"
    )
    # The append-only rule also holds against TRUNCATE (as e2_0030); an emptied table would pass the downgrade guard.
    op.execute(
        f"CREATE FUNCTION public.{t}_no_truncate() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'AR opening hold admission evidence is immutable' "
        "USING ERRCODE = 'integrity_constraint_violation'; END $$"
    )
    op.execute(
        f"CREATE TRIGGER {t}_no_truncate BEFORE TRUNCATE ON public.{t} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION public.{t}_no_truncate()"
    )
    op.execute(f"REVOKE ALL ON public.{t} FROM PUBLIC, app_user, platform_api")
    op.execute(f"GRANT SELECT ON public.{t} TO app_user")


def downgrade() -> None:
    t = HOLD_TABLE
    exists = op.get_bind().execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{t})")).scalar()
    if exists:
        raise RuntimeError(f"refusing to drop {t}: AR opening hold admission evidence exists")
    op.drop_table(t)
    op.execute(f"DROP FUNCTION IF EXISTS public.{t}_guard()")
    op.execute(f"DROP FUNCTION IF EXISTS public.{t}_no_truncate()")
