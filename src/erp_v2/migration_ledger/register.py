"""The exceptions register (EXCEPTIONS-ZERO-PLAN): loaded and reconciled from every receipt; the flip gate.

Each item is one (class, legacy key) with a state, a terminal outcome and an evidence sha, and a fingerprint of the
legacy facts it was loaded from. "Resolved" never means parked: posted, admitted, voided, written off (IAS 8 or a
Tier F journal) or confirmed no-action, each with evidence.

Sources (each adapter is a pure function from a receipt or rows to ``Fact``s):

* ``held_drafts``: the immutable ``erp_held_draft_decisions`` rows (no receipt adapter). A queued draft is open
  (E16a); a voided or posted draft is resolved; E17 findings derive from the ``duplicate_of_posted_fee_excess`` rows.
* ``import_itemised``: the importer transform itemised file (#68: ``queue`` list); every queued invoice is open.
* ``ar_census``: the AR opening census receipt (``importer/ar_census``; the AS-IS replan section 2 item 5), by sha:
  E35 ``partition:<cust>:<ccy>`` (a partition billing cannot carry; its GL goes to the AR holding account),
  E35 ``doc:<id>`` (the DRAFT / SUBMITTED AR invoices: an H-DOC work item, no GL), E35
  ``ar_unapplied_credit_note:<id>`` (a credit note kept out of the billing manifest: party, document number,
  amount; Finance applies or issues it after the flip), E36a ``custgap:<cust>:<ccy>`` / ``gljournal:<id>`` (GL that
  has no billing counterpart, from the receipt's ``gl_attribution`` when the destination chart was supplied) and E36b
  ``variance:<source key>`` (a stored-balance difference billing records at the seal; memo basis).
* ``admission_reviews`` (database rows of B-1 decisions): a decision that waived a ``requires_correcting_journal``
  check (E08) or whose action is not executed here (void, supplier credit, reopen, ias8_post) is open; a plain
  admission is resolved ``admitted``.

Reconciliation (``reconcile``): a new fact inserts; an open item takes the fact's state; a resolved item stays
resolved while its fingerprint is unchanged (fingerprinted decisions carry over, D-M1) and REOPENS when the legacy
facts changed; an open item whose source was loaded but no longer lists it is reported as an orphan and stays open
(never silently dropped). Finance resolves the rest with ``resolve`` and an evidence sha.

Flip gate (profile ``as_is_v1``, AS-IS-MIGRATION-REPLAN section 4): the open work-queue count and the class coverage
are REPORTS, not gates (Michael's as-is ruling: Finance works the queue after the flip). It passes only when the
latest bridge version is signed (and was built under this profile), the recomputed ledger equals it and has not moved,
and every gated control tie holds. The profile is a code constant; no setting can relax it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from erp_v2.migration_ledger import bridge
from erp_v2.migration_ledger import models as m
from erp_v2.migration_ledger.common import LedgerRefused, canonical_sha, refuse, sha_text, text

SRC_HELD: Final = "held_drafts"
SRC_IMPORT: Final = "import_itemised"
SRC_REVIEWS: Final = "admission_reviews"
SRC_AR_CENSUS: Final = "ar_census"
SRC_CLAIMS: Final = "claims_opening"
SRC_AP_ADMISSION: Final = "ap_admission"
SRC_MANUAL: Final = "manual"
SRC_NA: Final = "not_applicable"
# B-2 outcomes load from the database, never from a receipt file
RECEIPT_KINDS: Final = (SRC_IMPORT, SRC_AR_CENSUS, SRC_CLAIMS, SRC_AP_ADMISSION)

# class by importer queue reason (#68 Q_* constants); an unknown reason is refused, never guessed.
IMPORT_CLASS: Final = {
    "expense_elsewhere_ambiguous": "E06",
    "wht_payment_fact_pending": "E06a",
    "unposted_wht_line": "E04",  # AS-IS: an unposted invoice with a WHT line is not landed (H-DOC)
    "expense_account_is_control": "E21",
    "expense_account_is_tax_role": "E21",
    "tax_account_not_input_tax": "E09",
    "taxed_line_without_valid_tax_code": "E10",
    "rounding_residue_too_large": "E06d",
    "total_mismatch_after_transform": "E04",
    "header_amount_missing": "E04",
}
DEFERRAL_CLASS: Final = "E07"
REVIEW_OPEN_DECISIONS: Final = ("void", "supplier_credit", "reopen", "ias8_post")
REVIEW_CLASS: Final = {"void": "E02", "supplier_credit": "E11", "reopen": "E11", "ias8_post": "E06f"}
E08: Final = "E08"


@dataclass(frozen=True)
class Fact:
    class_code: str
    legacy_key: str
    source_kind: str
    terminal_outcome: str | None  # None: open
    evidence_sha256: str | None
    detail: dict[str, Any]

    @property
    def fingerprint(self) -> str:
        return canonical_sha({"c": self.class_code, "k": self.legacy_key, "d": self.detail})


# --- adapters --------------------------------------------------------------------------------------------------


def from_held_decisions(db: Session, tenant: UUID) -> list[Fact]:
    """B-2 outcomes from the immutable ``erp_held_draft_decisions`` table (never from receipt files).

    A queued draft is open (E16a); a voided or posted draft is resolved (E16). E17 findings are derived from the
    decision rows whose reason is ``duplicate_of_posted_fee_excess``: one open finding per key.
    """
    from erp_v2.held_drafts.models import (
        OUTCOME_POSTED,
        OUTCOME_QUEUED,
        OUTCOME_VOIDED,
        VOID_DUPLICATE_OF_POSTED_FEE_EXCESS,
        HeldDraftDecision,
    )

    facts: list[Fact] = []
    e17: dict[str, dict[str, Any]] = {}
    for row in db.scalars(sa.select(HeldDraftDecision).where(HeldDraftDecision.tenant_id == tenant)):
        detail = {
            "rule_id": row.rule_id,
            "reason_code": row.reason_code,
            "amount": str(row.amount),
            "outcome": row.outcome,
        }
        key = f"held_draft:{row.journal_id}"
        if row.outcome == OUTCOME_QUEUED:
            facts.append(Fact("E16a", key, SRC_HELD, None, row.evidence_sha256, detail))
        elif row.outcome in (OUTCOME_VOIDED, OUTCOME_POSTED):
            facts.append(Fact("E16", key, SRC_HELD, row.outcome, row.evidence_sha256, detail))
        else:
            refuse("invalid_held_draft_decision")
        if row.reason_code == VOID_DUPLICATE_OF_POSTED_FEE_EXCESS:
            ev = row.evidence or {}
            k = str(ev.get("key_sha256", ""))
            entry = e17.setdefault(
                k,
                {
                    "statement_lines": ev.get("statement_lines"),
                    "posted_fee_journals": ev.get("posted_fee_journals"),
                    "excess_posted_fee_journals": ev.get("excess_posted_fee_journals"),
                    "posted_journal_ids_sha256": ev.get("posted_journal_ids_sha256"),
                    "drafts_voided": 0,
                },
            )
            entry["drafts_voided"] += 1
    for k, detail in sorted(e17.items()):
        facts.append(Fact("E17", f"e17:{k}", SRC_HELD, None, detail.get("posted_journal_ids_sha256"), detail))
    return facts


def from_import_itemised(body: Any) -> list[Fact]:
    if not isinstance(body, dict) or not isinstance(body.get("queue"), list):
        refuse("invalid_import_itemised")
    facts: list[Fact] = []
    for item in body["queue"]:
        if not isinstance(item, dict):
            refuse("invalid_import_itemised")
        reasons = item.get("reasons") or [item.get("reason")]
        if not isinstance(reasons, list) or not reasons:
            refuse("invalid_import_itemised")
        classes = []
        for reason in reasons:
            if isinstance(reason, str) and reason in IMPORT_CLASS:
                classes.append(IMPORT_CLASS[reason])
            elif isinstance(reason, str) and "deferral" in reason:
                classes.append(DEFERRAL_CLASS)
            else:
                refuse("unknown_queue_reason", "add the reason to the class table; never guess")
        invoice = text(item.get("invoice_id"), "invalid_import_itemised", 255)
        detail = {
            "reasons": sorted(set(map(str, reasons))),
            "lands": bool(item.get("lands")),
            "legacy_total": item.get("legacy_total"),
        }
        facts.append(Fact(sorted(classes)[0], f"invoice:{invoice}", SRC_IMPORT, None, None, detail))
    return facts


AR_CLASS_PARTITION: Final = "E35"
AR_CLASS_GL_GAP: Final = "E36a"
AR_CLASS_VARIANCE: Final = "E36b"


def from_ar_census(body: Any) -> list[Fact]:
    """The AR opening census receipt (counts, keys, amounts: no names) as open work items. Refuses anything else."""
    if not isinstance(body, dict) or body.get("kind") != "ar-census" or not isinstance(body.get("census_sha256"), str):
        refuse("invalid_ar_census")
    census_sha = body["census_sha256"]
    for name in (
        "excluded_partitions",
        "unapplied_credit_notes",
        "unposted_documents",
        "posted_after_cutoff",
        "variances",
    ):
        if not isinstance(body.get(name, []), list):
            refuse("invalid_ar_census")
    attribution = body.get("gl_attribution")
    if not isinstance(attribution, dict):  # without the GL attribution the E36a items cannot be derived: refuse
        refuse("ar_census_without_gl_attribution", "run the census with the destination chart so 1400 is attributed")
    from erp_v2.importer.ar_attribution import attribution_sha256

    if body.get("gl_attribution_sha256") != attribution_sha256(attribution):  # the split was edited after the census
        refuse("gl_attribution_sha_mismatch")
    facts: list[Fact] = []

    def add(class_code: str, key: str, detail: dict[str, Any]) -> None:
        facts.append(Fact(class_code, key, SRC_AR_CENSUS, None, census_sha, detail))

    signed = {str(h["legacy_key"]): int(h["amount_minor"]) for h in attribution.get("held", []) if isinstance(h, dict)}

    for item in body.get("excluded_partitions", []):
        cust, ccy = (str(x) for x in item["partition"])
        add(
            AR_CLASS_PARTITION,
            f"partition:{cust}:{ccy}",
            {
                "holding": "H-SUB",
                "blockers": sorted({str(b[1]) for b in item["blockers"]}),
                "open_residual_minor": int(item["open_residual_minor"]),
                "currency": ccy,
            },
        )
    for item in body.get("unapplied_credit_notes", []):
        add(
            AR_CLASS_PARTITION,
            f"ar_unapplied_credit_note:{text(item['key'], 'invalid_ar_census', 255)}",
            {
                "work_item": "ar_unapplied_credit_note",
                "holding": "H-SUB",
                "party": list(item["partition"]) if item.get("partition") else None,
                "document_number": item.get("document_number"),
                "amount_minor": item.get("gross_minor"),
                "gl_signed_minor": signed.get(str(item["key"])),  # the amount B-14 itemises on 1400
                "currency": item["partition"][1] if item.get("partition") else None,
                "residual_minor": item.get("residual_minor"),
                "reason": item.get("reason"),
            },
        )
    for item in body.get("unposted_documents", []):
        add(
            AR_CLASS_PARTITION,
            f"doc:{text(item['key'], 'invalid_ar_census', 255)}",
            {"holding": "H-DOC", "status": item.get("status"), "amount_minor": item.get("gross_minor")},
        )
    for item in body.get("posted_after_cutoff", []):  # posted by D but dated after it: GL is in the ledger, held
        key = text(item["key"], "invalid_ar_census", 255)
        add(
            AR_CLASS_PARTITION,
            f"row:{key}",
            {
                "holding": "H-SUB",
                "reason": "row_after_cutoff",
                "kind": item.get("kind"),
                "document_number": item.get("document_number"),
                "amount_minor": item.get("gross_minor"),
                "gl_signed_minor": signed.get(key),
                "currency": item["partition"][1] if item.get("partition") else None,
            },
        )
    for item in attribution.get("parties", []):
        if int(item["custgap_minor"]) != 0:  # GL not explained by the carried or refused items of this party
            cust, ccy = (
                text(item["customer"], "invalid_ar_census", 255),
                text(item["currency"], "invalid_ar_census", 3),
            )
            add(
                AR_CLASS_GL_GAP,
                f"custgap:{cust}:{ccy}",
                {"amount_minor": int(item["custgap_minor"]), "holding": "H-SUB", "currency": ccy},
            )
    for item in attribution.get("unattributed", []):  # includes shared journals (flagged), never split
        journal = text(item["gljournal_id"], "invalid_ar_census", 255)
        add(
            AR_CLASS_GL_GAP,
            f"gljournal:{journal}",
            {
                "amount_minor": int(item["amount_minor"]),
                "holding": "H-SUB",
                "shared": bool(item.get("shared")),
                "currency": item.get("currency"),
            },
        )
    for item in body.get("variances", []):
        add(
            AR_CLASS_VARIANCE,
            f"variance:{text(item['source_key'], 'invalid_ar_census', 255)}",
            {
                "partition": list(item["partition"]),
                "reason": item.get("reason"),
                "amount_minor": int(item["amount_minor"]),
                "basis": "memo",
            },
        )
    return facts


def classify_ap_admission(body: Any) -> tuple[list[tuple[str, str, str, int | None]], list[tuple[str, str]]]:
    """The private AP admission plan files (0600, sha-bound) as ``(classified, unclassified)``.

    ``body`` is the plan of ``payables_history_cli`` (unpaid: ``refusals[{invoice_id, reason}]``) or of
    ``legacy_ap.settled_cli`` (settled: ``invoices[{invoice_id, outcome, reason, ...}]``). ``classified`` rows are
    ``(class, 'invoice:<id>', reason, gl_signed_minor | None)`` for a reason in the CLOSED map;
    ``unclassified`` rows are ``('invoice:<id>', reason)``: such a refusal is NOT explained (the supplier's E37
    ``partygap`` carries it and the
    attribution manifest lists the reason). ``gl_signed_minor`` is read only when the plan row carries a ``residual``
    (the legacy residual; GL-signed amount = its negative); the current plan files do not, so it is then None."""
    from erp_v2.migration_ledger.attribution_rules import ADMISSION_CLASS, SRC_SETTLED, SRC_UNPAID

    if not isinstance(body, dict):
        refuse("invalid_ap_admission")
    if isinstance(body.get("refusals"), list):
        kind, rows = SRC_UNPAID, body["refusals"]
    elif isinstance(body.get("invoices"), list):
        kind, rows = SRC_SETTLED, [r for r in body["invoices"] if isinstance(r, dict) and r.get("outcome") == "refused"]
    else:
        return refuse("invalid_ap_admission")
    classified: list[tuple[str, str, str, int | None]] = []
    unclassified: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("reason"), str):
            refuse("invalid_ap_admission")
        key = "invoice:" + text(row.get("invoice_id"), "invalid_ap_admission", 255)
        reason = row["reason"]
        bare = reason.removeprefix("apply_").removeprefix("legacy_evidence:")
        klass = ADMISSION_CLASS[kind].get(bare)
        if klass is None:
            unclassified.append((key, reason))
            continue
        residual = row.get("residual")
        minor = None if residual is None else -int(Decimal(str(residual)) * 100)
        classified.append((klass, key, reason, minor))
    return classified, unclassified


def from_ap_admission(body: Any) -> list[Fact]:
    """Open work items for landed AP invoices refused at admission: ``invoice:<id>`` under the class of the closed
    reason map (E02 unpaid, E03c settled allocation anomaly, E08 deferral, E11 overpaid). A reason outside the map
    yields NO fact (it is not an explained item; see ``classify_ap_admission``)."""
    classified, _unclassified = classify_ap_admission(body)
    evidence = canonical_sha(body)
    return [
        Fact(klass, key, SRC_AP_ADMISSION, None, evidence, {"reason": reason, "gl_signed_minor": minor})
        for klass, key, reason, minor in classified
    ]


def from_claims_opening(body: Any) -> list[Fact]:
    """The S8 claims-opening apply receipt: one E37 ``claim:<legacy id>`` item per refused claim (no names). Accepts
    only ``kind == "claims-opening"`` whose ``receipt_sha256`` matches its own body; an unknown reason is refused."""
    from erp_v2.claims_opening.reasons import CLASS_CODE, REASONS

    if not isinstance(body, dict) or body.get("kind") != "claims-opening" or not isinstance(body.get("items"), list):
        refuse("invalid_claims_opening")
    stated = body.get("receipt_sha256")
    if not isinstance(stated, str) or canonical_sha({k: v for k, v in body.items() if k != "receipt_sha256"}) != stated:
        refuse("claims_opening_sha_mismatch")
    facts: list[Fact] = []
    for item in body["items"]:
        if not isinstance(item, dict) or item.get("class") != CLASS_CODE:
            refuse("invalid_claims_opening")
        reason = item.get("reason")
        if not isinstance(reason, str) or reason not in REASONS:
            refuse("unknown_queue_reason", "add the reason to the claims reason table; never guess")
        key = text(item.get("key"), "invalid_claims_opening", 255)
        if not key.startswith("claim:") or type(item.get("gl_signed_minor")) is not int:
            refuse("invalid_claims_opening")
        detail = {
            "reason": reason,
            "carried_code": item.get("carried_code"),
            "amount": item.get("amount"),
            "gl_signed_minor": item["gl_signed_minor"],  # the amount B-14 itemises on the carried control account
            "claimant_party_id": item.get("claimant_party_id"),
            "employee_id": item.get("employee_id"),
        }
        facts.append(Fact(CLASS_CODE, key, SRC_CLAIMS, None, stated, detail))
    return facts


def from_admission_reviews(db: Session, tenant: UUID) -> list[Fact]:
    from erp_v2.importer.admission_waivers import REQUIRES_CORRECTING_JOURNAL
    from erp_v2.legacy_ap.models import AdmissionReview

    facts: list[Fact] = []
    for row in db.scalars(sa.select(AdmissionReview).where(AdmissionReview.tenant_id == tenant)):
        waived = sorted(set(row.waived_checks or []))
        detail = {"decision": row.decision, "waived": waived}
        key = f"invoice:{row.legacy_invoice_id}"
        if set(waived) & REQUIRES_CORRECTING_JOURNAL:
            facts.append(
                Fact(E08, key, SRC_REVIEWS, None, row.evidence_sha, {**detail, "requires_correcting_journal": True})
            )
        elif row.decision in REVIEW_OPEN_DECISIONS:
            facts.append(Fact(REVIEW_CLASS[row.decision], key, SRC_REVIEWS, None, row.evidence_sha, detail))
        else:
            facts.append(Fact("E02", key, SRC_REVIEWS, "admitted", row.evidence_sha, detail))
    return facts


# --- reconcile -------------------------------------------------------------------------------------------------


def reconcile(
    db: Session, tenant: UUID, facts: Iterable[Fact], *, loaded_sources: set[str], receipt_sha: str, apply: bool
) -> dict[str, Any]:
    """Merge facts into the register. Returns counts; writes only when ``apply``."""
    facts = list(facts)
    now = datetime.now(UTC)
    have = {
        (r.class_code, r.legacy_key): r
        for r in db.scalars(sa.select(m.MigrationException).where(m.MigrationException.tenant_id == tenant))
    }
    seen: set[tuple[str, str]] = set()
    counts: Counter[str] = Counter()
    for fact in facts:
        key = (fact.class_code, fact.legacy_key)
        if key in seen:
            refuse("duplicate_fact", "one receipt lists the same item twice")
        seen.add(key)
        row = have.get(key)
        resolved_fact = fact.terminal_outcome is not None
        if resolved_fact and not fact.evidence_sha256:
            refuse("resolved_fact_without_evidence")
        if row is None:
            counts["inserted_resolved" if resolved_fact else "inserted_open"] += 1
            if apply:
                db.add(
                    m.MigrationException(
                        tenant_id=tenant,
                        class_code=fact.class_code,
                        legacy_key=fact.legacy_key,
                        source_kind=fact.source_kind,
                        state=m.STATE_RESOLVED if resolved_fact else m.STATE_OPEN,
                        terminal_outcome=fact.terminal_outcome,
                        evidence_sha256=fact.evidence_sha256,
                        fingerprint=fact.fingerprint,
                        source_receipt_sha256=receipt_sha,
                        detail=fact.detail,
                        loaded_at=now,
                        resolved_at=now if resolved_fact else None,
                        updated_at=now,
                    )
                )
            continue
        if row.state == m.STATE_RESOLVED and row.fingerprint == fact.fingerprint:
            counts["carried_resolved"] += 1  # a fingerprinted decision carries over
            continue
        if row.state == m.STATE_RESOLVED:
            counts["reopened"] += 1
            if apply:
                row.reopened_count += 1
        elif resolved_fact:
            counts["resolved"] += 1
        else:
            counts["unchanged_open"] += 1
        if apply:
            row.fingerprint, row.detail, row.source_receipt_sha256, row.updated_at = (
                fact.fingerprint,
                fact.detail,
                receipt_sha,
                now,
            )
            row.source_kind = fact.source_kind
            if resolved_fact:
                row.state, row.terminal_outcome, row.evidence_sha256, row.resolved_at = (
                    m.STATE_RESOLVED,
                    fact.terminal_outcome,
                    fact.evidence_sha256,
                    now,
                )
            else:
                row.state, row.terminal_outcome, row.resolved_at = m.STATE_OPEN, None, None
    orphans = [
        k for k, r in have.items() if r.state == m.STATE_OPEN and r.source_kind in loaded_sources and k not in seen
    ]
    counts["orphan_open"] = len(orphans)
    if apply:
        db.flush()
    return dict(counts)


def resolve(
    db: Session, tenant: UUID, *, class_code: str, legacy_key: str, outcome: str, evidence_sha256: str
) -> m.MigrationException:
    """Finance's decision closes one item with a terminal outcome and an evidence sha."""
    if outcome not in m.TERMINAL_OUTCOMES:
        refuse("invalid_terminal_outcome")
    sha_text(evidence_sha256, "evidence_sha_required")
    row = db.scalar(
        sa.select(m.MigrationException).where(
            m.MigrationException.tenant_id == tenant,
            m.MigrationException.class_code == class_code,
            m.MigrationException.legacy_key == legacy_key,
        )
    )
    if row is None:
        refuse("exception_unknown")
    if row.state == m.STATE_RESOLVED:
        if row.terminal_outcome == outcome and row.evidence_sha256 == evidence_sha256:
            return row
        refuse("exception_already_resolved")
    row.state, row.terminal_outcome, row.evidence_sha256 = m.STATE_RESOLVED, outcome, evidence_sha256
    row.resolved_at = row.updated_at = datetime.now(UTC)
    db.flush()
    return row


def _class_row(db: Session, tenant: UUID, code: str, key: str):
    return db.scalar(
        sa.select(m.MigrationException).where(
            m.MigrationException.tenant_id == tenant,
            m.MigrationException.class_code == code,
            m.MigrationException.legacy_key == key,
        )
    )


def add_item(
    db: Session, tenant: UUID, *, class_code: str, legacy_key: str, evidence_sha256: str, operator: str
) -> m.MigrationException:
    """Governed manual add of a Finance item: the class is from the closed list; the item starts OPEN."""
    from erp_v2.migration_ledger.classes import CLASSES

    if class_code not in CLASSES:
        refuse("unknown_exception_class")
    key = text(legacy_key, "legacy_key_required", 255)
    if key.startswith("class:"):
        refuse("legacy_key_reserved")
    sha_text(evidence_sha256, "evidence_sha_required")
    existing = _class_row(db, tenant, class_code, key)
    if existing is not None:
        refuse("exception_exists")
    now = datetime.now(UTC)
    detail = {"added_by": text(operator, "operator_ref_required")}
    row = m.MigrationException(
        tenant_id=tenant,
        class_code=class_code,
        legacy_key=key,
        source_kind=SRC_MANUAL,
        state=m.STATE_OPEN,
        evidence_sha256=evidence_sha256,
        fingerprint=canonical_sha({"c": class_code, "k": key, "d": detail}),
        source_receipt_sha256=evidence_sha256,
        detail=detail,
        loaded_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def declare_na(
    db: Session, tenant: UUID, *, class_code: str, reason: str, evidence_sha256: str, operator: str
) -> m.MigrationException:
    """Declare an inventory class not applicable: a RESOLVED ``not_applicable`` row (``class:<code>``) with a
    reason, the
    declarer and the plan sha, in the same table under the same immutability triggers."""
    from erp_v2.migration_ledger.classes import CLASSES, NA_REASON_MAX, PLAN_SHA256

    if class_code not in CLASSES:
        refuse("unknown_exception_class")
    sha_text(evidence_sha256, "evidence_sha_required")
    why = text(reason, "reason_required", NA_REASON_MAX)
    key = f"class:{class_code}"
    existing = _class_row(db, tenant, class_code, key)
    if existing is not None:
        if existing.evidence_sha256 == evidence_sha256 and existing.detail.get("reason") == why:
            return existing
        refuse("not_applicable_already_declared")
    now = datetime.now(UTC)
    detail = {
        "reason": why,
        "declared_by": text(operator, "operator_ref_required"),
        "declared_at": now.isoformat(),
        "plan_sha256": PLAN_SHA256,
    }
    row = m.MigrationException(
        tenant_id=tenant,
        class_code=class_code,
        legacy_key=key,
        source_kind=SRC_NA,
        state=m.STATE_RESOLVED,
        terminal_outcome="not_applicable",
        evidence_sha256=evidence_sha256,
        fingerprint=canonical_sha({"c": class_code, "k": key, "d": {"reason": why}}),
        source_receipt_sha256=evidence_sha256,
        detail=detail,
        loaded_at=now,
        resolved_at=now,
        updated_at=now,
    )
    db.add(row)
    db.flush()
    return row


def coverage(db: Session, tenant: UUID) -> dict[str, Any]:
    """Every class in the closed list needs at least one row (a fact, a manual item or a not-applicable declaration)."""
    from erp_v2.migration_ledger.classes import CLASSES

    have = set(
        db.scalars(
            sa.select(m.MigrationException.class_code).where(m.MigrationException.tenant_id == tenant).distinct()
        )
    )
    missing = [c for c in CLASSES if c not in have]
    na = sorted(
        db.scalars(
            sa.select(m.MigrationException.class_code).where(
                m.MigrationException.tenant_id == tenant, m.MigrationException.terminal_outcome == "not_applicable"
            )
        )
    )
    return {"missing": missing, "not_applicable": na, "complete": not missing}


def signature_summary(db: Session, tenant: UUID) -> dict[str, Any]:
    """Register counts by class and the not-applicable list, recorded at signature."""
    rows = db.execute(
        sa.select(m.MigrationException.class_code, m.MigrationException.state, sa.func.count())
        .where(m.MigrationException.tenant_id == tenant)
        .group_by(m.MigrationException.class_code, m.MigrationException.state)
    )
    by: dict[str, dict[str, int]] = {}
    for cls, state, n in rows:
        by.setdefault(cls, {})[state] = n
    cov = coverage(db, tenant)
    return {
        "by_class": dict(sorted(by.items())),
        "not_applicable": cov["not_applicable"],
        "missing_classes": cov["missing"],
    }


def counts(db: Session, tenant: UUID) -> dict[str, Any]:
    rows = db.execute(
        sa.select(m.MigrationException.state, m.MigrationException.class_code, sa.func.count())
        .where(m.MigrationException.tenant_id == tenant)
        .group_by(m.MigrationException.state, m.MigrationException.class_code)
    )
    by: dict[str, dict[str, int]] = {m.STATE_OPEN: {}, m.STATE_RESOLVED: {}}
    for state, cls, n in rows:
        by[state][cls] = n
    return {
        "open": sum(by[m.STATE_OPEN].values()),
        "resolved": sum(by[m.STATE_RESOLVED].values()),
        "open_by_class": dict(sorted(by[m.STATE_OPEN].items())),
    }


def _post_flip_tools_unused(db: Session, tenant: UUID) -> list[str]:
    """Rule 0.2: B-1 reviews (#67), B-2 void/post decisions (#69) and IAS 8 opening journals are post-flip Finance
    tools. Any record of their use before the flip means a journal the legacy never posted is in the v2 ledger (it
    would count as v2-native in the bridge), so the gate refuses."""
    from erp_v2.held_drafts.models import OUTCOME_QUEUED, HeldDraftDecision
    from erp_v2.legacy_ap.models import AdmissionReview

    used = (
        db.scalar(sa.select(sa.func.count()).select_from(AdmissionReview).where(AdmissionReview.tenant_id == tenant))
        or db.scalar(
            sa.select(sa.func.count())
            .select_from(HeldDraftDecision)
            .where(HeldDraftDecision.tenant_id == tenant, HeldDraftDecision.outcome != OUTCOME_QUEUED)
        )
        or db.scalar(
            sa.select(sa.func.count())
            .select_from(m.OpeningJournal)
            .where(m.OpeningJournal.tenant_id == tenant, m.OpeningJournal.kind == m.KIND_IAS8)
        )
    )
    return ["post_flip_tool_used_before_flip"] if used else []


def _claims_reclass_matches_admissions(db: Session, tenant: UUID) -> list[str]:
    """S8: with historical claim receipts there is exactly one posted claim-family reclass journal and its
    fingerprint equals the set fingerprint recomputed from the receipts; with none there is no such journal."""
    from dotmac_accounting.contracts import JournalStatus

    from erp_v2.claims_opening import reclass
    from erp_v2.claims_opening.reasons import ClaimsRefusal

    try:
        journal = reclass.posted_reclass(db, tenant)
        expected = reclass.recomputed_fingerprint(db, tenant)
    except ClaimsRefusal:
        return ["claims_reclass_matches_admissions"]
    if expected is None:
        return ["claims_reclass_matches_admissions"] if journal is not None else []
    if journal is None or journal.status != JournalStatus.POSTED or journal.source_fingerprint != expected:
        return ["claims_reclass_matches_admissions"]
    return []


def _vat_deferral_tie(db: Session, tenant: UUID) -> list[str]:
    from erp_v2.billing_gl import vat_tie

    return vat_tie.check(db, tenant)


# The section-4 checks of profile ``as_is_v1`` (AS-IS-MIGRATION-REPLAN, sections 4.1-4.5): name -> ``check(db, tenant)``
# returning its refusal reasons, or None while the owner that wires it is not on main. EVERY None refuses the gate
# (``profile_checks_unbuilt``), so the gate can never pass with an unbuilt check. An owner PR replaces its None with the
# function; deleting a name fails the pinned test in tests/test_migration_ledger_pg.py (the set is pinned to the spec).
# The exact ties of the signed bridge, the ledger comparison and the signature are checked inline in ``gate``.
AS_IS_V1_CHECKS: Final[dict[str, Callable[[Session, UUID], list[str]] | None]] = {
    "completeness_per_module_currency": None,  # 4.1: legacy = landed + held per module x currency (B-13/B-14/#72)
    "control_ties_per_currency": None,  # 4.2: every control tie per currency (the inline ties net all currencies)
    "prepayment_tie_r1": None,  # 4.2: prepayment == R1 available_credit + prepaid_funding (billing a13)
    "holding_ties": None,  # 4.3: holding account == open register items; migration_holding posted once (B-14)
    "setup_keyed_accounts": None,  # 4.5: every keyed account exists, active and postable (B-10-lite)
    "setup_control_and_tax_codes_exist_once": None,  # 4.5
    "setup_vat_deferral_pair": None,  # 4.5: the VAT codes have the deferral pair set
    "setup_periods": None,  # 4.5: FY2025 holds the opening and is LOCKED; FY2026 and the cutover month OPEN
    "setup_writer_role_m1": None,  # 4.5: the writer role passes the M1 checks (#72)
    "straddle_reproduced": None,  # STRADDLE-SPEC (W8): every E39 journal has its migration_straddle journals (B-14)
    "e15_subkobo_posted": None,  # E15: one migration_subkobo journal per key = legacy lines (6 dp) + ONE residue line
    "post_flip_tools_unused": _post_flip_tools_unused,  # rule 0.2 (built)
    "claims_reclass_matches_admissions": _claims_reclass_matches_admissions,  # S8 (built)
    "vat_deferral_tie": _vat_deferral_tie,  # R8 C5 (built): GL 1455 == positions + late bases (billing_gl.vat_tie)
}


def profile_checks_pending() -> list[str]:
    return sorted(name for name, check in AS_IS_V1_CHECKS.items() if check is None)


def gate(db: Session, tenant: UUID) -> dict[str, Any]:
    """The flip gate, profile ``as_is_v1``: the latest bridge signed under this profile (body re-hashed), the
    recomputed v2 ledger equal to the bridge and unmoved since signature, and every gated control account tied (or
    named-unavailable, which refuses). The open count, class coverage, 2030, 2110 are reported only."""
    from erp_v2.migration_ledger import ledger_check

    c = counts(db, tenant)
    cov = coverage(db, tenant)
    row = bridge.latest(db, tenant)
    signed = False
    version = sha = None
    reasons: list[str] = []
    reports: dict[str, Any] = {}
    pending = profile_checks_pending()
    if pending:
        reasons.append("profile_checks_unbuilt")
    for check in AS_IS_V1_CHECKS.values():
        if check is not None:
            reasons.extend(check(db, tenant))
    if row is None:
        reasons.append("no_bridge_version")
    else:
        version, sha = row.version, row.sha256
        try:
            body = bridge.verified_body(row)
            signed = row.signed_at is not None and row.ready
        except LedgerRefused:
            body, signed = None, False
        if not signed:
            reasons.append("latest_bridge_not_signed")
        else:
            if body.get("gate_profile") != ledger_check.GATE_PROFILE:
                reasons.append("gate_profile_changed_since_signature")
            if ledger_check.difference_rows(db, tenant, body):
                reasons.append("v2_ledger_differs_from_bridge")
            state = ledger_check.ledger_state(db, tenant)
            was = row.signed_state or {}
            if state["v2_posted_sha256"] != was.get("v2_posted_sha256") or state["controls"] != was.get("controls"):
                reasons.append("ledger_moved_since_signature")
            if body.get("control_lists") != state["control_lists"]:
                reasons.append("control_lists_changed_since_signature")
            reasons.extend(v["reason"] for v in state["controls"].values() if not v["ok"])
            reports = state["reports"]
    return {
        "passed": not reasons,
        "profile": ledger_check.GATE_PROFILE,
        "reasons": reasons,
        "profile_checks_pending": pending,
        "reports": {
            "open_count": c["open"],
            "resolved_count": c["resolved"],
            "open_by_class": c["open_by_class"],
            "classes_missing": cov["missing"],
            "report_balances": reports,
        },
        "open_count": c["open"],
        "resolved_count": c["resolved"],
        "open_by_class": c["open_by_class"],
        "classes_missing": cov["missing"],
        "latest_bridge_version": version,
        "latest_bridge_sha256": sha,
        "latest_bridge_signed": signed,
    }
