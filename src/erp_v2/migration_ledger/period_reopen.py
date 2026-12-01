"""The one governed reopen of a SOFT_CLOSED period: the migration opening apply (B11).

Kept OUT of ``erp_v2.journals.service`` on purpose: that service never exposes a period reopen (a test pins it), so
no manual-journal or web door can reach one. This door is only called by ``opening.apply_opening``, inside its
savepoint, which re-closes the period in the same transaction (``soft_close_period`` clears the token). A failure
anywhere rolls the reopen back with everything else, so a period is never left REOPENED.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from dotmac_accounting import service as accounting
from dotmac_kernel.audit import write_audit_event
from dotmac_kernel.cache import TenantScope
from dotmac_kernel.models import Party
from sqlalchemy.orm import Session

from erp_v2.journals import service as journals
from erp_v2.migration_ledger.common import refuse, text

_REFUSABLE = journals._REFUSABLE


def reopen_for_opening(
    db: Session,
    *,
    tenant_id: UUID,
    period_id: UUID,
    actor: UUID,
    approval_reference: str,
    reason: str,
    now: datetime | None = None,
) -> UUID:
    """SOFT_CLOSED -> REOPENED with ERP's ``erp.period.reopened`` audit event; returns accounting's reopen token for
    the caller's own ``post_journal(reopen_token=...)`` in the SAME transaction. The token is never audited here."""
    moment = now or datetime.now(UTC)
    approval = text(approval_reference, "approval_reference_required", 255)
    why = text(reason, "reopen_reason_required", 2000)
    if (
        db.scalar(sa.select(Party.id).where(Party.id == actor, Party.tenant_id == tenant_id, Party.is_active.is_(True)))
        is None
    ):
        refuse("actor_invalid")
    try:
        with db.begin_nested():
            period = accounting.reopen_period(
                db,
                scope=TenantScope(tenant_id),
                period_id=period_id,
                actor_ref=str(actor),
                approval_reference=approval,
                reason=why,
                occurred_at=moment,
            )
            token = period.reopen_token
            if token is None:
                refuse("opening_period_reopen_refused", "no token")
            write_audit_event(
                db,
                tenant_id=tenant_id,
                actor_party_id=actor,
                actor_type="user",
                actor_id=str(actor),
                source_application=journals.SOURCE_APPLICATION,
                action=journals.AUDIT_PERIOD_REOPENED,
                entity_type="fiscal_period",
                entity_id=str(period_id),
                is_success=True,
                details={"name": period.name, "approval_reference": approval, "reason": why},
            )
            return token
    except _REFUSABLE as exc:
        raise journals.JournalRefused("accounting_refused", str(exc)) from exc
