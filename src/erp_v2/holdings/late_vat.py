# ruff: noqa: E501
"""R8 PR-4b (plan 6A.4): the VAT side of a recorded opening late item, written in the holdings release transaction.

Called ONLY from ``late_adapter.OpeningLateItemAdapter`` (a test greps). Everything here runs as the MIGRATION role
(the holdings CLI is ``MIGRATION_DATABASE_URL`` only), inside the release's REPEATABLE READ transaction, so the late item,
its VAT positions and movements, the evidence row and any close-out journal commit together or not at all.

* A late DEBIT creates the document's output-VAT positions (origin ``late``) from the loaded basis (D_k from the F7
  loader, ``open_initial`` = the debit amount) with their opening ``defer`` movements (fact_version 0, no journal).
* A late CREDIT absorbs its pro-rata share of the legacy credit note's 1455 into R_k as a SUBLEDGER-ONLY movement (no
  journal: the legacy GL already holds the note's 1455 debit under its own id, C2), reduces the target's open amount and,
  when it closes the document, posts the one close-out journal ``late_item_vat_closeout`` (Dr 1455 / Cr 1440).
* Every refusal that can be known BEFORE the item is recorded is made in ``preview_*`` (no database write).

Concurrency: ``lock_keys`` names the advisory locks the release takes on a DEDICATED connection BEFORE its snapshot
(``release.release``), the same keys the mapper takes through ``vat_plan.load_doc``. A lock taken inside a
REPEATABLE READ transaction would be granted after the snapshot and the positions read would be stale.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid5

import sqlalchemy as sa
from dotmac_billing import get_accounting_fact_v7, get_document_exposure
from dotmac_billing.models import AccountingFact, BillingDocument
from dotmac_kernel.cache import TenantScope
from sqlalchemy.orm import Session

from erp_v2.billing_gl import late_bases, vat, vat_plan
from erp_v2.billing_gl.models import (
    BASIS_CREDIT_NOTE,
    BASIS_LATE_INVOICE,
    EVIDENCE_CREDIT,
    EVIDENCE_DEBIT,
    ORIGIN_LATE,
    LateBasis,
    LateItemVat,
    VatMovement,
    VatPosition,
)
from erp_v2.holdings import posting
from erp_v2.holdings.errors import refuse
from erp_v2.holdings.models import KIND_LATE_VAT_CLOSEOUT, LATE_VAT_NS, late_closeout_document_id
from erp_v2.migration_ledger.common import canonical_sha, fmt

ZERO: Final = Decimal(0)
REF_PREFIX: Final = "late:"
CLOSEOUT_REF: Final = "closeout:late:"
SOURCE_PREFIX: Final = "opening-late-item:"  # the V7 source_ref prefix the position's source repeats


@dataclass(frozen=True, slots=True)
class Written:
    """What a recorded item wrote, for the receipt."""

    evidence_sha256: str
    fact_id: UUID
    closeout_journal_id: UUID | None


def movement_fact_id(item_id: UUID, treatment: str | None = None) -> UUID:
    return uuid5(LATE_VAT_NS, f"late:{item_id}" + ("" if treatment is None else f":{treatment}"))


def lock_keys(tenant: UUID, command: Mapping[str, Any]) -> list[str]:
    """Advisory-lock keys of a raw owner command, from its text only (no database): a credit locks its target
    document's VAT state and its credit note's cumulative shares. A debit locks nothing (its document does not exist)."""
    if command.get("kind") != "credit":
        return []
    keys: list[str] = []
    try:
        keys.append(vat_plan.vat_lock_key(tenant, UUID(str(command["target_document_id"]))))
        source = command["source"]
        keys.append(f"erp.vat.cn:{tenant}:{source['installation_id']}:{source['source_system']}:{source['key']}")
    except (KeyError, TypeError, ValueError):
        return []
    return sorted(keys)


# ---------------------------------------------------------------------------------------------------- basis


def _usable(rows: dict[str, LateBasis]) -> dict[str, LateBasis]:
    if not rows:
        refuse("late_vat_basis_missing")
    for row in rows.values():
        if row.deferred is None:
            refuse(f"late_vat_basis_e38:{row.e38_reason}"[:80])
    # G2: an overridden key must still hold exactly what the legacy GL holds, per deferral account; computed from the
    # basis rows themselves (not from any recorded counts), before anything is written
    if late_bases.balance_differences(late_bases.effective_override_rows(list(rows.values()))):
        refuse("late_override_difference_nonzero", "the overridden deferral differs from the legacy GL amount")
    return rows


def _namespace(source) -> tuple[str, str]:
    return source.installation_id, source.source_system


def _functional(db: Session, tenant: UUID) -> str:
    from erp_v2.journals.policy import functional_currency

    return functional_currency(db, tenant)


def _check_currency(db: Session, tenant: UUID, amount) -> None:
    if amount.currency.code != _functional(db, tenant):
        refuse("late_fx_unsupported", "late items are functional-currency only")


# --------------------------------------------------------------------------------------------- previews


def preview_debit(db: Session, tenant: UUID, typed) -> dict[str, LateBasis]:
    """Refusals knowable before recording: no or E38 basis, and a command that disagrees with the loaded basis.

    The vocabularies ARE one: a snapshot's ``treatment_code`` and the basis ``treatment_code`` are both the
    ``billing_gl.tax_accounts`` keys (native positions are keyed by Billing's treatment code, and the loader admits only
    those keys), so the check is EXACT: the grand total equals the basis invoice total and the non-zero tax per
    treatment equals the basis non-zero tax per treatment (a swapped or re-coded split would leave ERP's positions on one
    treatment and Billing's document on another)."""
    _check_currency(db, tenant, typed.amount)
    rows = _usable(late_bases.effective(db, tenant, BASIS_LATE_INVOICE, *_namespace(typed.source), typed.source.key))
    total = {Decimal(r.total) for r in rows.values()}
    if total != {typed.original.grand_total.amount}:
        refuse("late_debit_tax_disagrees", "the command's grand total differs from the loaded basis")
    command_tax: dict[str, Decimal] = {}
    for snapshot in typed.original.tax_snapshots:
        command_tax[snapshot.treatment_code] = (
            command_tax.get(snapshot.treatment_code, ZERO) + snapshot.tax_amount.amount
        )
    basis_tax = {t: Decimal(r.tax) for t, r in rows.items()}
    if {t: v for t, v in command_tax.items() if v != 0} != {t: v for t, v in basis_tax.items() if v != 0}:
        refuse("late_debit_tax_disagrees", "the command's tax per treatment differs from the loaded basis")
    return rows


def _prior_credits(db: Session, tenant: UUID, key: str) -> tuple[Decimal, dict[str, Decimal]]:
    rows = list(
        db.scalars(
            sa.select(LateItemVat).where(
                LateItemVat.tenant_id == tenant, LateItemVat.kind == EVIDENCE_CREDIT, LateItemVat.legacy_key == key
            )
        )
    )
    shares: dict[str, Decimal] = {}
    for row in rows:
        for treatment, amount in (row.absorbed or {}).items():
            shares[treatment] = shares.get(treatment, ZERO) + Decimal(amount)
    return sum((Decimal(r.amount) for r in rows), ZERO), shares


def credit_shares(
    db: Session, tenant: UUID, typed, planned: tuple[Decimal, Mapping[str, Decimal]] | None = None
) -> tuple[dict[str, Decimal], dict[str, LateBasis]]:
    """``planned``: (amount, shares per treatment) of earlier credits of the SAME note that are planned but not yet
    recorded (``late-commands plan`` with a split credit); the release itself never passes it."""
    rows = _usable(late_bases.effective(db, tenant, BASIS_CREDIT_NOTE, *_namespace(typed.source), typed.source.key))
    if {Decimal(r.total) for r in rows.values()} != {typed.source_total.amount}:
        # Billing pins every sibling credit to the FIRST command's source_total; nothing else ties it to the legacy note.
        refuse("late_credit_source_total_differs", "the declared note total differs from the loaded legacy note")
    prior_amount, prior_shares = _prior_credits(db, tenant, typed.source.key)
    if planned is not None:
        prior_amount += planned[0]
        prior_shares = {
            t: prior_shares.get(t, ZERO) + planned[1].get(t, ZERO) for t in set(prior_shares) | set(planned[1])
        }
    try:
        taken = vat.shares(
            {t: Decimal(r.deferred) for t, r in rows.items()},
            typed.amount.amount,
            typed.source_total.amount,
            prior_amount,
            prior_shares,
            typed.amount.currency.minor_units,
        )
    except vat.VatRefused as exc:
        refuse(exc.code)
    return taken, rows


def _target_state(db: Session, tenant: UUID, target: UUID, taken: dict[str, Decimal], amount: Decimal):
    """The target's VAT state (``lock=False``: the release holds the lock) and the moves a credit would write."""
    document = db.scalar(
        sa.select(BillingDocument).where(BillingDocument.tenant_id == tenant, BillingDocument.id == target)
    )
    if document is None:
        refuse("late_target_unresolved")
    doc = vat_plan.load_doc(db, tenant, target, lock=False)
    if doc is None:
        if Decimal(document.tax_total) != 0:
            refuse("vat_position_missing")  # a taxed target with no position: never guessed
        if any(share != 0 for share in taken.values()):
            refuse("late_credit_treatment_not_on_target")
        return None, ()
    ref, tag = f"{REF_PREFIX}preview", f"{CLOSEOUT_REF}preview"
    try:
        moves = vat.absorb(doc, taken, amount, ref, tag)
        vat.apply(doc, moves)
    except vat.VatRefused as exc:
        refuse(exc.code)
    return doc, moves


def preview_credit(db: Session, tenant: UUID, typed) -> dict[str, Decimal]:
    _check_currency(db, tenant, typed.amount)
    taken, _ = credit_shares(db, tenant, typed)
    _target_state(db, tenant, typed.target_document_id, taken, typed.amount.amount)
    return taken


# ------------------------------------------------------------------------------------------------ writes


def _fact_of(db: Session, tenant: UUID, item) -> UUID:
    """The V7 fact id of a just-recorded item: its posting group's V7 accounting fact, read back and cross-checked."""
    fact_id = db.scalar(
        sa.select(AccountingFact.id).where(
            AccountingFact.tenant_id == tenant,
            AccountingFact.posting_group_id == item.posting_group_id,
            AccountingFact.fact_version == 7,
        )
    )
    if fact_id is None:
        refuse("late_fact_unresolved")
    fact = get_accounting_fact_v7(db, scope=TenantScope(tenant), fact_id=fact_id)
    if fact.item.item_id != item.item_id or fact.item.document_id != item.document_id:
        refuse("late_fact_mismatch")
    return fact_id


def _evidence(db: Session, tenant: UUID, item, kind: str, typed, basis_load: UUID, absorbed, closeout) -> Written:
    fact_id = _fact_of(db, tenant, item)
    amount = typed.amount.amount
    body = {
        "item_id": str(item.item_id),
        "fact_id": str(fact_id),
        "kind": kind,
        "legacy_key": typed.source.key,
        "document_id": str(item.document_id),
        "target_document_id": None if kind == EVIDENCE_DEBIT else str(typed.target_document_id),
        "basis_load_id": str(basis_load),
        "amount": fmt(amount),
        "absorbed": {t: fmt(a) for t, a in sorted(absorbed.items()) if a != 0},
        "closeout_journal_id": None if closeout is None else str(closeout),
    }
    sha = canonical_sha(body)
    db.add(
        LateItemVat(
            tenant_id=tenant,
            item_id=item.item_id,
            fact_id=fact_id,
            posting_group_id=item.posting_group_id,
            kind=kind,
            legacy_key=typed.source.key,
            document_id=item.document_id,
            target_document_id=None if kind == EVIDENCE_DEBIT else typed.target_document_id,
            basis_load_id=basis_load,
            amount=amount,
            source_total=None if kind == EVIDENCE_DEBIT else typed.source_total.amount,
            absorbed=body["absorbed"],
            closeout_journal_id=closeout,
            evidence_sha256=sha,
        )
    )
    db.flush()
    return Written(sha, fact_id, closeout)


def _newest_load(db: Session, tenant: UUID, rows: dict[str, LateBasis]) -> UUID:
    """The basis load the evidence names: the highest generation among the loads the key's effective rows come from."""
    generation = {load.id: load.generation for load in late_bases.loads(db, tenant)}
    return max((r.load_id for r in rows.values()), key=lambda load_id: generation[load_id])


def _add_movement(db: Session, tenant: UUID, position: UUID, fact_id: UUID, move: vat.Move, journal: UUID | None):
    db.add(
        VatMovement(
            tenant_id=tenant,
            position_id=position,
            fact_id=fact_id,
            fact_version=0,
            kind=move.kind,
            deferral_delta=move.deferral_delta,
            current_delta=move.current_delta,
            open_delta=move.open_delta,
            carrier=move.carrier,
            allocation_ref=move.allocation_ref,
            journal_id=journal,
        )
    )
    db.flush()  # one row at a time: the movement guard sees every earlier row


def record_debit(db: Session, tenant: UUID, typed, item, rows: dict[str, LateBasis]) -> Written:
    """Positions and opening ``defer`` movements of a recorded debit, then the evidence row."""
    exposure = get_document_exposure(db, scope=TenantScope(tenant), document_id=item.document_id)
    if Decimal(exposure.collectible_receivable.amount) != typed.amount.amount:
        refuse("late_debit_exposure_mismatch")
    amount = typed.amount.amount
    for treatment, row in sorted(rows.items()):
        deferred = Decimal(row.deferred)
        position = VatPosition(
            tenant_id=tenant,
            document_id=item.document_id,
            treatment_code=treatment,
            deferral_account_id=row.deferral_account_id if deferred != 0 else None,
            current_account_id=row.current_account_id if deferred != 0 else None,
            origin=ORIGIN_LATE,
            total=Decimal(row.total),
            deferred=deferred,
            open_initial=amount,
            source=f"{SOURCE_PREFIX}{item.item_id}",
        )
        db.add(position)
        db.flush()
        _add_movement(
            db, tenant, position.id, movement_fact_id(item.item_id, treatment),
            vat.Move(treatment, "defer", deferred, ZERO, ZERO, False, "late"), None,
        )  # fmt: skip
    return _evidence(db, tenant, item, EVIDENCE_DEBIT, typed, _newest_load(db, tenant, rows), {}, None)


def record_credit(
    db: Session, tenant: UUID, typed, item, taken: dict[str, Decimal], rows: dict[str, LateBasis], ctx
) -> Written:
    """The absorbed shares and open reduction of a recorded credit, the close-out journal when it closes the target,
    then the evidence row. ``taken`` was computed (and checked) by ``preview_credit`` from the same locked state."""
    amount = typed.amount.amount
    doc, moves = _target_state(db, tenant, typed.target_document_id, taken, amount)
    fact_id = movement_fact_id(item.item_id)
    closeout = None
    if doc is not None:
        ref, tag = f"{REF_PREFIX}{item.item_id}", f"{CLOSEOUT_REF}{item.item_id}"
        moves = vat.absorb(vat_plan.load_doc(db, tenant, typed.target_document_id, lock=False), taken, amount, ref, tag)
        by_treatment = {
            p.treatment_code: p.id
            for p in db.scalars(
                sa.select(VatPosition).where(
                    VatPosition.tenant_id == tenant, VatPosition.document_id == typed.target_document_id
                )
            )
        }
        for move in (m for m in moves if m.kind == "credit_reduce"):
            _add_movement(db, tenant, by_treatment[move.treatment], fact_id, move, None)
        closeouts = tuple(m for m in moves if m.kind == "closeout")
        if closeouts:
            closeout = _post_closeout(db, tenant, typed, item, doc, closeouts, ctx)
            for move in closeouts:
                _add_movement(db, tenant, by_treatment[move.treatment], fact_id, move, closeout)
    return _evidence(db, tenant, item, EVIDENCE_CREDIT, typed, _newest_load(db, tenant, rows), taken, closeout)


def _post_closeout(db: Session, tenant: UUID, typed, item, doc: vat.DocVat, closeouts, ctx) -> UUID:
    from erp_v2.holdings import plan as planning

    lines = []
    for account, signed in vat.lines(closeouts, doc):  # signed: Cr positive, Dr negative
        lines.append(
            posting.Line(account, ZERO, signed, "late item VAT close-out")
            if signed > 0
            else posting.Line(account, -signed, ZERO, "late item VAT close-out")
        )
    fingerprint = canonical_sha(
        {"item": str(item.item_id), "lines": [[ln.account_ref, fmt(ln.debit), fmt(ln.credit)] for ln in lines]}
    )
    consequence = posting.build(
        kind=KIND_LATE_VAT_CLOSEOUT,
        document_id=late_closeout_document_id(item.item_id),
        fingerprint=fingerprint,
        posting_date=planning.posting_date(db, tenant, ctx.on_date),
        description=f"Late item VAT close-out {typed.source.key}"[:2000],
        currency=typed.amount.currency.code,
        lines=tuple(lines),
    )
    result = posting.post(
        db, tenant, consequence, approval_ref=f"late-item-vat:{fingerprint}", actor=ctx.operator, now=ctx.now
    )
    return result.journal_id
