"""Operator step: lock every fiscal period of ONE named fiscal year, through the existing governed lock.

Locking is irreversible (accounting never reopens a LOCKED period). So the step is dry-run by default, needs
``--apply`` AND ``ERP_MIGRATION_LEDGER_APPLY=1``, and REFUSES unless:

* the fiscal year (by code) exists exactly once and has at least one period;
* EVERY period of the year (adjustment periods included) is SOFT_CLOSED;
* the FY opening is posted: a provenance row of kind ``opening`` whose journal is POSTED and dated at the year end;
* the billing-facts check the lock runs per period is clear (the dry-run runs and reports it);
* ``--expect-periods N`` equals the period count and ``--approval-ref`` is given (both recorded on the year event
  and on each period event). DRAFT journals dated in the year are reported (they can never post once locked).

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
    """The FY opening is a POSTED journal dated at the year END (the import covered the whole year)."""
    from dotmac_accounting.contracts import JournalStatus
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
                JournalEntry.posting_date == year.end_date,
                JournalEntry.status == JournalStatus.POSTED,
            )
        )
    )


def _draft_journals(db: Session, tenant: UUID, year) -> int:
    """DRAFT journals dated in the year: once the year is locked they can never be posted (disclosed, not refused)."""
    from dotmac_accounting.contracts import JournalStatus
    from dotmac_accounting.models import JournalEntry

    return (
        db.scalar(
            sa.select(sa.func.count())
            .select_from(JournalEntry)
            .where(
                JournalEntry.tenant_id == tenant,
                JournalEntry.status == JournalStatus.DRAFT,
                JournalEntry.posting_date >= year.start_date,
                JournalEntry.posting_date <= year.end_date,
            )
        )
        or 0
    )


def check(db: Session, tenant: UUID, code: str, expect_periods: int | None = None, now=None) -> dict[str, Any]:
    """Read-only. Names and counts only; ``ready`` is true only when every refusal condition is clear, including the
    billing-facts check the lock itself runs per period."""
    from erp_v2.billing_gl.checks import facts_incomplete
    from erp_v2.journals import service as journals

    year, periods = _year_and_periods(db, tenant, code)
    statuses = Counter(p.status.value for p in periods)
    opening = _opening_posted_in(db, tenant, year)
    not_soft_closed = [p.name for p in periods if p.status.value != "SOFT_CLOSED"]
    facts = [p.name for p in periods if facts_incomplete(db, tenant, p.start_date, p.end_date, now=now)]
    pending = {p.name: n for p in periods if (n := journals.pending_manual_journals(db, tenant, p.id))}
    count_ok = expect_periods is None or expect_periods == len(periods)
    return {
        "fiscal_year": year.name,
        "fiscal_year_code": year.code,
        "periods": len(periods),
        "expected_periods": expect_periods,
        "period_count_matches": count_ok,
        "period_names": [p.name for p in periods],
        "status_counts": dict(sorted(statuses.items())),
        "not_soft_closed": not_soft_closed,
        "billing_facts_incomplete": facts,
        "pending_manual_journals": pending,  # reported only: the lock does not run this check
        "draft_journals_stranded": _draft_journals(db, tenant, year),  # reported only
        "opening_posted": opening,
        "ready": not not_soft_closed and not facts and opening and count_ok,
    }


def lock_fiscal_year(
    db: Session,
    tenant: UUID,
    code: str,
    actor: UUID,
    approval_reference: str,
    expect_periods: int,
    now=None,
) -> dict[str, Any]:
    """Lock every period of the year in one savepoint. Refuses (and writes nothing) unless ``check`` is ready.
    ``approval_reference`` and ``expect_periods`` are recorded on the year event and on each period event."""
    from erp_v2.journals import service as journals

    with db.begin_nested():
        facts = check(db, tenant, code, expect_periods, now)
        if not facts["period_count_matches"]:
            refuse("fiscal_year_period_count_differs")
        if facts["not_soft_closed"]:
            refuse("fiscal_year_period_not_soft_closed")
        if facts["billing_facts_incomplete"]:
            refuse("fiscal_year_billing_facts_incomplete")
        if not facts["opening_posted"]:
            refuse("fiscal_year_opening_not_posted")
        year, periods = _year_and_periods(db, tenant, code)
        try:
            for period in periods:
                journals.lock_period(
                    db, tenant_id=tenant, period_id=period.id, actor=actor, now=now, approval_ref=approval_reference
                )
            journals.audit_fiscal_year_locked(
                db,
                tenant_id=tenant,
                actor=actor,
                fiscal_year_id=year.id,
                name=year.name,
                periods=len(periods),
                approval_reference=approval_reference,
                expected_periods=expect_periods,
            )
        except journals.JournalRefused as exc:
            refuse("fiscal_year_lock_refused", exc.code)
    return {**facts, "locked": len(periods), "approval_reference": approval_reference, "ready": True}
