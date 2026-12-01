# ruff: noqa: S608  (the SQL interpolates module-constant names only, never input)
"""R8 G2c: the sealed per-key carried VAT remainders (``erp_billing_vat_carried_bases``).

One additive table. A row per carried (legacy key, treatment): the GL 1455 ``remainder`` the extract's own exact tie
holds for it, and the ``deferred`` / E38 state ``vat-opening`` is meant to load. It is written once by the F7
``vat-late-bases`` loader (generation 1) and read by ``vat-tie``: the GL still holds a remainder for a carried document
that has no VAT position, and the tie names exactly that, per sealed key (never a free plug).

Same posture as the e2_0036 tables (W6b): FORCE RLS with the tenant policy; ``REVOKE ALL FROM PUBLIC, app_user,
platform_api`` then ``GRANT SELECT TO app_user`` (the tie reads it); a guard trigger allows INSERT only for a BYPASSRLS
session role and refuses UPDATE and DELETE (append-only). The runtime role gets no write.

The downgrade refuses while any row exists.

Revision chain: e2_0037_billing_v7_dispositions -> this.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from erp_v2.billing_gl.models import CARRIED_BASES_TABLE, LATE_LOADS_TABLE

revision = "e2_0038_billing_vat_carried_bases"
down_revision = "e2_0037_billing_v7_dispositions"
branch_labels = None
depends_on = None

_BYPASS = "COALESCE((SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user), false)"
_SHA = "finance_override_sha256 ~ '^[0-9a-f]{64}$'"


def upgrade() -> None:
    op.create_table(
        CARRIED_BASES_TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("load_id", sa.Uuid(), nullable=False),
        sa.Column("legacy_key", sa.String(255), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("treatment_code", sa.String(80), nullable=False),
        sa.Column("tax", sa.Numeric(20, 6), nullable=False),
        sa.Column("remainder", sa.Numeric(20, 6), nullable=False),
        sa.Column("deferred", sa.Numeric(20, 6), nullable=True),
        sa.Column("e38_reason", sa.String(80), nullable=True),
        sa.Column("finance_override_sha256", sa.String(64), nullable=True),
        sa.Column("deferral_account_id", sa.Uuid(), nullable=True),
        sa.Column("current_account_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id", "load_id"], [f"{LATE_LOADS_TABLE}.tenant_id", f"{LATE_LOADS_TABLE}.id"]),
        sa.UniqueConstraint("tenant_id", "document_id", "treatment_code", name=f"uq_{CARRIED_BASES_TABLE}_document"),
        sa.UniqueConstraint("tenant_id", "legacy_key", "treatment_code", name=f"uq_{CARRIED_BASES_TABLE}_key"),
        sa.CheckConstraint("tax >= 0", name=f"ck_{CARRIED_BASES_TABLE}_tax"),
        sa.CheckConstraint("(e38_reason IS NULL) = (deferred IS NOT NULL)", name=f"ck_{CARRIED_BASES_TABLE}_e38"),
        sa.CheckConstraint(
            "deferred IS NULL OR (deferred >= 0 AND deferred <= tax)", name=f"ck_{CARRIED_BASES_TABLE}_deferred"
        ),
        sa.CheckConstraint(f"finance_override_sha256 IS NULL OR {_SHA}", name=f"ck_{CARRIED_BASES_TABLE}_override_sha"),
    )
    op.create_index(f"ix_{CARRIED_BASES_TABLE}_load", CARRIED_BASES_TABLE, ["tenant_id", "load_id"])
    table = CARRIED_BASES_TABLE
    op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant_isolation ON public.{table} "
        "USING (tenant_id = public.app_current_tenant_id()) "
        "WITH CHECK (tenant_id = public.app_current_tenant_id())"
    )
    op.execute(f"REVOKE ALL ON public.{table} FROM PUBLIC, app_user, platform_api")
    op.execute(f"GRANT SELECT ON public.{table} TO app_user")
    op.execute(
        f"CREATE FUNCTION public.{table}_guard() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'carried VAT bases are append-only' "
        "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
        f"IF NOT {_BYPASS} THEN "
        "RAISE EXCEPTION 'carried VAT bases are written by the migration role only' "
        "USING ERRCODE = 'integrity_constraint_violation'; END IF; RETURN NEW; END $$"
    )
    op.execute(
        f"CREATE TRIGGER {table}_guard BEFORE INSERT OR UPDATE OR DELETE ON public.{table} "
        f"FOR EACH ROW EXECUTE FUNCTION public.{table}_guard()"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{CARRIED_BASES_TABLE})")).scalar():
        raise RuntimeError(f"refusing to drop {CARRIED_BASES_TABLE}: sealed carried VAT bases exist")
    op.drop_table(CARRIED_BASES_TABLE)
    op.execute(f"DROP FUNCTION IF EXISTS public.{CARRIED_BASES_TABLE}_guard()")
