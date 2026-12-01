"""R8 PR-4b C5 (plan 6A.6): the deferral tie, read-only.

    python -m erp_v2.billing_gl vat-tie --tenant-id T          (prints the parts; exit 0 when tied, 2 when not)

The GL balance of the deferral accounts (1455, net credit) must equal, exactly:

    Σ R_k over every VAT position (opening, native and late)
  + Σ sealed remainder of carried rows with no VAT position on (document, treatment) (G2c)
  + Σ late-invoice bases not yet admitted (the GL 1455 their remainder still stands for)
  - Σ credit-note bases (their 1455 debit) + Σ the 1455 shares late credits absorbed
  + the load's named residue (AR lines without an owner, reclass mismatch, manual) as net credit
  - the payables a6 remaining input deferral (the AP-module lines).

It is the runtime form of the extract's own tie: before any late item every term is the extract's, and each
recorded item moves the two sides together (a debit moves a base into R_k, a credit moves its absorbed share out of
the note's debit), so a drift (a position nobody loaded, a share absorbed twice, a movement without its basis) fails
it. It is also the ``vat_deferral_tie`` check of the ``as_is_v1`` gate.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from dotmac_accounting.models import PostedLedgerLine
from sqlalchemy.orm import Session

from erp_v2.billing_gl import late_bases, settings
from erp_v2.billing_gl.models import (
    BASIS_CREDIT_NOTE,
    BASIS_LATE_INVOICE,
    EVIDENCE_CREDIT,
    EVIDENCE_DEBIT,
    CarriedBasis,
    LateItemVat,
    VatMovement,
    VatPosition,
)
from erp_v2.migration_ledger.common import fmt

ZERO = Decimal(0)


def parts(db: Session, tenant: UUID) -> dict[str, Any] | None:
    """The tie's terms, or ``None`` when nothing is loaded and nothing to tie exists (a tenant with no VAT history)."""
    from erp_v2.billing_gl import vat_extract

    loads = late_bases.loads(db, tenant)
    accounts: set[UUID] = {
        a for a in db.scalars(sa.select(VatPosition.deferral_account_id).where(VatPosition.tenant_id == tenant)) if a
    }
    effective = late_bases.effective_all(db, tenant)
    accounts |= {r.deferral_account_id for r in effective if r.deferral_account_id}
    carried = list(db.scalars(sa.select(CarriedBasis).where(CarriedBasis.tenant_id == tenant)))
    accounts |= {r.deferral_account_id for r in carried if r.deferral_account_id}
    for mapped in settings.load(db, tenant).tax_accounts.values():
        if mapped.get("deferral"):
            accounts.add(UUID(str(mapped["deferral"])))
    if not loads and not accounts:
        return None
    gl = ZERO
    if accounts:
        gl = Decimal(
            db.scalar(
                sa.select(sa.func.coalesce(sa.func.sum(PostedLedgerLine.credit - PostedLedgerLine.debit), 0)).where(
                    PostedLedgerLine.tenant_id == tenant, PostedLedgerLine.account_id.in_(accounts)
                )
            )
        )
    positions_r = Decimal(
        db.scalar(
            sa.select(sa.func.coalesce(sa.func.sum(VatMovement.deferral_delta), 0))
            .select_from(VatMovement)
            .join(
                VatPosition,
                (VatPosition.tenant_id == VatMovement.tenant_id) & (VatPosition.id == VatMovement.position_id),
            )
            .where(VatMovement.tenant_id == tenant)
        )
    )
    admitted = {
        key
        for key in db.scalars(
            sa.select(LateItemVat.legacy_key).where(LateItemVat.tenant_id == tenant, LateItemVat.kind == EVIDENCE_DEBIT)
        )
    }
    late_invoices = sum(
        (
            Decimal(r.remainder)
            for r in effective
            if r.basis_kind == BASIS_LATE_INVOICE and r.legacy_key not in admitted
        ),
        ZERO,
    )
    notes = sum((Decimal(r.journal_1455) for r in effective if r.basis_kind == BASIS_CREDIT_NOTE), ZERO)
    absorbed = ZERO
    for row in db.scalars(
        sa.select(LateItemVat).where(LateItemVat.tenant_id == tenant, LateItemVat.kind == EVIDENCE_CREDIT)
    ):
        absorbed += sum((Decimal(v) for v in (row.absorbed or {}).values()), ZERO)
    # G2c: the GL still holds a carried row's sealed remainder while ERP has no VAT position on its
    # (document, treatment) (an extract E38, a vat-opening plan-time E38, or an override refused as not
    # zero-difference). The term leaves the tie only when a position appears, so a later governed resolution moves it
    # into R_k on its own.
    positioned = {
        (row.document_id, row.treatment_code)
        for row in db.execute(
            sa.select(VatPosition.document_id, VatPosition.treatment_code).where(VatPosition.tenant_id == tenant)
        )
    }
    unloaded = [r for r in carried if (r.document_id, r.treatment_code) not in positioned]
    carried_not_loaded = sum((Decimal(r.remainder) for r in unloaded), ZERO)
    carried_missing = bool(loads) and "carried_rows" not in (loads[0].counts or {})
    # G2: an override may only re-attribute within its key and deferral account. The formula carries NO term for it;
    # a key that nets non-zero (loaded around the guard) is a named drift, reported for information and failing the tie.
    override_drift = {
        f"{kind}:{key}:{account}": fmt(diff)
        for (kind, key, account), diff in late_bases.balance_differences(
            [
                *late_bases.effective_override_rows(effective),
                *(
                    ("carried", r.legacy_key, r.deferral_account_id, Decimal(r.deferred), Decimal(r.remainder))
                    for r in carried
                    if r.finance_override_sha256 is not None and r.deferred is not None
                ),
            ]
        ).items()
    }
    first = loads[0] if loads else None
    residue = (
        ZERO
        if first is None
        else Decimal(first.residue_ar_unowned) + Decimal(first.residue_reclass_mismatch) + Decimal(first.residue_manual)
    )
    ap = -vat_extract.read_ap_positions(db, tenant, [str(a) for a in sorted(accounts, key=str)]) if accounts else ZERO
    expected = positions_r + carried_not_loaded + late_invoices - (notes - absorbed) + residue + ap
    return {
        "loaded": bool(loads),
        "gl_net_credit": gl,
        "positions_r": positions_r,
        "late_invoices_not_admitted": late_invoices,
        "credit_note_debits": notes,
        "credit_note_absorbed": absorbed,
        "carried_not_loaded": carried_not_loaded,
        "carried_not_loaded_count": len(unloaded),
        "carried_bases_missing": carried_missing,
        "override_drift": override_drift,
        "named_residue": residue,
        "ap_input_deferral": ap,
        "expected": expected,
        "ok": bool(loads) and gl == expected and not override_drift and not carried_missing,
    }


def report(db: Session, tenant: UUID) -> dict[str, Any]:
    """The CLI report: counts and totals only (no legacy key, no per-key amount; those stay in the database)."""
    p = parts(db, tenant)
    if p is None:
        return {"applicable": False, "ok": True}
    drift = p.pop("override_drift")
    return {
        "applicable": True,
        **{k: (fmt(v) if isinstance(v, Decimal) else v) for k, v in p.items()},
        "override_drift_count": len(drift),
    }


def check(db: Session, tenant: UUID) -> list[str]:
    """The ``as_is_v1`` ``vat_deferral_tie`` check: refusal reasons (empty = tied, or nothing to tie)."""
    p = parts(db, tenant)
    if p is None:
        return []
    if not p["loaded"]:
        return ["vat_late_bases_not_loaded"]
    reasons = []
    if p["carried_bases_missing"]:
        reasons.append("vat_carried_bases_missing")
    if p["override_drift"]:
        reasons.append("vat_override_difference_nonzero")
    if p["gl_net_credit"] != p["expected"]:
        reasons.append("vat_deferral_tie_failed")
    return reasons


def main(argv: list[str] | None = None) -> int:
    from erp_v2.migration_ledger import cli_common

    parser = argparse.ArgumentParser(prog="erp_v2.billing_gl vat-tie")
    parser.add_argument("--tenant-id", required=True)
    args = parser.parse_args(argv)
    try:
        tenant = UUID(args.tenant_id)
        engine = cli_common.engine()
    except Exception:
        print(json.dumps({"refused": "arguments_or_database_materials"}))
        return 2
    with Session(engine) as db:
        db.execute(sa.text("SET TRANSACTION READ ONLY"))
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant)})
        out = report(db, tenant)
        db.rollback()
    print(json.dumps(out, sort_keys=True))
    return 0 if out["ok"] else 2


if __name__ == "__main__":
    sys.exit(main())
