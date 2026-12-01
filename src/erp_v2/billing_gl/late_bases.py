"""R8 PR-4b (plan 6A.3): the one-time loader of the late-item VAT bases, and the readers every other piece uses.

    python -m erp_v2.billing_gl vat-late-bases plan  --late LATE.json --extract-receipt R.json --receipt P.json
    ERP_BILLING_GL_VAT_LATE_APPLY=1 python -m erp_v2.billing_gl vat-late-bases apply --late LATE.json \
        --extract-receipt R.json --receipt P.json --approved-plan-sha <sha> --operator-ref <who>
    ERP_BILLING_GL_VAT_LATE_APPLY=1 python -m erp_v2.billing_gl vat-late-bases override --overrides O.json \
        --receipt P.json --approved-plan-sha <sha> --operator-ref <who>

MIGRATION role only (``MIGRATION_DATABASE_URL``), 0600 receipt created before any read, plan writes nothing. The
input is the sealed ``LATE.json`` that ``vat-extract --late-out`` wrote, plus that extract's receipt. Generation 1
runs once per tenant at F7 (it refuses after the flip, like ``vat-opening``). Every item is bound:

* the file's sha256 equals the receipt's ``late.late_file_sha256``; the receipt's residue hashes to its residue sha;
* the credit notes' 1455 debits and count equal ``residue.credit_notes``; the invoice remainders and count equal
  ``residue.non_carried_invoice_remainders`` (``late_credit_notes_untied`` / ``late_invoice_remainders_untied``);
* the capture namespace of the file equals the sealed window's (``capture_namespace_mismatch``);
* every taxed treatment is one of the configured ``tax_accounts`` (``treatment_not_in_settings``).

An invoice's D_k comes from the unchanged ``vat_opening.derive``; a credit note takes ``deferred = tax`` or is E38.
``override`` adds generation n+1 rows ONLY for E38 keys, each with Finance's evidence sha, and only while no evidence
row references the key. A lookup takes the highest generation of a (kind, key, treatment).
"""

from __future__ import annotations

import argparse
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from erp_v2.billing_gl import vat_extract, vat_opening
from erp_v2.billing_gl.models import (
    BASIS_CREDIT_NOTE,
    BASIS_KINDS,
    BASIS_LATE_INVOICE,
    EVIDENCE_CREDIT,
    EVIDENCE_DEBIT,
    CarriedBasis,
    LateBasis,
    LateBasisLoad,
    LateItemVat,
)
from erp_v2.migration_ledger.common import (
    LedgerRefused,
    canonical_sha,
    fmt,
    money,
    refuse,
    sha_text,
    strict_json,
    text,
)
from erp_v2.migration_ledger.common import uuid_text as _uuid

APPLY_ENV = "ERP_BILLING_GL_VAT_LATE_APPLY"
ZERO = Decimal(0)
NO_TREATMENT = vat_extract.NO_TREATMENT
EVIDENCE_KIND_OF_BASIS = {BASIS_LATE_INVOICE: EVIDENCE_DEBIT, BASIS_CREDIT_NOTE: EVIDENCE_CREDIT}
FILE_KEYS = {"version", "tenant_id", "installation_id", "source_system", "items", "carried"}
CARRIED_KEYS = {
    "legacy_key",
    "document_id",
    "treatment",
    "tax",
    "remainder",
    "deferred",
    "e38_reason",
    "deferral_account",
    "current_account",
    "finance_override_sha256",
}
ITEM_KEYS = {
    "basis_kind",
    "legacy_key",
    "legacy_ref",
    "treatment",
    "total",
    "tax",
    "journal_1455",
    "reclass",
    "remainder",
    "deferral_account",
    "current_account",
    "finance_override",
    "e38_reason",
}


# ----------------------------------------------------------------------------------------------------- parsing


def parse(raw: bytes) -> dict[str, Any]:
    body = strict_json(raw)
    if not isinstance(body, dict) or set(body) != FILE_KEYS or body["version"] != vat_extract.LATE_VERSION:
        refuse("invalid_late_file")
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw_item in body["items"]:
        if not isinstance(raw_item, dict) or set(raw_item) != ITEM_KEYS:
            refuse("invalid_late_item")
        kind = raw_item["basis_kind"]
        if kind not in BASIS_KINDS:
            refuse("invalid_late_item")
        reclass = raw_item["reclass"]
        item = {
            "basis_kind": kind,
            "legacy_key": text(raw_item["legacy_key"], "invalid_late_item", 255),
            "legacy_ref": text(raw_item["legacy_ref"], "invalid_late_item", 255),
            "treatment": text(raw_item["treatment"], "invalid_treatment", 80),
            "total": money(raw_item["total"]),
            "tax": money(raw_item["tax"]),
            "journal_1455": money(raw_item["journal_1455"]),
            "reclass": None if reclass is None else [money(x) for x in reclass],
            "remainder": None if raw_item["remainder"] is None else money(raw_item["remainder"]),
            "deferral_account": None
            if raw_item["deferral_account"] is None
            else _uuid(raw_item["deferral_account"], "invalid_account"),
            "current_account": None
            if raw_item["current_account"] is None
            else _uuid(raw_item["current_account"], "invalid_account"),
            "finance_override": None,
            "e38_reason": None
            if raw_item["e38_reason"] is None
            else text(raw_item["e38_reason"], "invalid_late_item", 80),
        }
        if raw_item["finance_override"] is not None:
            refuse("invalid_late_item", "an override is a separate, evidenced input")
        if (kind == BASIS_LATE_INVOICE) != (item["remainder"] is not None):
            refuse("invalid_late_item", "only an invoice carries a remainder")
        if item["total"] <= 0 or item["tax"] < 0:
            refuse("invalid_late_item")
        if item["tax"] != 0 and (item["deferral_account"] is None or item["current_account"] is None):
            refuse("invalid_account")
        key = (kind, item["legacy_key"], item["treatment"])
        if key in seen:
            refuse("duplicate_late_item")
        seen.add(key)
        items.append(item)
    return {
        "tenant_id": _uuid(body["tenant_id"], "invalid_tenant_id"),
        "installation_id": text(body["installation_id"], "invalid_late_file", 255),
        "source_system": text(body["source_system"], "invalid_late_file", 120),
        "items": items,
        "carried": parse_carried(body["carried"]),
    }


def parse_carried(raw_rows: Any) -> list[dict[str, Any]]:
    """The sealed ``carried`` section (LATE.json v2): one row per carried (document, treatment). Strict."""
    if not isinstance(raw_rows, list):
        refuse("invalid_late_file")
    rows: list[dict[str, Any]] = []
    by_document: set[tuple[UUID, str]] = set()
    by_key: set[tuple[str, str]] = set()
    for raw in raw_rows:
        if not isinstance(raw, dict) or set(raw) != CARRIED_KEYS:
            refuse("invalid_carried_row")
        row = {
            "legacy_key": text(raw["legacy_key"], "invalid_carried_row", 255),
            "document_id": _uuid(raw["document_id"], "invalid_carried_row"),
            "treatment": text(raw["treatment"], "invalid_treatment", 80),
            "tax": money(raw["tax"]),
            "remainder": money(raw["remainder"]),
            "deferred": None if raw["deferred"] is None else money(raw["deferred"]),
            "e38_reason": None if raw["e38_reason"] is None else text(raw["e38_reason"], "invalid_carried_row", 80),
            "deferral_account": None
            if raw["deferral_account"] is None
            else _uuid(raw["deferral_account"], "invalid_account"),
            "current_account": None
            if raw["current_account"] is None
            else _uuid(raw["current_account"], "invalid_account"),
            "finance_override_sha256": None
            if raw["finance_override_sha256"] is None
            else sha_text(raw["finance_override_sha256"], "invalid_carried_row"),
        }
        if row["tax"] < 0 or (row["e38_reason"] is None) != (row["deferred"] is not None):
            refuse("invalid_carried_row")
        if row["deferred"] is not None and not ZERO <= row["deferred"] <= row["tax"]:
            refuse("invalid_carried_row")
        if row["tax"] != 0 and (row["deferral_account"] is None or row["current_account"] is None):
            refuse("invalid_account")
        keys = ((row["document_id"], row["treatment"]), (row["legacy_key"], row["treatment"]))
        if keys[0] in by_document or keys[1] in by_key:
            refuse("duplicate_carried_row")
        by_document.add(keys[0])
        by_key.add(keys[1])
        rows.append(row)
    return rows


def parse_receipt(raw: bytes) -> dict[str, Any]:
    """The extract's receipt: ready, with the late section, the residue and its sha."""
    body = strict_json(raw)
    if not isinstance(body, dict) or body.get("ready") is not True or not isinstance(body.get("late"), dict):
        refuse("extract_receipt_not_ready")
    residue = body.get("residue")
    if not isinstance(residue, dict) or canonical_sha(residue) != body.get("residue_sha256"):
        refuse("residue_sha_mismatch")
    late = body["late"]
    tie = body.get("tie")
    if not isinstance(tie, dict) or "carried_remaining" not in tie:
        refuse("extract_receipt_not_ready")
    return {
        "snapshot_sha256": sha_text(body.get("snapshot_sha256"), "extract_receipt_not_ready"),
        "carried_remaining": money(tie["carried_remaining"]),
        "residue": residue,
        "residue_sha256": sha_text(body["residue_sha256"], "residue_sha_mismatch"),
        "items_sha256": sha_text(body.get("items_sha256"), "extract_receipt_not_ready"),
        "late_file_sha256": sha_text(late.get("late_file_sha256"), "extract_receipt_not_ready"),
    }


def _residue_amount(residue: dict[str, Any], *path: str) -> Decimal:
    node: Any = residue
    for step in path:
        node = node[step]
    return money(node)


def bind(parsed: dict[str, Any], file_sha: str, receipt: dict[str, Any]) -> None:
    """The file against the extract's receipt and residue (no database)."""
    if file_sha != receipt["late_file_sha256"]:
        refuse("late_file_sha_mismatch")
    notes = [i for i in parsed["items"] if i["basis_kind"] == BASIS_CREDIT_NOTE]
    invoices = [i for i in parsed["items"] if i["basis_kind"] == BASIS_LATE_INVOICE]
    residue = receipt["residue"]
    cn_total = sum((i["journal_1455"] for i in notes), ZERO)
    if len({i["legacy_key"] for i in notes}) != residue["credit_notes"]["count"] or -cn_total != _residue_amount(
        residue, "credit_notes", "amount"
    ):
        refuse("late_credit_notes_untied")
    inv_total = sum((i["remainder"] for i in invoices), ZERO)
    if len({i["legacy_key"] for i in invoices}) != residue["non_carried_invoice_remainders"][
        "count"
    ] or inv_total != _residue_amount(residue, "non_carried_invoice_remainders", "amount"):
        refuse("late_invoice_remainders_untied")


# ------------------------------------------------------------------------------------------------ the plan


def bind_carried(rows: list[dict[str, Any]], receipt: dict[str, Any], world: dict[str, Any]) -> dict[str, Any]:
    """G2c: the sealed carried rows against the extract receipt, the #72 snapshot and the loaded opening positions.

    Refusals (before any write):
    * ``carried_bases_incomplete``: the key set is not exactly the sealed snapshot's carried invoices;
    * ``carried_remainder_total_mismatch``: the sum is not the receipt's carried remaining;
    * ``carried_position_unexpected``: an opening position on a carried document with no row;
    * ``carried_position_mismatch``: a position on an E38 row, or with another deferral;
    * ``vat_opening_not_applied``: loadable rows but no opening position at all;
    * ``carried_override_difference_nonzero``: an override that is not a re-attribution.
    """
    links = {(r["legacy_key"], r["document_id"]) for r in rows}
    if links != set(world["links"]):
        refuse("carried_bases_incomplete")
    if sum((r["remainder"] for r in rows), ZERO) != receipt["carried_remaining"]:
        refuse("carried_remainder_total_mismatch")
    by_position = {(r["document_id"], r["treatment"]): r for r in rows}
    positions: dict[tuple[UUID, str], Decimal] = world["positions"]
    for slot, deferred in positions.items():
        row = by_position.get(slot)
        if row is None:
            refuse("carried_position_unexpected")
        if row["deferred"] is None or row["deferred"] != deferred:
            refuse("carried_position_mismatch")
    if any(r["deferred"] is not None for r in rows) and not positions:
        refuse("vat_opening_not_applied")
    overridden = [
        ("carried", r["legacy_key"], r["deferral_account"], r["deferred"], r["remainder"])
        for r in rows
        if r["finance_override_sha256"] is not None and r["deferred"] is not None
    ]
    if balance_differences(overridden):
        refuse("carried_override_difference_nonzero")
    out = [
        {
            "legacy_key": r["legacy_key"],
            "document_id": str(r["document_id"]),
            "treatment": r["treatment"],
            "tax": fmt(r["tax"]),
            "remainder": fmt(r["remainder"]),
            "deferred": None if r["deferred"] is None else fmt(r["deferred"]),
            "e38_reason": r["e38_reason"],
            "finance_override_sha256": r["finance_override_sha256"],
            "deferral_account": None if r["deferral_account"] is None else str(r["deferral_account"]),
            "current_account": None if r["current_account"] is None else str(r["current_account"]),
        }
        for r in sorted(rows, key=lambda x: (x["legacy_key"], x["treatment"]))
    ]
    loaded = sum(1 for r in rows if (r["document_id"], r["treatment"]) in positions)
    return {
        "rows": out,
        "counts": {
            "carried_rows": len(rows),
            "carried_loaded": loaded,
            "carried_not_loaded": len(rows) - loaded,
            "carried_remainder_total": fmt(sum((r["remainder"] for r in rows), ZERO)),
        },
    }


def read_carried_world(db, tenant_id: UUID, snapshot_sha256: str) -> dict[str, Any]:
    """The database side of the carried binding: the sealed snapshot's carried invoices and their opening positions."""
    import sqlalchemy as sa

    from erp_v2.billing_gl.models import ORIGIN_OPENING, VatPosition

    carried = vat_extract.read_carried(db, tenant_id, snapshot_sha256)
    documents = [c.document_id for c in carried]
    positions: dict[tuple[UUID, str], Decimal] = {}
    if documents:
        for row in db.scalars(
            sa.select(VatPosition).where(
                VatPosition.tenant_id == tenant_id,
                VatPosition.document_id.in_(documents),
                VatPosition.origin == ORIGIN_OPENING,
            )
        ):
            positions[(row.document_id, row.treatment_code)] = Decimal(row.deferred)
    return {"links": [(c.invoice_key, c.document_id) for c in carried], "positions": positions}


def derive_row(item: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    """(D_k or the absorbable share, None) when usable, else (None, the E38 reason). Pure."""
    if item["basis_kind"] == BASIS_CREDIT_NOTE:
        if item["e38_reason"] is not None:
            return None, item["e38_reason"]
        return item["tax"], None
    return vat_opening.derive(
        {
            "tax": item["tax"],
            "reclass": item["reclass"],
            "journal_1455_credit": item["journal_1455"],
            "finance_override": None,
        }
    )


def check_namespace(db, tenant_id: UUID, parsed: dict[str, Any]) -> None:
    from dotmac_billing import get_opening_window, get_opening_window_seal
    from dotmac_kernel.cache import TenantScope

    scope = TenantScope(tenant_id)
    window = get_opening_window(db, scope=scope)
    if window is None:
        refuse("billing_window_missing")
    if get_opening_window_seal(db, scope=scope) is None:
        refuse("billing_window_not_sealed")
    capture = window.manifest.capture
    if (parsed["installation_id"], parsed["source_system"]) != (capture.installation_id, capture.source_system):
        refuse("capture_namespace_mismatch")


def plan(
    parsed: dict[str, Any],
    file_sha: str,
    receipt: dict[str, Any],
    *,
    treatments: frozenset[str],
    carried_world: dict[str, Any],
) -> dict[str, Any]:
    """Pure: binds, derives every row, and refuses a taxed treatment outside the settings.

    ``carried_world`` is what the database says about the carried invoices (``read_carried_world``): ``links`` = the
    (legacy key, document id) pairs of the sealed #72 snapshot and ``positions`` = {(document id, treatment): deferred}
    of the ``opening`` positions on them."""
    bind(parsed, file_sha, receipt)
    carried = bind_carried(parsed["carried"], receipt, carried_world)
    rows = []
    for item in parsed["items"]:
        zero_position = item["treatment"] == NO_TREATMENT and item["tax"] == 0  # a zero-tax position needs no accounts
        if not zero_position and item["treatment"] not in treatments:
            refuse("treatment_not_in_settings")
        deferred, reason = derive_row(item)
        rows.append(
            {
                "basis_kind": item["basis_kind"],
                "legacy_key": item["legacy_key"],
                "legacy_ref": item["legacy_ref"],
                "treatment": item["treatment"],
                "total": fmt(item["total"]),
                "tax": fmt(item["tax"]),
                "journal_1455": fmt(item["journal_1455"]),
                "reclass_total": None if item["reclass"] is None else fmt(sum(item["reclass"], ZERO)),
                "remainder": None if item["remainder"] is None else fmt(item["remainder"]),
                "deferred": None if deferred is None else fmt(deferred),
                "deferral_account": None if item["deferral_account"] is None else str(item["deferral_account"]),
                "current_account": None if item["current_account"] is None else str(item["current_account"]),
                "e38_reason": reason,
            }
        )
    residue = receipt["residue"]
    body = {
        "late_file_sha256": file_sha,
        "residue_sha256": receipt["residue_sha256"],
        "extract_items_sha256": receipt["items_sha256"],
        "installation_id": parsed["installation_id"],
        "source_system": parsed["source_system"],
        "residue_ar_unowned": residue["ar_lines_without_carried_owner"]["amount"],
        "residue_reclass_mismatch": residue["reclass_mismatch"]["amount"],
        "residue_manual": residue["manual_non_ar_non_ap"]["amount"],
        "rows": rows,
        "carried": carried["rows"],
    }
    e38 = sum(1 for r in rows if r["e38_reason"] is not None)
    return {
        **body,
        "counts": {"rows": len(rows), "e38": e38, "load": len(rows) - e38, **carried["counts"]},
        "plan_sha256": canonical_sha(body),
    }


# --------------------------------------------------------------------------------------------- readers


def loads(db, tenant_id: UUID) -> list[LateBasisLoad]:
    import sqlalchemy as sa

    return list(
        db.scalars(
            sa.select(LateBasisLoad).where(LateBasisLoad.tenant_id == tenant_id).order_by(LateBasisLoad.generation)
        )
    )


def effective(
    db, tenant_id: UUID, kind: str, installation_id: str, source_system: str, legacy_key: str
) -> dict[str, LateBasis]:
    """The effective rows of one legacy key: per treatment, the row of the HIGHEST generation."""
    import sqlalchemy as sa

    found = db.execute(
        sa.select(LateBasis, LateBasisLoad.generation)
        .join(LateBasisLoad, (LateBasisLoad.tenant_id == LateBasis.tenant_id) & (LateBasisLoad.id == LateBasis.load_id))
        .where(
            LateBasis.tenant_id == tenant_id,
            LateBasis.basis_kind == kind,
            LateBasis.installation_id == installation_id,
            LateBasis.source_system == source_system,
            LateBasis.legacy_key == legacy_key,
        )
    ).all()
    best: dict[str, tuple[int, LateBasis]] = {}
    for row, generation in found:
        if row.treatment_code not in best or generation > best[row.treatment_code][0]:
            best[row.treatment_code] = (generation, row)
    return {treatment: row for treatment, (_, row) in sorted(best.items())}


def effective_all(db, tenant_id: UUID, kind: str | None = None) -> list[LateBasis]:
    """Every effective row of the tenant (highest generation per key and treatment)."""
    import sqlalchemy as sa

    query = (
        sa.select(LateBasis, LateBasisLoad.generation)
        .join(LateBasisLoad, (LateBasisLoad.tenant_id == LateBasis.tenant_id) & (LateBasisLoad.id == LateBasis.load_id))
        .where(LateBasis.tenant_id == tenant_id)
    )
    if kind is not None:
        query = query.where(LateBasis.basis_kind == kind)
    best: dict[tuple, tuple[int, LateBasis]] = {}
    for row, generation in db.execute(query).all():
        key = (row.basis_kind, row.installation_id, row.source_system, row.legacy_key, row.treatment_code)
        if key not in best or generation > best[key][0]:
            best[key] = (generation, row)
    return [row for _, (_, row) in sorted(best.items(), key=lambda kv: kv[0])]


def key_in_use(db, tenant_id: UUID, kind: str, legacy_key: str) -> bool:
    import sqlalchemy as sa

    return (
        db.scalar(
            sa.select(LateItemVat.id).where(
                LateItemVat.tenant_id == tenant_id,
                LateItemVat.kind == EVIDENCE_KIND_OF_BASIS[kind],
                LateItemVat.legacy_key == legacy_key,
            )
        )
        is not None
    )


# ----------------------------------------------------------------------------- override balance guard (G2)


def basis_amount(kind: str, remainder: Decimal | None, journal_1455: Decimal) -> Decimal:
    """What an override's deferral must equal: an invoice's GL 1455 remainder, a credit note's 1455 debit."""
    return remainder if kind == BASIS_LATE_INVOICE else journal_1455


def balance_differences(
    rows: list[tuple[str, str, UUID | None, Decimal, Decimal]],
) -> dict[tuple[str, str, str], Decimal]:
    """Pure. rows: (kind, legacy_key, deferral_account, deferred, basis_amount). Returns the NON-ZERO per-(key, deferral
    account) differences of sum(deferred) - sum(basis). The unit is the key and the account, not the treatment row: an
    inconsistent invoice carries its whole remainder on one row (vat_extract) and treatments may share or differ in
    deferral account, so a row-level difference is an artefact and a key-level net would hide a cross-account shift."""
    totals: dict[tuple[str, str, str], Decimal] = {}
    for kind, key, account, deferred, basis in rows:
        slot = (kind, key, str(account))
        totals[slot] = totals.get(slot, ZERO) + deferred - basis
    return {slot: diff for slot, diff in sorted(totals.items()) if diff != 0}


def refuse_unbalanced(rows: list[tuple[str, str, UUID | None, Decimal, Decimal]], code: str) -> None:
    if balance_differences(rows):
        refuse(code, "an override must re-attribute within its key, not change what the legacy GL holds")


def effective_override_rows(rows: list[LateBasis]) -> list[tuple[str, str, UUID | None, Decimal, Decimal]]:
    """The balance input of effective basis rows that Finance overrode, from the basis rows themselves."""
    return [
        (
            r.basis_kind,
            r.legacy_key,
            r.deferral_account_id,
            Decimal(r.deferred),
            basis_amount(r.basis_kind, None if r.remainder is None else Decimal(r.remainder), Decimal(r.journal_1455)),
        )
        for r in rows
        if r.finance_override_sha256 is not None and r.deferred is not None
    ]


# --------------------------------------------------------------------------------------------- apply


def _insert_rows(db, tenant_id: UUID, load: LateBasisLoad, rows: list[dict[str, Any]], *, override_sha: dict | None):
    from uuid import UUID as _U

    for r in rows:
        db.add(
            LateBasis(
                tenant_id=tenant_id,
                load_id=load.id,
                basis_kind=r["basis_kind"],
                installation_id=load.installation_id,
                source_system=load.source_system,
                legacy_key=r["legacy_key"],
                treatment_code=r["treatment"],
                total=Decimal(r["total"]),
                tax=Decimal(r["tax"]),
                journal_1455=Decimal(r["journal_1455"]),
                reclass_total=None if r["reclass_total"] is None else Decimal(r["reclass_total"]),
                remainder=None if r["remainder"] is None else Decimal(r["remainder"]),
                deferred=None if r["deferred"] is None else Decimal(r["deferred"]),
                deferral_account_id=None if r["deferral_account"] is None else _U(r["deferral_account"]),
                current_account_id=None if r["current_account"] is None else _U(r["current_account"]),
                e38_reason=r["e38_reason"],
                finance_override_sha256=None
                if override_sha is None
                else override_sha[(r["basis_kind"], r["legacy_key"], r["treatment"])],
                legacy_ref=r["legacy_ref"],
            )
        )
    db.flush()


def apply(db, tenant_id: UUID, planned: dict[str, Any], *, operator_ref: str) -> dict[str, int]:
    """Generation 1, once. Refuses after the flip, when any load exists, and when the namespace differs."""
    if loads(db, tenant_id):
        refuse("late_bases_already_loaded")
    vat_opening.refuse_after_flip(db, tenant_id, [])
    load = LateBasisLoad(
        tenant_id=tenant_id,
        generation=1,
        extract_items_sha256=planned["extract_items_sha256"],
        late_file_sha256=planned["late_file_sha256"],
        residue_sha256=planned["residue_sha256"],
        plan_sha256=planned["plan_sha256"],
        installation_id=planned["installation_id"],
        source_system=planned["source_system"],
        residue_ar_unowned=Decimal(planned["residue_ar_unowned"]),
        residue_reclass_mismatch=Decimal(planned["residue_reclass_mismatch"]),
        residue_manual=Decimal(planned["residue_manual"]),
        counts=planned["counts"],
        loaded_by=operator_ref,
    )
    db.add(load)
    db.flush()
    _insert_rows(db, tenant_id, load, planned["rows"], override_sha=None)
    for r in planned["carried"]:
        db.add(
            CarriedBasis(
                tenant_id=tenant_id,
                load_id=load.id,
                legacy_key=r["legacy_key"],
                document_id=UUID(r["document_id"]),
                treatment_code=r["treatment"],
                tax=Decimal(r["tax"]),
                remainder=Decimal(r["remainder"]),
                deferred=None if r["deferred"] is None else Decimal(r["deferred"]),
                e38_reason=r["e38_reason"],
                finance_override_sha256=r["finance_override_sha256"],
                deferral_account_id=None if r["deferral_account"] is None else UUID(r["deferral_account"]),
                current_account_id=None if r["current_account"] is None else UUID(r["current_account"]),
            )
        )
    db.flush()
    return {"written": len(planned["rows"]), "carried_written": len(planned["carried"])}


# ------------------------------------------------------------------------------------------- override

OVERRIDE_KEYS = {"basis_kind", "legacy_key", "treatment", "deferred", "evidence_sha256", "ref"}


def parse_overrides(raw: bytes) -> dict[str, Any]:
    doc = strict_json(raw)
    if (
        not isinstance(doc, dict)
        or set(doc) != {"version", "tenant_id", "named_by", "overrides"}
        or doc["version"] != 1
    ):
        refuse("invalid_overrides")
    out = []
    seen: set[tuple[str, str, str]] = set()
    for entry in doc["overrides"]:
        if not isinstance(entry, dict) or set(entry) != OVERRIDE_KEYS or entry["basis_kind"] not in BASIS_KINDS:
            refuse("invalid_overrides")
        key = (
            entry["basis_kind"],
            text(entry["legacy_key"], "invalid_overrides", 255),
            text(entry["treatment"], "invalid_overrides", 80),
        )
        if key in seen:
            refuse("duplicate_override")
        seen.add(key)
        out.append(
            {
                "basis_kind": key[0],
                "legacy_key": key[1],
                "treatment": key[2],
                "deferred": money(entry["deferred"]),
                "evidence_sha256": sha_text(entry["evidence_sha256"], "invalid_overrides"),
                "ref": text(entry["ref"], "invalid_overrides"),
            }
        )
    if not out:
        refuse("invalid_overrides")
    return {
        "tenant_id": _uuid(doc["tenant_id"], "invalid_tenant_id"),
        "named_by": text(doc["named_by"], "invalid_overrides"),
        "overrides": out,
    }


def _guard_overrides(db, tenant_id: UUID, first: LateBasisLoad, entries: list[dict[str, Any]]) -> list[LateBasis]:
    """Every refusal an override can know before any write, from the database rows (used by plan AND apply).

    Each entry must name an effective E38 row whose key no evidence row references, within [0, tax]; every E38 row of
    a named key must be in the same set (``override_key_incomplete``); and per (key, deferral account) the overridden
    deferral must equal what the legacy GL holds (``override_difference_nonzero``)."""
    found: list[LateBasis] = []
    by_key: dict[tuple[str, str], dict[str, LateBasis]] = {}
    for entry in entries:
        rows = by_key.get((entry["basis_kind"], entry["legacy_key"]))
        if rows is None:
            rows = effective(
                db, tenant_id, entry["basis_kind"], first.installation_id, first.source_system, entry["legacy_key"]
            )
            by_key[(entry["basis_kind"], entry["legacy_key"])] = rows
        row = rows.get(entry["treatment"])
        if row is None:
            refuse("override_unmatched")
        if row.e38_reason is None:
            refuse("override_on_loadable_item")
        if key_in_use(db, tenant_id, entry["basis_kind"], entry["legacy_key"]):
            refuse("override_key_in_use")
        if entry["deferred"] < 0 or entry["deferred"] > Decimal(row.tax):
            refuse("override_out_of_range")
        found.append(row)
    named = {(e["basis_kind"], e["legacy_key"], e["treatment"]) for e in entries}
    for (kind, key), rows in by_key.items():
        if any(r.e38_reason is not None and (kind, key, t) not in named for t, r in rows.items()):
            refuse("override_key_incomplete")
    refuse_unbalanced(
        [
            (
                r.basis_kind,
                r.legacy_key,
                r.deferral_account_id,
                entry["deferred"],
                basis_amount(
                    r.basis_kind, None if r.remainder is None else Decimal(r.remainder), Decimal(r.journal_1455)
                ),
            )
            for entry, r in zip(entries, found, strict=True)
        ],
        "override_difference_nonzero",
    )
    return found


def plan_override(db, tenant_id: UUID, parsed: dict[str, Any], input_sha: str) -> dict[str, Any]:
    """Each override must name an effective E38 row (see ``_guard_overrides``)."""
    existing = loads(db, tenant_id)
    if not existing:
        refuse("late_bases_not_loaded")
    first = existing[0]
    found_rows = _guard_overrides(db, tenant_id, first, parsed["overrides"])
    rows = []
    for entry, found in zip(parsed["overrides"], found_rows, strict=True):
        basis = basis_amount(
            found.basis_kind, None if found.remainder is None else Decimal(found.remainder), Decimal(found.journal_1455)
        )
        rows.append(
            {
                "basis_kind": found.basis_kind,
                "legacy_key": found.legacy_key,
                "legacy_ref": found.legacy_ref,
                "treatment": found.treatment_code,
                "total": fmt(Decimal(found.total)),
                "tax": fmt(Decimal(found.tax)),
                "journal_1455": fmt(Decimal(found.journal_1455)),
                "reclass_total": None if found.reclass_total is None else fmt(Decimal(found.reclass_total)),
                "remainder": None if found.remainder is None else fmt(Decimal(found.remainder)),
                "deferred": fmt(entry["deferred"]),
                "deferral_account": None if found.deferral_account_id is None else str(found.deferral_account_id),
                "current_account": None if found.current_account_id is None else str(found.current_account_id),
                "e38_reason": None,
                # information only (per row; the refusal is per key and account, so a row can shift within its key)
                "override_vs_basis": fmt(entry["deferred"] - basis),
                "override_evidence_sha256": entry["evidence_sha256"],
                "override_ref": entry["ref"],
            }
        )
    body = {
        "input_sha256": input_sha,
        "generation": existing[-1].generation + 1,
        "named_by": parsed["named_by"],
        "rows": rows,
    }
    return {**body, "counts": {"rows": len(rows)}, "plan_sha256": canonical_sha(body)}


def apply_override(db, tenant_id: UUID, planned: dict[str, Any], *, operator_ref: str) -> dict[str, int]:
    existing = loads(db, tenant_id)
    if not existing or existing[-1].generation + 1 != planned["generation"]:
        refuse("override_plan_stale")
    first = existing[0]
    # re-derived INSIDE this transaction from the database rows and the planned deferrals, never from the plan's own
    # fields: the key may have been recorded, or the rows changed, since the plan
    _guard_overrides(
        db,
        tenant_id,
        first,
        [
            {
                "basis_kind": r["basis_kind"],
                "legacy_key": r["legacy_key"],
                "treatment": r["treatment"],
                "deferred": Decimal(r["deferred"]),
            }
            for r in planned["rows"]
        ],
    )
    load = LateBasisLoad(
        tenant_id=tenant_id,
        generation=planned["generation"],
        extract_items_sha256=first.extract_items_sha256,
        late_file_sha256=first.late_file_sha256,
        residue_sha256=first.residue_sha256,
        plan_sha256=planned["plan_sha256"],
        installation_id=first.installation_id,
        source_system=first.source_system,
        residue_ar_unowned=first.residue_ar_unowned,
        residue_reclass_mismatch=first.residue_reclass_mismatch,
        residue_manual=first.residue_manual,
        counts={"override_rows": len(planned["rows"])},
        loaded_by=operator_ref,
    )
    db.add(load)
    db.flush()
    shas = {(r["basis_kind"], r["legacy_key"], r["treatment"]): r["override_evidence_sha256"] for r in planned["rows"]}
    _insert_rows(db, tenant_id, load, planned["rows"], override_sha=shas)
    return {"written": len(planned["rows"])}


# ------------------------------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    from erp_v2.migration_ledger import cli_common

    parser = argparse.ArgumentParser(prog="erp_v2.billing_gl vat-late-bases")
    parser.add_argument("action", choices=("plan", "apply", "override"))
    parser.add_argument("--late", type=Path)
    parser.add_argument("--extract-receipt", type=Path)
    parser.add_argument("--overrides", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--approved-plan-sha")
    parser.add_argument("--operator-ref")
    args = parser.parse_args(argv)

    def pre() -> None:
        if args.action in ("apply", "override") and (os.environ.get(APPLY_ENV) != "1" or not args.approved_plan_sha):
            refuse("explicit_vat_late_apply_required")

    def body() -> dict[str, Any]:
        import sqlalchemy as sa
        from sqlalchemy.orm import Session

        if args.action in ("apply", "override"):
            operator = cli_common.operator(args.operator_ref)
        if args.overrides is not None and args.late is not None:
            refuse("late_and_overrides_exclusive")
        if args.action == "override" or (args.action == "plan" and args.overrides is not None):
            if args.overrides is None:
                refuse("overrides_required")
            raw, sha = cli_common.read_bound(args.overrides)
            parsed = parse_overrides(raw)
            engine = cli_common.engine()
            with Session(engine) as db:
                if args.action == "plan":
                    db.execute(sa.text("SET TRANSACTION READ ONLY"))
                db.execute(
                    sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(parsed["tenant_id"])}
                )
                planned = plan_override(db, parsed["tenant_id"], parsed, sha)
                if args.action == "plan":  # writes nothing
                    db.rollback()
                    return {"ready": True, "action": "plan_override", **planned}
                if args.approved_plan_sha != planned["plan_sha256"]:
                    refuse("plan_sha_mismatch")
                result = apply_override(db, parsed["tenant_id"], planned, operator_ref=operator)
                db.commit()
            return {"ready": True, "action": "override", "plan_sha256": planned["plan_sha256"], **result}
        if args.late is None or args.extract_receipt is None:
            refuse("late_inputs_required")
        raw, sha = cli_common.read_bound(args.late)
        receipt_raw, _ = cli_common.read_bound(args.extract_receipt)
        parsed = parse(raw)
        receipt = parse_receipt(receipt_raw)
        engine = cli_common.engine()
        with Session(engine) as db:
            db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(parsed["tenant_id"])})
            check_namespace(db, parsed["tenant_id"], parsed)
            planned = plan(
                parsed,
                sha,
                receipt,
                treatments=vat_opening.configured_treatments(db, parsed["tenant_id"]),
                carried_world=read_carried_world(db, parsed["tenant_id"], receipt["snapshot_sha256"]),
            )
            if args.action == "plan":
                db.rollback()
                return {"ready": True, "action": "plan", **planned}
            if args.approved_plan_sha != planned["plan_sha256"]:
                refuse("plan_sha_mismatch")
            result = apply(db, parsed["tenant_id"], planned, operator_ref=operator)
            db.commit()
        return {"ready": True, "action": "apply", "plan_sha256": planned["plan_sha256"], **result}

    try:
        return cli_common.run(args.receipt, body, "vat-late-bases", pre=pre)
    except LedgerRefused:
        return 2


if __name__ == "__main__":
    sys.exit(main())
