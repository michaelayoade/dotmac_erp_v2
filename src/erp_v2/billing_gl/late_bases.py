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
FILE_KEYS = {"version", "tenant_id", "installation_id", "source_system", "items"}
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
    }


def parse_receipt(raw: bytes) -> dict[str, Any]:
    """The extract's receipt: ready, with the late section, the residue and its sha."""
    body = strict_json(raw)
    if not isinstance(body, dict) or body.get("ready") is not True or not isinstance(body.get("late"), dict):
        refuse("extract_receipt_not_ready")
    residue = body.get("residue")
    if not isinstance(residue, dict) or canonical_sha(residue) != body.get("residue_sha256"):
        refuse("residue_sha_mismatch")
    late = body["late"]
    return {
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
) -> dict[str, Any]:
    """Pure: binds, derives every row, and refuses a taxed treatment outside the settings."""
    bind(parsed, file_sha, receipt)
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
    }
    e38 = sum(1 for r in rows if r["e38_reason"] is not None)
    return {
        **body,
        "counts": {"rows": len(rows), "e38": e38, "load": len(rows) - e38},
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


# ------------------------------------------------------------------------------------ override difference (G2)


def named_difference(kind: str, deferred: Decimal | None, remainder: Decimal | None) -> Decimal | None:
    """The override-vs-remainder difference of an INVOICE row (deferred - remainder); ``None`` for a credit note.

    A late invoice's remainder is the GL 1455 its row stands for; admitting it moves ``deferred`` into the positions
    and the remainder out of the not-admitted term, so any difference is what the tie must name (G2). A credit note
    absorbs from its own 1455 debit and has no such term."""
    if kind != BASIS_LATE_INVOICE:
        return None
    if deferred is None or remainder is None:
        refuse("override_difference_unrepresentable")
    return deferred - remainder


def override_entries(rows: list[dict[str, Any]]) -> list[dict[str, str]]:
    """The evidence list stored in the override load's ``counts`` (invoice rows only), in plan order."""
    out = []
    for r in rows:
        if r["basis_kind"] != BASIS_LATE_INVOICE:
            continue
        diff = named_difference(r["basis_kind"], Decimal(r["deferred"]), Decimal(r["remainder"]))
        out.append(
            {
                "basis_kind": r["basis_kind"],
                "legacy_key": r["legacy_key"],
                "treatment": r["treatment"],
                "remainder": r["remainder"],
                "deferred": r["deferred"],
                "difference": fmt(diff),
            }
        )
    return out


def difference_evidenced(row: Any, counts: dict[str, Any] | None) -> bool:
    """True when the override load's recorded evidence names exactly this invoice row's difference (pure)."""
    expected = named_difference(row.basis_kind, Decimal(row.deferred), Decimal(row.remainder))
    for entry in (counts or {}).get("override_differences", []):
        if (entry.get("basis_kind"), entry.get("legacy_key"), entry.get("treatment")) == (
            row.basis_kind,
            row.legacy_key,
            row.treatment_code,
        ):
            return (
                Decimal(entry["difference"]) == expected
                and Decimal(entry["remainder"]) == Decimal(row.remainder)
                and Decimal(entry["deferred"]) == Decimal(row.deferred)
            )
    return False


def overridden_invoice(row: LateBasis) -> bool:
    return row.basis_kind == BASIS_LATE_INVOICE and row.finance_override_sha256 is not None


def row_difference(db, tenant_id: UUID, row: LateBasis) -> tuple[Decimal, bool]:
    """(deferred - remainder, whether the recorded override evidence names it) of an overridden invoice row."""
    load = next(x for x in loads(db, tenant_id) if x.id == row.load_id)
    return Decimal(row.deferred) - Decimal(row.remainder), difference_evidenced(row, load.counts)


def require_difference_evidence(db, tenant_id: UUID, rows: dict[str, LateBasis]) -> dict[str, str]:
    """Release guard (before any write): an overridden invoice whose deferred differs from its remainder must have that
    difference named in its override load, or the tie could never close. Returns {treatment: difference} to record."""
    named: dict[str, str] = {}
    for treatment, row in sorted(rows.items()):
        if not overridden_invoice(row):
            continue
        diff, evidenced = row_difference(db, tenant_id, row)
        if not evidenced:
            refuse("late_override_difference_unevidenced", "the override load does not name its difference")
        if diff != 0:
            named[treatment] = fmt(diff)
    return named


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
    return {"written": len(planned["rows"])}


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


def plan_override(db, tenant_id: UUID, parsed: dict[str, Any], input_sha: str) -> dict[str, Any]:
    """Each override must name an effective E38 row whose key no evidence row references, within [0, tax]."""
    existing = loads(db, tenant_id)
    if not existing:
        refuse("late_bases_not_loaded")
    first = existing[0]
    rows = []
    for entry in parsed["overrides"]:
        found = effective(
            db, tenant_id, entry["basis_kind"], first.installation_id, first.source_system, entry["legacy_key"]
        ).get(entry["treatment"])
        if found is None:
            refuse("override_unmatched")
        if found.e38_reason is None:
            refuse("override_on_loadable_item")
        if key_in_use(db, tenant_id, entry["basis_kind"], entry["legacy_key"]):
            refuse("override_key_in_use")
        if entry["deferred"] < 0 or entry["deferred"] > Decimal(found.tax):
            refuse("override_out_of_range")
        if found.basis_kind == BASIS_LATE_INVOICE and found.remainder is None:
            refuse("override_difference_unrepresentable")
        difference = named_difference(
            found.basis_kind, entry["deferred"], None if found.remainder is None else Decimal(found.remainder)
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
                "override_difference": None if difference is None else fmt(difference),
                "override_evidence_sha256": entry["evidence_sha256"],
                "override_ref": entry["ref"],
            }
        )
    body = {
        "input_sha256": input_sha,
        "generation": existing[-1].generation + 1,
        "named_by": parsed["named_by"],
        "override_difference_total": fmt(
            sum((Decimal(r["override_difference"]) for r in rows if r["override_difference"] is not None), ZERO)
        ),
        "rows": rows,
    }
    return {**body, "counts": {"rows": len(rows)}, "plan_sha256": canonical_sha(body)}


def apply_override(db, tenant_id: UUID, planned: dict[str, Any], *, operator_ref: str) -> dict[str, int]:
    existing = loads(db, tenant_id)
    if not existing or existing[-1].generation + 1 != planned["generation"]:
        refuse("override_plan_stale")
    for row in planned["rows"]:  # re-check at apply: the key may have been recorded since the plan
        if key_in_use(db, tenant_id, row["basis_kind"], row["legacy_key"]):
            refuse("override_key_in_use")
    for row in planned["rows"]:  # the named difference must be exactly deferred - remainder, before any write
        if row["basis_kind"] == BASIS_LATE_INVOICE and row.get("override_difference") != fmt(
            Decimal(row["deferred"]) - Decimal(row["remainder"])
        ):
            refuse("override_difference_mismatch")
    first = existing[0]
    entries = override_entries(planned["rows"])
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
        counts={
            "override_rows": len(planned["rows"]),
            "override_differences": entries,
            "override_difference_total": fmt(sum((Decimal(e["difference"]) for e in entries), ZERO)),
        },
        loaded_by=operator_ref,
    )
    db.add(load)
    db.flush()
    shas = {(r["basis_kind"], r["legacy_key"], r["treatment"]): r["override_evidence_sha256"] for r in planned["rows"]}
    _insert_rows(db, tenant_id, load, planned["rows"], override_sha=shas)
    return {
        "written": len(planned["rows"]),
        "override_difference_total": load.counts["override_difference_total"],
        "override_differences": entries,
    }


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
        if args.action == "override" or (args.action == "plan" and args.overrides is not None):
            if args.overrides is None:
                refuse("overrides_required")
            raw, sha = cli_common.read_bound(args.overrides)
            parsed = parse_overrides(raw)
            engine = cli_common.engine()
            with Session(engine) as db:
                db.execute(
                    sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(parsed["tenant_id"])}
                )
                planned = plan_override(db, parsed["tenant_id"], parsed, sha)
                if args.action == "plan":  # writes nothing; names the override-vs-remainder difference per row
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
            planned = plan(parsed, sha, receipt, treatments=vat_opening.configured_treatments(db, parsed["tenant_id"]))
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
