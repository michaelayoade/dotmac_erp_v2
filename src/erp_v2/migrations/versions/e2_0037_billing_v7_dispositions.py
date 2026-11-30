# ruff: noqa: E501, S608  (the SQL interpolates module-constant names and kind lists only, never input)
"""R8 PR-4b (plan 6A.2, F2/C3): let a V7 late debit or credit be recorded as SKIP, only behind its evidence row.

Recreates the e2_0031 postings guard with EXACTLY ONE predicate change. The new function is built from the CURRENT body
in ``pg_proc`` by replacing the one SKIP fragment (refusing unless that fragment occurs exactly once), so the rest of the
body is byte-identical to e2_0031 by construction. The SKIP rule becomes::

    (fact_version IN (4, 5) AND effect_kind IN (<the four opening kinds>))
    OR (fact_version = 7 AND effect_kind IN ('opening_late_debit_recorded', 'opening_late_credit_applied')
        AND EXISTS (evidence row of the same tenant and fact id whose kind is 'debit' / 'credit' per effect_kind))

``opening_late_item_reversed`` cannot SKIP, and NO_GL is unchanged. The runtime role's W4 INSERT therefore cannot record
a V7 SKIP without the evidence row, which only the migration role can write (e2_0036).

The downgrade restores the e2_0031 body and refuses while any V7 SKIP row exists.

Revision chain: e2_0036_billing_r8_vat -> this (the guard reads the evidence table e2_0036 creates).
"""

from __future__ import annotations

import hashlib

import sqlalchemy as sa
from alembic import op

revision = "e2_0037_billing_v7_dispositions"
down_revision = "e2_0036_billing_r8_vat"
branch_labels = None
depends_on = None

# FROZEN literals (nothing is imported from the models, which can change): this migration must mean the same forever.
_KINDS = (
    "'opening_cash_imported', 'opening_cash_import_reversed', 'opening_account_imported', "
    "'opening_account_import_reversed'"
)
OLD_FRAGMENT = f"NOT (NEW.fact_version IN (4, 5) AND NEW.effect_kind IN ({_KINDS}))"
NEW_FRAGMENT = (
    f"NOT ((NEW.fact_version IN (4, 5) AND NEW.effect_kind IN ({_KINDS})) "
    "OR (NEW.fact_version = 7 AND NEW.effect_kind IN ('opening_late_debit_recorded', 'opening_late_credit_applied') "
    "AND EXISTS (SELECT 1 FROM public.erp_billing_late_item_vat e WHERE e.tenant_id = NEW.tenant_id "
    "AND e.fact_id = NEW.fact_id AND e.kind = CASE NEW.effect_kind "
    "WHEN 'opening_late_debit_recorded' THEN 'debit' ELSE 'credit' END)))"
)
POSTINGS_TABLE = "erp_billing_fact_postings"
GUARD = "erp_billing_fact_postings_guard"
# sha256 of the e2_0031 guard body (``pg_proc.prosrc``) this migration replaces and restores. The upgrade REFUSES any
# other body (a drifted guard is never carried forward silently); the downgrade must reproduce exactly this body.
E2_0031_BODY_SHA256 = "c0e8c0c1d26c0a9f2cb668b37bd4886f571fced7d8519233df52e5d9d55de9e6"


def swap(body: str, old: str, new: str) -> str:
    if body.count(old) != 1:
        raise RuntimeError("the postings guard does not contain the expected SKIP fragment exactly once")
    return body.replace(old, new)


def _sha(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _rewrite(old: str, new: str, *, before: str | None, after: str | None) -> None:
    bind = op.get_bind()
    body = bind.execute(
        sa.text("SELECT prosrc FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace"),
        {"n": GUARD},
    ).scalar_one()
    if "$" in body:
        raise RuntimeError("unexpected dollar sign in the guard body")
    if before is not None and _sha(body) != before:
        raise RuntimeError("the postings guard is not the e2_0031 body this migration was written against")
    rewritten = swap(body, old, new)
    if after is not None and _sha(rewritten) != after:
        raise RuntimeError("the restored postings guard is not the e2_0031 body")
    op.execute(f"CREATE OR REPLACE FUNCTION public.{GUARD}() RETURNS trigger LANGUAGE plpgsql AS $${rewritten}$$")


def upgrade() -> None:
    _rewrite(OLD_FRAGMENT, NEW_FRAGMENT, before=E2_0031_BODY_SHA256, after=None)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM public.{POSTINGS_TABLE} WHERE fact_version = 7 AND disposition = 'SKIP')"
        )
    ).scalar():
        raise RuntimeError("refusing to restore the e2_0031 guard: V7 SKIP rows exist")
    _rewrite(NEW_FRAGMENT, OLD_FRAGMENT, before=None, after=E2_0031_BODY_SHA256)
