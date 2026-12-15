"""Extend only an active R5 opening writer to the Billing a17 posting projection."""

from __future__ import annotations

from alembic import op

from erp_v2.importer import ar_opening_role as guard
from erp_v2.importer.ar_opening_models import WRITER_ROLE

revision = "e2_0039_ar_opening_writer_a17"
down_revision = "e2_0038_billing_carried_bases"
branch_labels = None
depends_on = ("bi_0022_posting_projection",)


def upgrade() -> None:
    conn = op.get_bind()
    # F9 removes INSERT after seal. Never rebuild the role or reopen a closed writer.
    if ("table", "mod_billing.accounting_facts", "INSERT") not in guard.actual_privileges(conn):
        return
    guard.assert_exact_privileges(conn)
    op.execute(guard.projection_grant())
    guard.assert_exact_privileges(conn, expected=guard.expected_privileges(include_projection=True))


def downgrade() -> None:
    op.execute(f"REVOKE SELECT, INSERT ON mod_billing.posting_consequences FROM {WRITER_ROLE}")
