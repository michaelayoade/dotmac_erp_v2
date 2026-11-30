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

import sqlalchemy as sa
from alembic import op

from erp_v2.billing_gl.models import LATE_EVIDENCE_TABLE, OPENING_SKIP_KINDS, POSTINGS_TABLE

revision = "e2_0037_billing_v7_dispositions"
down_revision = "e2_0036_billing_r8_vat"
branch_labels = None
depends_on = None

_KINDS = ", ".join(f"'{k}'" for k in OPENING_SKIP_KINDS)
OLD_FRAGMENT = f"NOT (NEW.fact_version IN (4, 5) AND NEW.effect_kind IN ({_KINDS}))"
NEW_FRAGMENT = (
    f"NOT ((NEW.fact_version IN (4, 5) AND NEW.effect_kind IN ({_KINDS})) "
    "OR (NEW.fact_version = 7 AND NEW.effect_kind IN ('opening_late_debit_recorded', 'opening_late_credit_applied') "
    f"AND EXISTS (SELECT 1 FROM public.{LATE_EVIDENCE_TABLE} e WHERE e.tenant_id = NEW.tenant_id "
    "AND e.fact_id = NEW.fact_id AND e.kind = CASE NEW.effect_kind "
    "WHEN 'opening_late_debit_recorded' THEN 'debit' ELSE 'credit' END)))"
)
GUARD = f"{POSTINGS_TABLE}_guard"


def swap(body: str, old: str, new: str) -> str:
    if body.count(old) != 1:
        raise RuntimeError("the postings guard does not contain the expected SKIP fragment exactly once")
    return body.replace(old, new)


def _rewrite(old: str, new: str) -> None:
    bind = op.get_bind()
    body = bind.execute(
        sa.text("SELECT prosrc FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace"),
        {"n": GUARD},
    ).scalar_one()
    if "$" in body:
        raise RuntimeError("unexpected dollar sign in the guard body")
    op.execute(
        f"CREATE OR REPLACE FUNCTION public.{GUARD}() RETURNS trigger LANGUAGE plpgsql AS $${swap(body, old, new)}$$"
    )


def upgrade() -> None:
    _rewrite(OLD_FRAGMENT, NEW_FRAGMENT)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            f"SELECT EXISTS (SELECT 1 FROM public.{POSTINGS_TABLE} WHERE fact_version = 7 AND disposition = 'SKIP')"
        )
    ).scalar():
        raise RuntimeError("refusing to restore the e2_0031 guard: V7 SKIP rows exist")
    _rewrite(NEW_FRAGMENT, OLD_FRAGMENT)
