"""Disciplinary cases: widen the severity CHECK to include ``moderate`` (importer fix 3, ruling M1).

Additive: ``ck_hr_cases_severity`` becomes ``severity IN ('minor','moderate','major','gross')``. v1 records a
MODERATE severity (11 cases on the 7-Dec snapshot) that has no exact v2 value; mapping it to minor or major would
rewrite an employee's disciplinary record. Existing rows all satisfy the wider predicate. No grant, trigger or other
constraint changes.

Downgrade refuses while any case holds ``moderate``.

Revision chain: e2_0041_ar_hold_admissions -> this revision.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "e2_0042_case_severity_moderate"
down_revision = "e2_0041_ar_hold_admissions"
branch_labels = None
depends_on = None

_TABLE = "hr_disciplinary_cases"
_CK = "ck_hr_cases_severity"


def upgrade() -> None:
    op.drop_constraint(_CK, _TABLE, type_="check")
    op.create_check_constraint(_CK, _TABLE, "severity IN ('minor','moderate','major','gross')")


def downgrade() -> None:
    found = op.get_bind().execute(sa.text("SELECT 1 FROM hr_disciplinary_cases WHERE severity = 'moderate' LIMIT 1"))
    if found.first() is not None:
        raise RuntimeError("refusing to downgrade: disciplinary cases with severity moderate exist")
    op.drop_constraint(_CK, _TABLE, type_="check")
    op.create_check_constraint(_CK, _TABLE, "severity IN ('minor','major','gross')")
