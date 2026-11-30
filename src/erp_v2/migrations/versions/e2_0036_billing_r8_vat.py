# ruff: noqa: E501, S608  (the SQL interpolates module-constant names and kind lists only, never input)
"""R8 PR-4b (plan 6A.2): the late-item VAT basis tables and the evidence table; origin ``late`` for VAT positions.

Three new tables, each append-only and written ONLY by a BYPASSRLS session role (the migration role: the F7 loader for
the two basis tables, the holdings release for the evidence table; the same guard pattern as e2_0033). FORCE RLS with the
tenant policy. ``REVOKE ALL FROM PUBLIC, app_user, platform_api`` then ``GRANT SELECT TO app_user``: the runtime mapper
VERIFIES the evidence (it SKIPs a V7 fact only when its evidence row exists, e2_0037) and the tie reads the bases. The
runtime role gets NO write on any of them.

One change to an existing object: the origin CHECK of ``erp_billing_vat_positions`` also allows ``'late'``. The position
guard function is NOT changed: a non-native insert already needs a BYPASSRLS session role, so the runtime role still
cannot create an opening or a late position.

W6b (needs Michael's explicit go at merge): this is the third writer of the VAT subledger.

The downgrade refuses while any row exists in the new tables or any ``late`` position exists.

Revision chain: e2_0035_customer_finance -> this. (Plan 6A.2 names the guard e2_0036 and the tables e2_0037; the guard
depends on the evidence table, so the two numbers are swapped: tables 0036, guard 0037.)
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from erp_v2.billing_gl.models import (
    BASIS_KINDS,
    EVIDENCE_KINDS,
    LATE_BASES_TABLE,
    LATE_EVIDENCE_TABLE,
    LATE_LOADS_TABLE,
    VAT_POSITIONS_TABLE,
)

revision = "e2_0036_billing_r8_vat"
down_revision = "e2_0035_customer_finance"
branch_labels = None
depends_on = None

_SHA = "{col} ~ '^[0-9a-f]{{64}}$'"
_BYPASS = "COALESCE((SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user), false)"


def _secure(table: str) -> None:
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
        "IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'late-item VAT rows are append-only' "
        "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
        f"IF NOT {_BYPASS} THEN "
        "RAISE EXCEPTION 'late-item VAT rows are written by the migration role only' "
        "USING ERRCODE = 'integrity_constraint_violation'; END IF; RETURN NEW; END $$"
    )
    op.execute(
        f"CREATE TRIGGER {table}_guard BEFORE INSERT OR UPDATE OR DELETE ON public.{table} "
        f"FOR EACH ROW EXECUTE FUNCTION public.{table}_guard()"
    )


def upgrade() -> None:
    op.drop_constraint(f"ck_{VAT_POSITIONS_TABLE}_origin", VAT_POSITIONS_TABLE, type_="check")
    op.create_check_constraint(
        f"ck_{VAT_POSITIONS_TABLE}_origin", VAT_POSITIONS_TABLE, "origin IN ('native', 'opening', 'late')"
    )

    op.create_table(
        LATE_LOADS_TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("extract_items_sha256", sa.String(64), nullable=False),
        sa.Column("late_file_sha256", sa.String(64), nullable=False),
        sa.Column("residue_sha256", sa.String(64), nullable=False),
        sa.Column("plan_sha256", sa.String(64), nullable=False),
        sa.Column("installation_id", sa.String(255), nullable=False),
        sa.Column("source_system", sa.String(120), nullable=False),
        sa.Column("residue_ar_unowned", sa.Numeric(20, 6), nullable=False),
        sa.Column("residue_reclass_mismatch", sa.Numeric(20, 6), nullable=False),
        sa.Column("residue_manual", sa.Numeric(20, 6), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.Column("loaded_by", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id", "generation", name=f"uq_{LATE_LOADS_TABLE}_generation"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{LATE_LOADS_TABLE}_tenant_id"),
        sa.CheckConstraint("generation >= 1", name=f"ck_{LATE_LOADS_TABLE}_generation"),
        sa.CheckConstraint(
            " AND ".join(
                _SHA.format(col=c)
                for c in ("extract_items_sha256", "late_file_sha256", "residue_sha256", "plan_sha256")
            ),
            name=f"ck_{LATE_LOADS_TABLE}_shas",
        ),
    )
    _secure(LATE_LOADS_TABLE)

    kinds = ", ".join(f"'{k}'" for k in BASIS_KINDS)
    op.create_table(
        LATE_BASES_TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("load_id", sa.Uuid(), nullable=False),
        sa.Column("basis_kind", sa.String(12), nullable=False),
        sa.Column("installation_id", sa.String(255), nullable=False),
        sa.Column("source_system", sa.String(120), nullable=False),
        sa.Column("legacy_key", sa.String(255), nullable=False),
        sa.Column("treatment_code", sa.String(80), nullable=False),
        sa.Column("total", sa.Numeric(20, 6), nullable=False),
        sa.Column("tax", sa.Numeric(20, 6), nullable=False),
        sa.Column("journal_1455", sa.Numeric(20, 6), nullable=False),
        sa.Column("reclass_total", sa.Numeric(20, 6), nullable=True),
        sa.Column("remainder", sa.Numeric(20, 6), nullable=True),
        sa.Column("deferred", sa.Numeric(20, 6), nullable=True),
        sa.Column("deferral_account_id", sa.Uuid(), nullable=True),
        sa.Column("current_account_id", sa.Uuid(), nullable=True),
        sa.Column("e38_reason", sa.String(80), nullable=True),
        sa.Column("finance_override_sha256", sa.String(64), nullable=True),
        sa.Column("legacy_ref", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["tenant_id", "load_id"], [f"{LATE_LOADS_TABLE}.tenant_id", f"{LATE_LOADS_TABLE}.id"]),
        sa.UniqueConstraint(
            "tenant_id",
            "basis_kind",
            "installation_id",
            "source_system",
            "legacy_key",
            "treatment_code",
            "load_id",
            name=f"uq_{LATE_BASES_TABLE}_key",
        ),
        sa.CheckConstraint(f"basis_kind IN ({kinds})", name=f"ck_{LATE_BASES_TABLE}_kind"),
        sa.CheckConstraint("total > 0 AND tax >= 0", name=f"ck_{LATE_BASES_TABLE}_amounts"),
        sa.CheckConstraint("(e38_reason IS NULL) = (deferred IS NOT NULL)", name=f"ck_{LATE_BASES_TABLE}_e38"),
        sa.CheckConstraint(
            "deferred IS NULL OR (deferred >= 0 AND deferred <= tax)", name=f"ck_{LATE_BASES_TABLE}_deferred"
        ),
        sa.CheckConstraint(
            "deferred IS NULL OR deferred = 0 OR (deferral_account_id IS NOT NULL AND current_account_id IS NOT NULL)",
            name=f"ck_{LATE_BASES_TABLE}_accounts",
        ),
        sa.CheckConstraint(
            "finance_override_sha256 IS NULL OR " + _SHA.format(col="finance_override_sha256"),
            name=f"ck_{LATE_BASES_TABLE}_override_sha",
        ),
        sa.CheckConstraint(
            "(basis_kind = 'late_invoice') = (remainder IS NOT NULL)", name=f"ck_{LATE_BASES_TABLE}_remainder"
        ),
    )
    op.create_index(
        f"ix_{LATE_BASES_TABLE}_lookup", LATE_BASES_TABLE, ["tenant_id", "basis_kind", "legacy_key", "treatment_code"]
    )
    _secure(LATE_BASES_TABLE)

    ev_kinds = ", ".join(f"'{k}'" for k in EVIDENCE_KINDS)
    op.create_table(
        LATE_EVIDENCE_TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("fact_id", sa.Uuid(), nullable=False),
        sa.Column("posting_group_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        sa.Column("legacy_key", sa.String(255), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("target_document_id", sa.Uuid(), nullable=True),
        sa.Column("basis_load_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(20, 6), nullable=False),
        sa.Column("source_total", sa.Numeric(20, 6), nullable=True),
        sa.Column("absorbed", sa.JSON(), nullable=False),
        sa.Column("closeout_journal_id", sa.Uuid(), nullable=True),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "basis_load_id"], [f"{LATE_LOADS_TABLE}.tenant_id", f"{LATE_LOADS_TABLE}.id"]
        ),
        sa.UniqueConstraint("tenant_id", "item_id", name=f"uq_{LATE_EVIDENCE_TABLE}_item"),
        sa.UniqueConstraint("tenant_id", "fact_id", name=f"uq_{LATE_EVIDENCE_TABLE}_fact"),
        sa.CheckConstraint(f"kind IN ({ev_kinds})", name=f"ck_{LATE_EVIDENCE_TABLE}_kind"),
        sa.CheckConstraint("amount > 0", name=f"ck_{LATE_EVIDENCE_TABLE}_amount"),
        sa.CheckConstraint(
            "(kind = 'debit' AND target_document_id IS NULL AND source_total IS NULL) OR "
            "(kind = 'credit' AND target_document_id IS NOT NULL AND source_total IS NOT NULL AND source_total >= amount)",
            name=f"ck_{LATE_EVIDENCE_TABLE}_shape",
        ),
        sa.CheckConstraint(_SHA.format(col="evidence_sha256"), name=f"ck_{LATE_EVIDENCE_TABLE}_sha"),
    )
    op.create_index(f"ix_{LATE_EVIDENCE_TABLE}_key", LATE_EVIDENCE_TABLE, ["tenant_id", "kind", "legacy_key"])
    _secure(LATE_EVIDENCE_TABLE)


def downgrade() -> None:
    bind = op.get_bind()
    for table in (LATE_EVIDENCE_TABLE, LATE_BASES_TABLE, LATE_LOADS_TABLE):
        if bind.execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{table})")).scalar():
            raise RuntimeError(f"refusing to drop {table}: late-item VAT evidence exists")
    if bind.execute(
        sa.text(f"SELECT EXISTS (SELECT 1 FROM public.{VAT_POSITIONS_TABLE} WHERE origin = 'late')")
    ).scalar():
        raise RuntimeError("refusing to narrow the origin check: late VAT positions exist")
    for table in (LATE_EVIDENCE_TABLE, LATE_BASES_TABLE, LATE_LOADS_TABLE):
        op.drop_table(table)
        op.execute(f"DROP FUNCTION IF EXISTS public.{table}_guard()")
    op.drop_constraint(f"ck_{VAT_POSITIONS_TABLE}_origin", VAT_POSITIONS_TABLE, type_="check")
    op.create_check_constraint(
        f"ck_{VAT_POSITIONS_TABLE}_origin", VAT_POSITIONS_TABLE, "origin IN ('native', 'opening')"
    )
