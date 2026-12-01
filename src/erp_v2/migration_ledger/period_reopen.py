"""The one governed reopen of a SOFT_CLOSED period: the migration opening apply (B11).

Kept OUT of ``erp_v2.journals.service`` on purpose: that service never exposes a period reopen, so no manual-journal
or web door can reach one. The only caller is ``opening.apply_opening`` (a test pins that with an AST scan), inside its
savepoint, which re-closes the period in the same transaction (``soft_close_period`` clears the token). A failure
anywhere rolls the reopen back with everything else, so a period is never left REOPENED.

The door enforces its own scope, not its caller: it reopens only the single non-adjustment period that contains the
opening's as-of date, only while it is SOFT_CLOSED, and only while no opening is posted for the tenant.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

import sqlalchemy as sa
from dotmac_accounting import service as accounting
from dotmac_accounting.contracts import PeriodStatus
from dotmac_accounting.models import FiscalPeriod
from dotmac_kernel.audit import write_audit_event
from dotmac_kernel.cache import TenantScope
from dotmac_kernel.models import Party
from sqlalchemy.orm import Session

from erp_v2.journals import service as journals
from erp_v2.migration_ledger import models as m
from erp_v2.migration_ledger.common import refuse, text


def reopen_for_opening(
    db: Session,
    *,
    tenant_id: UUID,
    as_of: date,
    actor: UUID,
    approval_reference: str,
    now: datetime | None = None,
) -> tuple[UUID, UUID]:
    """SOFT_CLOSED -> REOPENED for the period containing ``as_of`` with ERP's ``erp.period.reopened`` audit event.
    Returns ``(period_id, reopen token)`` for the caller's own ``post_journal(reopen_token=...)`` in the SAME
    transaction. The token is never audited here."""
    moment = now or datetime.now(UTC)
    approval = text(approval_reference, "approval_reference_required", 255)
    if db.scalar(
        sa.select(sa.func.count())
        .select_from(m.OpeningJournal)
        .where(m.OpeningJournal.tenant_id == tenant_id, m.OpeningJournal.kind == m.KIND_OPENING)
    ):
        refuse("opening_period_reopen_after_opening")  # the door is once, and only before an opening exists
    periods = list(
        db.scalars(
            sa.select(FiscalPeriod).where(
                FiscalPeriod.tenant_id == tenant_id, FiscalPeriod.start_date <= as_of, FiscalPeriod.end_date >= as_of
            )
        )
    )
    if len(periods) != 1:
        refuse("period_missing")
    period = periods[0]
    if period.is_adjustment:
        refuse("opening_period_is_adjustment")
    if period.status != PeriodStatus.SOFT_CLOSED:
        refuse("opening_period_not_soft_closed")
    if (
        db.scalar(sa.select(Party.id).where(Party.id == actor, Party.tenant_id == tenant_id, Party.is_active.is_(True)))
        is None
    ):
        refuse("actor_invalid")
    why = f"FY opening (B-9r) as of {as_of.isoformat()}"
    try:
        with db.begin_nested():
            reopened = accounting.reopen_period(
                db,
                scope=TenantScope(tenant_id),
                period_id=period.id,
                actor_ref=str(actor),
                approval_reference=approval,
                reason=why,
                occurred_at=moment,
            )
            token = reopened.reopen_token
            if token is None:
                raise RuntimeError("the reopen issued no token")
            write_audit_event(
                db,
                tenant_id=tenant_id,
                actor_party_id=actor,
                actor_type="user",
                actor_id=str(actor),
                source_application=journals.SOURCE_APPLICATION,
                action=journals.AUDIT_PERIOD_REOPENED,
                entity_type="fiscal_period",
                entity_id=str(period.id),
                is_success=True,
                details={"name": reopened.name, "approval_reference": approval, "reason": why},
            )
            return period.id, token
    except journals._REFUSABLE as exc:
        raise journals.JournalRefused("accounting_refused", str(exc)) from exc
    except RuntimeError as exc:
        raise journals.JournalRefused("accounting_refused", str(exc)) from exc
