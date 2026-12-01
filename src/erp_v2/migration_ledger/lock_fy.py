"""Operator step: lock every fiscal period of ONE named fiscal year, through the existing governed lock.

Locking is irreversible (accounting never reopens a LOCKED period). So the step is dry-run by default, needs
``--apply`` AND ``ERP_MIGRATION_LEDGER_APPLY=1``, and REFUSES unless:

* the fiscal year (by code) exists exactly once and has at least one period;
* EVERY period of the year (adjustment periods included) is SOFT_CLOSED;
* the FY opening is posted (a provenance row of kind ``opening`` whose journal is dated inside the year).

Apply locks all periods inside one SAVEPOINT through ``erp_v2.journals.service.lock_period`` (the same function the
``POST /finance/periods/{id}/lock`` route calls, with its billing-facts check and ``erp.period.locked`` audit event),
then writes one ``erp.fiscal_year.locked`` audit event. Any failure rolls every lock back. Output: names and
counts only.
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from erp_v2.migration_ledger import models as m
from erp_v2.migration_ledger.common import refuse


def _year_and_periods(db: Session, tenant: UUID, code: str):
    from dotmac_accounting.models import FiscalPeriod, FiscalYear

    years = list(db.scalars(sa.select(FiscalYear).where(FiscalYear.tenant_id == tenant, FiscalYear.code == code)))
    if len(years) != 1:
        refuse("fiscal_year_not_found")
    year = years[0]
    periods = list(
        db.scalars(
            sa.select(FiscalPeriod)
            .where(FiscalPeriod.tenant_id == tenant, FiscalPeriod.fiscal_year_id == year.id)
            .order_by(FiscalPeriod.start_date, FiscalPeriod.period_number)
        )
    )
    if not periods:
        refuse("fiscal_year_has_no_periods")
    return year, periods


def _opening_posted_in(db: Session, tenant: UUID, year) -> bool:
    from dotmac_accounting.models import JournalEntry

    return bool(
        db.scalar(
            sa.select(sa.func.count())
            .select_from(m.OpeningJournal)
            .join(
                JournalEntry,
                (JournalEntry.tenant_id == m.OpeningJournal.tenant_id)
                & (JournalEntry.id == m.OpeningJournal.journal_id),
            )
            .where(
                m.OpeningJournal.tenant_id == tenant,
                m.OpeningJournal.kind == m.KIND_OPENING,
                JournalEntry.posting_date >= year.start_date,
                JournalEntry.posting_date <= year.end_date,
            )
        )
    )


def check(db: Session, tenant: UUID, code: str) -> dict[str, Any]:
    """Read-only. Names and counts only; ``ready`` is true only when every refusal condition is clear."""
    year, periods = _year_and_periods(db, tenant, code)
    statuses = Counter(p.status.value for p in periods)
    opening = _opening_posted_in(db, tenant, year)
    not_soft_closed = [p.name for p in periods if p.status.value != "SOFT_CLOSED"]
    return {
        "fiscal_year": year.name,
        "fiscal_year_code": year.code,
        "periods": len(periods),
        "period_names": [p.name for p in periods],
        "status_counts": dict(sorted(statuses.items())),
        "not_soft_closed": not_soft_closed,
        "opening_posted": opening,
        "ready": not not_soft_closed and opening,
    }


def lock_fiscal_year(
    db: Session, tenant: UUID, code: str, actor: UUID, approval_reference: str, now=None
) -> dict[str, Any]:
    """Lock every period of the year in one savepoint. Refuses (and writes nothing) unless ``check`` is ready."""
    from erp_v2.journals import service as journals

    with db.begin_nested():
        facts = check(db, tenant, code)
        if facts["not_soft_closed"]:
            refuse("fiscal_year_period_not_soft_closed")
        if not facts["opening_posted"]:
            refuse("fiscal_year_opening_not_posted")
        year, periods = _year_and_periods(db, tenant, code)
        try:
            for period in periods:
                journals.lock_period(db, tenant_id=tenant, period_id=period.id, actor=actor, now=now)
            journals.audit_fiscal_year_locked(
                db,
                tenant_id=tenant,
                actor=actor,
                fiscal_year_id=year.id,
                name=year.name,
                periods=len(periods),
                approval_reference=approval_reference,
            )
        except journals.JournalRefused as exc:
            refuse("fiscal_year_lock_refused", exc.code)
    return {**facts, "locked": len(periods), "ready": True}
