# ruff: noqa: E501
"""R8 G1 (plan 6A, F7 packet B2): derive each late-item owner command from database facts and SEAL it.

``holding release`` for a 1400 item needs a full billing a15 ``RecordOpeningLateDebitV1`` / ``RecordOpeningLateCreditV1``.
Nothing may be typed: this module builds every command from the admitted 1400 holding item, the loaded late VAT bases,
the opening admissions and window, and the legacy invoice or credit note (identity and totals as recorded). It is
READ ONLY (no database write; the only writes are the output files) and a pure function of those facts: the same inputs
give the same bytes.

A sealed file is an envelope ``{format, facts, command, seal_sha256}``. ``seal_sha256`` is the canonical sha of the other
three. ``facts`` names what the command was derived from; ``verify_facts`` (called by the 1400 adapter inside the release
transaction) re-derives every database-checkable fact and refuses on any difference. A tampered file fails the seal; a
re-sealed one fails the DB facts or the approved seal sha the operator passes to ``release --seal-sha``.

Design rules (each is a refusal, never a guess):

* exact per-treatment tax: the command's snapshots are the legacy ``invoice_line_tax`` rows as recorded; the per-treatment
  tax must equal the loaded basis (checked here and again by the adapter's ``preview_debit``);
* a credit's ``source_total`` is the legacy note total and must equal the loaded basis total;
* credit shares are ``vat.shares``: CUMULATIVE HALF_EVEN, the function the release itself uses (never re-implemented);
* a debit's amount is the legacy residual at the cutoff; a credit's amount is the holding item's outstanding;
* ``command_id`` is uuid5 over (window, legacy key, kind); ``occurred_at`` is the sealed capture's economic cutoff.

Every command is also run through ``OpeningLateItemAdapter.preview`` (parse, window, hold list, key in population, basis,
tax, shares, target state) on the plan's read-only session, so a command that billing's release would refuse is a
listed refusal here, before anything is approved.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid5

import sqlalchemy as sa
from dotmac_billing import OpeningLateSourceV1, get_opening_window
from dotmac_billing.contracts import (
    AppliedTaxSnapshotV1,
    DueDateBasisV1,
    PartyDocumentSnapshotV1,
    PaymentInstructionsSnapshotV1,
    PostalAddressSnapshotV1,
    PresentationAssetReferenceV1,
    ServicePeriodEvidenceV1,
    ServicePeriodStatus,
)
from dotmac_billing.errors import BillingError
from dotmac_billing.models import BillingDocument, OpeningReceivableBasis
from dotmac_billing.opening_receivable_contracts import OpeningCollectionEvidenceV1, OpeningOriginalDocumentV1
from dotmac_kernel.cache import TenantScope
from dotmac_kernel.money import Currency, Money
from sqlalchemy.orm import Session

from erp_v2.billing_gl import late_bases
from erp_v2.billing_gl.models import BASIS_CREDIT_NOTE, BASIS_LATE_INVOICE, LateBasis, LateBasisLoad
from erp_v2.holdings import late_adapter
from erp_v2.holdings.attribution import CENSUS_PARTY_KIND, UNAPPLIED_CN, Party
from erp_v2.holdings.errors import HoldingRefused, refuse
from erp_v2.holdings.late_legacy import LegacyDoc, LegacyFacts, exact
from erp_v2.holdings.models import SOURCE_KIND, Holding
from erp_v2.importer.ar_opening_models import ArOpeningAdmission
from erp_v2.importer.billing_opening import MAPPING_VERSION
from erp_v2.migration_ledger import models as m
from erp_v2.migration_ledger.common import LedgerRefused, canonical_sha, fmt, sha_text, strict_json

FORMAT: Final = "erp.holdings.late-command.v1"
MANIFEST_FORMAT: Final = "erp.holdings.late-commands.v1"
ENVELOPE_KEYS: Final = frozenset({"format", "facts", "command", "seal_sha256"})
CODE: Final = "1400"
PLACEHOLDER_ACTOR: Final = str(UUID(int=0))  # parse and preview never read the actor; release injects the real one
UNAPPLIED_CN_PREFIX: Final = f"{UNAPPLIED_CN}:"
POLICY_ID: Final = "legacy-erp-as-recorded"
POLICY_VERSION: Final = "1"
JURISDICTION: Final = "NG"
COMMAND_NS: Final = UUID("5b0d1f0e-3f0a-5c7e-9b6a-0b14c0de0007")
ZERO: Final = Decimal(0)


def wired_adapter() -> Any:
    """The 1400 owner the release itself uses (``default_adapters``): this module never constructs the adapter."""
    from erp_v2.holdings import release

    return release.default_adapters()[CODE]


# ------------------------------------------------------------------------------------------- encoding and seal


def encode(value: Any) -> Any:
    """A billing command value as the strict JSON ``late_adapter.parse_command`` decodes (money and decimals as text)."""
    if isinstance(value, Money):
        return {
            "amount": format(value.amount, "f"),
            "currency": value.currency.code,
            "minor_units": value.currency.minor_units,
        }
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: encode(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, tuple):
        return [encode(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, UUID):
        return str(value)
    return value


def command_body(kind: str, typed: Any) -> dict[str, Any]:
    """The owner command file body: ``kind`` plus the billing fields, WITHOUT scope and actor (ERP supplies both)."""
    body = encode(typed)
    body.pop("scope")
    body.pop("actor_ref")
    return {"kind": kind, **body}


def seal_sha(facts: Mapping[str, Any], command: Mapping[str, Any]) -> str:
    return canonical_sha({"format": FORMAT, "facts": facts, "command": command})


def seal(facts: Mapping[str, Any], command: Mapping[str, Any]) -> dict[str, Any]:
    return {"format": FORMAT, "facts": dict(facts), "command": dict(command), "seal_sha256": seal_sha(facts, command)}


def file_bytes(envelope: Mapping[str, Any]) -> bytes:
    return (json.dumps(envelope, sort_keys=True, separators=(",", ":")) + "\n").encode()


def is_envelope(command: object) -> bool:
    return isinstance(command, Mapping) and command.get("format") == FORMAT


def bare_of(command: Mapping[str, Any]) -> Mapping[str, Any]:
    """The owner command inside an envelope (unchecked: lock keys only); a bare command is returned as it is."""
    inner = command.get("command") if is_envelope(command) else None
    return inner if isinstance(inner, Mapping) else command


def open_envelope(command: object, *, expected_seal: str) -> dict[str, Any]:
    """The envelope, refused unless it is exactly ``FORMAT``'s shape, its seal holds and it is the approved seal."""
    sha_text(expected_seal, "seal_sha_required")
    if not is_envelope(command):
        refuse("owner_command_unsealed", "the owner command is not a sealed file from late-commands plan")
    assert isinstance(command, Mapping)  # noqa: S101 (narrowing for the type checker)
    if (
        set(command) != ENVELOPE_KEYS
        or not isinstance(command["facts"], dict)
        or not isinstance(command["command"], dict)
    ):
        refuse("late_command_envelope_invalid")
    if seal_sha(command["facts"], command["command"]) != command["seal_sha256"]:
        refuse("late_command_seal_mismatch", "the file was altered after it was sealed")
    if command["seal_sha256"] != expected_seal:
        refuse("late_command_seal_not_approved", "the file's seal is not the approved seal")
    return dict(command)


# --------------------------------------------------------------------------------------------- database reads


@dataclass(frozen=True, slots=True)
class Item:
    exception_id: UUID
    key: str
    party: Party | None
    reclass: Decimal
    outstanding: Decimal
    origin_key: str | None
    reason: str | None


def read_items(db: Session, tenant: UUID) -> dict[str, Item]:
    """The OPEN 1400 holding items (a reclass row exists, outstanding not zero), by register key. Read only."""
    exceptions = list(
        db.scalars(
            sa.select(m.MigrationException).where(
                m.MigrationException.tenant_id == tenant,
                m.MigrationException.source_kind == SOURCE_KIND,
                m.MigrationException.state == m.STATE_OPEN,
            )
        )
    )
    holdings = list(
        db.scalars(
            sa.select(Holding).where(
                Holding.tenant_id == tenant, Holding.exception_id.in_([e.id for e in exceptions] or [UUID(int=0)])
            )
        )
    )
    out: dict[str, Item] = {}
    for exc in exceptions:
        rows = [h for h in holdings if h.exception_id == exc.id]
        reclass = next((h for h in rows if h.kind == "reclass"), None)
        outstanding = sum((Decimal(h.amount) for h in rows), ZERO)
        if reclass is None or reclass.control_code != CODE or outstanding == 0:
            continue
        detail = exc.detail or {}
        raw = detail.get("party")
        origin = detail.get("origin") or {}
        out[exc.legacy_key] = Item(
            exc.id,
            exc.legacy_key,
            None if not raw else Party(str(raw["kind"]), str(raw["key"])),
            Decimal(reclass.amount),
            outstanding,
            None if not origin else str(origin.get("legacy_key")),
            detail.get("reason"),
        )
    return out


def read_accounts(db: Session, tenant: UUID) -> dict[tuple[str, str], UUID]:
    """(legacy customer key, currency) -> the billing account the opening import admitted for it."""
    return {
        (row.source_account_key, row.currency): row.billing_account_id
        for row in db.scalars(sa.select(ArOpeningAdmission).where(ArOpeningAdmission.tenant_id == tenant))
    }


def party_gap_key(currency: str, customer_key: str) -> str:
    """The register key of a party's gap item (``attribution.itemise``: ``partygap:<code>:<ccy>:<party key>``)."""
    return f"partygap:{CODE}:{currency}:{customer_key}"


def basis_facts(db: Session, tenant: UUID, rows: Mapping[str, LateBasis]) -> dict[str, Any]:
    """What a command was derived from on the basis side: the effective rows and the loads they came from."""
    load_ids = sorted({r.load_id for r in rows.values()}, key=str)
    loads = {
        load.id: load
        for load in db.scalars(
            sa.select(LateBasisLoad).where(LateBasisLoad.tenant_id == tenant, LateBasisLoad.id.in_(load_ids))
        )
    }
    body = {
        "rows": [
            {
                "treatment": t,
                "total": fmt(Decimal(r.total)),
                "tax": fmt(Decimal(r.tax)),
                "deferred": None if r.deferred is None else fmt(Decimal(r.deferred)),
            }
            for t, r in sorted(rows.items())
        ],
        "loads": [
            {"id": str(i), "generation": loads[i].generation, "late_file_sha256": loads[i].late_file_sha256}
            for i in load_ids
        ],
    }
    return {**body, "sha256": canonical_sha(body)}


# ------------------------------------------------------------------------------------------------- the plan


@dataclass(frozen=True, slots=True)
class Binding:
    """What ties this plan to the extract the bases were loaded from."""

    late_file_sha256: str
    legacy_fingerprint_sha256: str


@dataclass(frozen=True, slots=True)
class Entry:
    kind: str
    exception_key: str
    legacy_key: str
    amount: Decimal
    envelope: dict[str, Any]

    @property
    def data(self) -> bytes:
        return file_bytes(self.envelope)


@dataclass(frozen=True, slots=True)
class Refused:
    kind: str
    legacy_key: str
    exception_key: str | None
    code: str


@dataclass(slots=True)
class Plan:
    tenant_id: UUID
    window_id: UUID
    binding: Binding
    entries: list[Entry] = field(default_factory=list)
    refused: list[Refused] = field(default_factory=list)
    ignored_items: int = 0

    def manifest(self, names: list[str]) -> dict[str, Any]:
        body = {
            "format": MANIFEST_FORMAT,
            "tenant_id": str(self.tenant_id),
            "window_id": str(self.window_id),
            "late_file_sha256": self.binding.late_file_sha256,
            "legacy_fingerprint_sha256": self.binding.legacy_fingerprint_sha256,
            "entries": [
                {
                    "index": i,
                    "file": names[i - 1],
                    "kind": e.kind,
                    "exception_key": e.exception_key,
                    "legacy_key": e.legacy_key,
                    "amount": fmt(e.amount),
                    "seal_sha256": e.envelope["seal_sha256"],
                    "file_sha256": canonical_file_sha(e),
                }
                for i, e in enumerate(self.entries, start=1)
            ],
            "refused": [
                {"kind": r.kind, "legacy_key": r.legacy_key, "exception_key": r.exception_key, "code": r.code}
                for r in self.refused
            ],
            "ignored_items": self.ignored_items,
        }
        return {**body, "manifest_sha256": canonical_sha(body)}


def canonical_file_sha(entry: Entry) -> str:
    return hashlib.sha256(entry.data).hexdigest()


@dataclass(slots=True)
class _Ctx:
    db: Session
    tenant: UUID
    scope: TenantScope
    window_id: UUID
    capture_ns: tuple[str, str]
    cutoff_at: datetime
    functional: str
    legacy: LegacyFacts
    binding: Binding
    seller: PartyDocumentSnapshotV1
    items: dict[str, Item]
    accounts: dict[tuple[str, str], UUID]
    carried: set[str]
    adapter: Any
    reserved: dict[str, Decimal] = field(default_factory=dict)
    targets: set[UUID] = field(default_factory=set)


def _utc_day_end(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _money(amount: Decimal, currency: str) -> Money:
    return Money(exact(amount), Currency(currency, 2))


def command_id(window_id: UUID, legacy_key: str, kind: str) -> str:
    return str(uuid5(COMMAND_NS, f"{window_id}:{legacy_key}:{kind}"))


def _evidence(binding: Binding, doc: LegacyDoc, kind: str) -> tuple[str, str]:
    ref = f"late-bases:{binding.late_file_sha256}:{doc.key}"[:255]
    digest = canonical_sha(
        {
            "domain": "erp.holdings.late-command.evidence.v1",
            "late_file_sha256": binding.late_file_sha256,
            "legacy_fingerprint_sha256": binding.legacy_fingerprint_sha256,
            "kind": kind,
            "legacy_key": doc.key,
            "legacy_document_sha256": doc.digest,
        }
    )
    return ref, digest


def _usable(rows: Mapping[str, LateBasis]) -> Mapping[str, LateBasis]:
    if not rows:
        refuse("late_vat_basis_missing")
    for row in rows.values():
        if row.deferred is None:
            refuse(f"late_vat_basis_e38:{row.e38_reason}"[:80])
    return rows


def _customer(ctx: _Ctx, customer_key: str) -> PartyDocumentSnapshotV1:
    from erp_v2.importer.ar_opening_cli import ADDRESS_NOT_RECORDED

    name = ctx.legacy.customer_names.get(customer_key)
    if not name:
        refuse("late_customer_snapshot_missing")
    return PartyDocumentSnapshotV1(
        legal_name=name, address=PostalAddressSnapshotV1(line_one=ADDRESS_NOT_RECORDED, country_code=JURISDICTION)
    )


def _original(ctx: _Ctx, doc: LegacyDoc) -> OpeningOriginalDocumentV1:
    """The source document as the legacy invoice recorded it (the opening import's own shape, plus the tax snapshots)."""
    ccy = doc.currency
    if doc.subtotal + doc.tax_total != doc.total:
        refuse("late_source_totals_inconsistent")
    snapshots = tuple(
        AppliedTaxSnapshotV1(
            treatment_code=t.treatment,
            jurisdiction_code=JURISDICTION,
            policy_id=POLICY_ID,
            policy_version=POLICY_VERSION,
            rate=t.rate,
            taxable_basis=_money(t.base, ccy),
            tax_amount=_money(t.tax, ccy),
        )
        for t in doc.taxes
    )
    if sum((t.tax for t in doc.taxes), ZERO) != doc.tax_total:
        refuse("late_debit_tax_disagrees", "the recorded tax lines do not sum to the document tax")
    return OpeningOriginalDocumentV1(
        document_number=doc.number,
        issued_at=doc.issued_at,
        documentary_reference=f"legacy:invoice:{doc.key}",
        documentary_digest=doc.digest,
        subtotal=_money(doc.subtotal, ccy),
        tax_total=_money(doc.tax_total, ccy),
        grand_total=_money(doc.total, ccy),
        seller=ctx.seller,
        customer=_customer(ctx, doc.customer_key),
        party_tax_identities=(),
        tax_snapshots=snapshots,
        fx_snapshot=None,
        tax_evidence_ref=f"legacy:{doc.key}",
        fx_evidence_ref=f"legacy:{doc.key}",
        document_profile_code="legacy-erp-invoice",
        document_profile_version="1",
        payment_instructions=PaymentInstructionsSnapshotV1(method_code="bank_transfer"),
        brand_asset=PresentationAssetReferenceV1(status="none"),
        locale="en-NG",
        timezone="Africa/Lagos",
    )


def _collection(doc: LegacyDoc) -> OpeningCollectionEvidenceV1:
    authority = "legacy-erp-readonly-export"
    return OpeningCollectionEvidenceV1(
        status="unknown_unverified",
        subject_ref=None,
        service_ref=None,
        collection_timing=None,
        service_period=ServicePeriodEvidenceV1(status=ServicePeriodStatus.UNKNOWN_UNVERIFIED),
        due_at=doc.due_at,
        due_date_basis=DueDateBasisV1.unknown_unverified(
            source_authority=authority, evidence_ref=f"legacy:invoice:{doc.key}"
        ),
        source_authority=authority,
        evidence_ref=f"legacy:invoice:{doc.key}",
        mapping_version=MAPPING_VERSION,
    )


def _source(ctx: _Ctx, key: str, number: str | None = None) -> OpeningLateSourceV1:
    return OpeningLateSourceV1(ctx.capture_ns[0], ctx.capture_ns[1], key, number)


def _roundtrip(ctx: _Ctx, kind: str, typed: Any) -> dict[str, Any]:
    """The file body, and proof that the strict decoder rebuilds exactly this command from it."""
    body = command_body(kind, typed)
    parsed = late_adapter.parse_command(ctx.tenant, {**body, late_adapter.ACTOR_KEY: PLACEHOLDER_ACTOR}).typed
    if parsed != dataclasses.replace(typed, actor_ref=PLACEHOLDER_ACTOR):
        refuse("late_command_unserialisable", "the command does not survive its own JSON round trip")
    return body


def _preview(ctx: _Ctx, body: Mapping[str, Any], item: Item, amount: Decimal) -> None:
    """Run the release's own owner preview on the plan's read-only session, then the release's own item checks."""
    out = ctx.adapter.preview(ctx.db, ctx.tenant, command={**body, "actor_ref": PLACEHOLDER_ACTOR})
    if item.party is None or out.party != item.party:
        refuse("release_amount_invalid", "the command does not name the item's party")
    delta = out.delta
    remaining = abs(item.outstanding) - ctx.reserved.get(item.key, ZERO)
    if delta == 0 or (delta > 0) != (item.reclass > 0) or abs(delta) > remaining or abs(delta) != amount:
        refuse("late_item_amount_invalid", "the command's delta does not fit the item's open difference")


def _facts(
    ctx: _Ctx, kind: str, item: Item, doc: LegacyDoc, amount: Decimal, account: UUID, basis: dict[str, Any]
) -> dict[str, Any]:
    return {
        "tenant_id": str(ctx.tenant),
        "window_id": str(ctx.window_id),
        "kind": kind,
        "exception_key": item.key,
        "exception_id": str(item.exception_id),
        "party": {"kind": item.party.kind, "key": item.party.key} if item.party else None,
        "legacy_key": doc.key,
        "legacy_number": doc.number,
        "legacy_total": fmt(doc.total),
        "legacy_tax_total": fmt(doc.tax_total),
        "legacy_document_sha256": doc.digest,
        "legacy_fingerprint_sha256": ctx.binding.legacy_fingerprint_sha256,
        "amount": fmt(amount),
        "billing_account_id": str(account),
        "basis": basis,
    }


def _plan_debit(ctx: _Ctx, key: str, rows: Mapping[str, LateBasis]) -> Entry:
    doc = ctx.legacy.docs.get(key) or refuse("late_legacy_document_missing")
    if doc.is_credit_note:
        refuse("late_legacy_document_is_credit_note")
    if doc.currency != ctx.functional:
        refuse("late_fx_unsupported", "late items are functional-currency only")
    rows = _usable(rows)
    if key in ctx.carried:
        refuse("late_debit_key_carried", "the invoice is carried by the opening")
    if late_bases.key_in_use(ctx.db, ctx.tenant, BASIS_LATE_INVOICE, key):
        refuse("late_item_already_recorded")
    if not 0 < doc.residual <= doc.total:
        refuse("late_debit_residual_invalid", "the legacy residual is not positive and within the total")
    account = ctx.accounts.get((doc.customer_key, doc.currency)) or refuse("late_party_unresolved")
    item = ctx.items.get(party_gap_key(doc.currency, doc.customer_key)) or refuse(
        "late_item_missing", "no open party-gap holding item for the document's customer"
    )
    if item.party != Party(CENSUS_PARTY_KIND, doc.customer_key) or item.reclass <= 0:
        refuse("late_item_mismatch", "the party-gap item is not a debit-side item of this customer")
    original = _original(ctx, doc)
    ref, digest = _evidence(ctx.binding, doc, "debit")
    typed = late_adapter.debit_command(
        scope=ctx.scope,
        billing_account_id=account,
        source=_source(ctx, key),
        original=original,
        amount=_money(doc.residual, doc.currency),
        collection=_collection(doc),
        evidence_ref=ref,
        evidence_digest=digest,
        actor_ref=PLACEHOLDER_ACTOR,
        command_id=command_id(ctx.window_id, key, "debit"),
        occurred_at=ctx.cutoff_at,
    )
    body = _roundtrip(ctx, "debit", typed)
    _preview(ctx, body, item, doc.residual)
    facts = _facts(ctx, "debit", item, doc, doc.residual, account, basis_facts(ctx.db, ctx.tenant, rows))
    facts["legacy_residual"] = fmt(doc.residual)
    ctx.reserved[item.key] = ctx.reserved.get(item.key, ZERO) + doc.residual
    return Entry("debit", item.key, key, doc.residual, seal(facts, body))


def _open_targets(ctx: _Ctx, account: UUID) -> list[UUID]:
    """D4 default: the account's issued invoices, oldest first (issue time, then id)."""
    return list(
        ctx.db.scalars(
            sa.select(BillingDocument.id)
            .where(
                BillingDocument.tenant_id == ctx.tenant,
                BillingDocument.billing_account_id == account,
                BillingDocument.document_kind == "invoice",
                BillingDocument.lifecycle == "issued",
            )
            .order_by(BillingDocument.issued_at, BillingDocument.id)
        )
    )


def _plan_credit(ctx: _Ctx, item: Item, note_key: str, rows: Mapping[str, LateBasis]) -> Entry:
    from dotmac_billing import get_document_exposure

    doc = ctx.legacy.docs.get(note_key) or refuse("late_legacy_document_missing")
    if not doc.is_credit_note:
        refuse("late_legacy_document_not_credit_note")
    if doc.currency != ctx.functional:
        refuse("late_fx_unsupported", "late items are functional-currency only")
    rows = _usable(rows)
    if {Decimal(r.total) for r in rows.values()} != {doc.total}:
        refuse("late_credit_source_total_differs", "the legacy note total differs from the loaded basis total")
    if item.party != Party(CENSUS_PARTY_KIND, doc.customer_key) or item.reclass >= 0:
        refuse("late_item_mismatch", "the item is not a credit-side item of the note's customer")
    amount = -item.outstanding
    if amount <= 0 or amount > doc.total:
        refuse("late_credit_exceeds_note", "the item's open difference is not within the note total")
    account = ctx.accounts.get((doc.customer_key, doc.currency)) or refuse("late_party_unresolved")
    ref, digest = _evidence(ctx.binding, doc, "credit")
    candidates = [t for t in _open_targets(ctx, account) if t not in ctx.targets]
    if not candidates:
        refuse("late_credit_no_open_invoice", "the party has no open invoice to credit (it stays in holding)")
    last = "late_credit_no_open_invoice"
    for target in candidates:
        typed = late_adapter.credit_command(
            scope=ctx.scope,
            source=_source(ctx, note_key, doc.number),
            source_total=_money(doc.total, doc.currency),
            target_document_id=target,
            amount=_money(amount, doc.currency),
            evidence_ref=ref,
            evidence_digest=digest,
            actor_ref=PLACEHOLDER_ACTOR,
            command_id=command_id(ctx.window_id, note_key, "credit"),
            occurred_at=ctx.cutoff_at,
        )
        body = _roundtrip(ctx, "credit", typed)
        try:
            _preview(ctx, body, item, amount)
            room = Decimal(
                get_document_exposure(ctx.db, scope=ctx.scope, document_id=target).collectible_receivable.amount
            )
        except (HoldingRefused, LedgerRefused, BillingError) as exc:
            last = getattr(exc, "code", None) or type(exc).__name__
            continue
        if room < amount:
            last = "late_credit_exceeds_target"
            continue
        taken = ctx.adapter.planned_shares(ctx.db, ctx.tenant, typed)
        facts = _facts(ctx, "credit", item, doc, amount, account, basis_facts(ctx.db, ctx.tenant, rows))
        facts["target_document_id"] = str(target)
        facts["expected_absorbed"] = {t: fmt(s) for t, s in sorted(taken.items())}
        ctx.reserved[item.key] = ctx.reserved.get(item.key, ZERO) + amount
        ctx.targets.add(target)
        return Entry("credit", item.key, note_key, amount, seal(facts, body))
    return refuse(f"late_credit_no_open_target:{last}"[:80])


def read_carried_keys(db: Session, tenant: UUID, capture_ns: tuple[str, str]) -> set[str]:
    return set(
        db.scalars(
            sa.select(OpeningReceivableBasis.source_invoice_key).where(
                OpeningReceivableBasis.tenant_id == tenant,
                OpeningReceivableBasis.installation_id == capture_ns[0],
                OpeningReceivableBasis.source_system == capture_ns[1],
            )
        )
    )


def build_plan(
    db: Session,
    tenant: UUID,
    *,
    legacy: LegacyFacts,
    binding: Binding,
    seller: PartyDocumentSnapshotV1,
    adapter: Any = None,
) -> Plan:
    """The whole plan on one (read-only) session: every debit, then every credit, in key order. Pure of the clock."""
    adapter = adapter or wired_adapter()
    adapter._bind_tenant(db, tenant)
    scope = TenantScope(tenant)
    window = get_opening_window(db, scope=scope)
    if window is None:
        refuse("late_window_missing")
    capture = window.manifest.capture
    ns = (capture.installation_id, capture.source_system)
    first = next((load for load in late_bases.loads(db, tenant) if load.generation == 1), None)
    if first is None:
        refuse("late_bases_not_loaded")
    if first.late_file_sha256 != binding.late_file_sha256:
        refuse("late_file_not_loaded", "the extract's late file is not the one the bases were loaded from")
    if (first.installation_id, first.source_system) != ns:
        refuse("capture_namespace_mismatch")
    if legacy.fingerprint_sha256 != binding.legacy_fingerprint_sha256:
        refuse("legacy_fingerprint_mismatch", "the legacy snapshot is not the one the extract read")
    from erp_v2.journals.policy import functional_currency

    ctx = _Ctx(
        db=db,
        tenant=tenant,
        scope=scope,
        window_id=window.window_id,
        capture_ns=ns,
        cutoff_at=_utc_day_end(capture.economic_cutoff),
        functional=functional_currency(db, tenant),
        legacy=legacy,
        binding=binding,
        seller=seller,
        items=read_items(db, tenant),
        accounts=read_accounts(db, tenant),
        carried=read_carried_keys(db, tenant, ns),
        adapter=adapter,
    )
    plan = Plan(tenant, window.window_id, binding)
    handled: set[str] = set()
    basis = late_bases.effective_all(db, tenant)
    by_kind: dict[str, dict[str, dict[str, LateBasis]]] = {BASIS_LATE_INVOICE: {}, BASIS_CREDIT_NOTE: {}}
    for row in basis:
        by_kind[row.basis_kind].setdefault(row.legacy_key, {})[row.treatment_code] = row
    for key in sorted(by_kind[BASIS_LATE_INVOICE]):
        doc = legacy.docs.get(key)
        item_key = None if doc is None else party_gap_key(doc.currency, doc.customer_key)
        try:
            plan.entries.append(_plan_debit(ctx, key, by_kind[BASIS_LATE_INVOICE][key]))
        except (HoldingRefused, LedgerRefused, BillingError) as exc:
            plan.refused.append(Refused("debit", key, item_key if item_key in ctx.items else None, _code(exc)))
        if item_key is not None:
            handled.add(item_key)
    credit_items = sorted(
        (
            i
            for i in ctx.items.values()
            if i.reason == UNAPPLIED_CN and (i.origin_key or "").startswith(UNAPPLIED_CN_PREFIX)
        ),
        key=lambda i: i.key,
    )
    for item in credit_items:
        note_key = (item.origin_key or "").removeprefix(UNAPPLIED_CN_PREFIX)
        try:
            plan.entries.append(_plan_credit(ctx, item, note_key, by_kind[BASIS_CREDIT_NOTE].get(note_key, {})))
        except (HoldingRefused, LedgerRefused, BillingError) as exc:
            plan.refused.append(Refused("credit", note_key, item.key, _code(exc)))
        handled.add(item.key)
    plan.entries.sort(key=lambda e: (e.kind != "debit", e.legacy_key))  # all debits, then credits; key order within
    plan.ignored_items = sum(1 for k in ctx.items if k not in handled)
    return plan


def _code(exc: BaseException) -> str:
    return str(getattr(exc, "code", None) or type(exc).__name__)[:120]


# -------------------------------------------------------------------------------------------------- output


def _create(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def write_outputs(plan: Plan, out_dir: Path) -> dict[str, Any]:
    """``out_dir`` must not exist (created 0700). One 0600 file per entry, then the manifest. Returns the manifest."""
    out_dir.mkdir(mode=0o700, exist_ok=False)
    names = [f"{i:04d}.json" for i in range(1, len(plan.entries) + 1)]
    for name, entry in zip(names, plan.entries, strict=True):
        _create(out_dir / name, entry.data)
    manifest = plan.manifest(names)
    _create(out_dir / "manifest.json", (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode())
    return manifest


# ------------------------------------------------------------------------------- release-time verification


def verify_facts(
    db: Session, tenant: UUID, *, key: str, item_id: UUID, party: Party | None, envelope: Mapping[str, Any]
) -> dict[str, Any]:
    """Re-derive every database fact of a sealed command and refuse on any difference. Returns the bare owner command.

    Called inside the release transaction (the adapter's ``unseal``). Legacy-only facts (the document's identity and
    totals) cannot be re-read here (release has no legacy connection); they are bound by the seal, by the approved seal
    sha, and, for the totals, by equality with the loaded basis (the one the release itself uses)."""
    facts, command = envelope["facts"], envelope["command"]
    adapter = wired_adapter()
    adapter._bind_tenant(db, tenant)
    if (
        facts.get("tenant_id") != str(tenant)
        or facts.get("exception_key") != key
        or facts.get("exception_id") != str(item_id)
    ):
        refuse("late_command_other_item", "the file was derived for another tenant or holding item")
    if party is None or facts.get("party") != {"kind": party.kind, "key": party.key}:
        refuse("late_command_other_party")
    if facts.get("kind") != command.get("kind"):
        refuse("late_command_kind_mismatch")
    typed = late_adapter.parse_command(tenant, {**command, late_adapter.ACTOR_KEY: PLACEHOLDER_ACTOR}).typed
    window = get_opening_window(db, scope=TenantScope(tenant))
    if window is None or facts.get("window_id") != str(window.window_id):
        refuse("late_command_other_window")
    capture = window.manifest.capture
    if (typed.source.installation_id, typed.source.source_system) != (capture.installation_id, capture.source_system):
        refuse("capture_namespace_mismatch")
    if typed.amount.amount != Decimal(facts["amount"]) or typed.source.key != facts.get("legacy_key"):
        refuse("late_command_facts_mismatch", "the amount or key differs from the facts it was derived from")
    kind = BASIS_LATE_INVOICE if command["kind"] == "debit" else BASIS_CREDIT_NOTE
    rows = late_bases.effective(
        db, tenant, kind, typed.source.installation_id, typed.source.source_system, typed.source.key
    )
    if not rows or basis_facts(db, tenant, rows) != facts.get("basis"):
        refuse("late_command_basis_changed", "the loaded basis differs from the one the file was derived from")
    legacy_total = Decimal(facts["legacy_total"])
    if {Decimal(r.total) for r in rows.values()} != {legacy_total}:
        refuse("late_command_total_mismatch", "the legacy total differs from the loaded basis total")
    account = adapter._account_id(db, tenant, late_adapter.LateCommand(command["kind"], typed, TenantScope(tenant)))
    if str(account) != facts.get("billing_account_id") or adapter._party(db, tenant, account) != party:
        refuse("late_command_account_mismatch", "the billing account is not the item's admitted opening account")
    if command["kind"] == "debit":
        if typed.original.grand_total.amount != legacy_total or typed.original.document_number != facts.get(
            "legacy_number"
        ):
            refuse("late_command_total_mismatch", "the command's document differs from the legacy document it names")
    else:
        if typed.source_total.amount != legacy_total or str(typed.target_document_id) != facts.get(
            "target_document_id"
        ):
            refuse("late_command_total_mismatch", "the credit's source total or target differs from its facts")
        taken = adapter.planned_shares(db, tenant, typed)
        if {t: fmt(s) for t, s in sorted(taken.items())} != facts.get("expected_absorbed"):
            refuse("late_command_shares_changed", "the absorbed shares differ from the ones the file was derived with")
    return dict(command)


def parse_extract_receipt(raw: bytes) -> tuple[Binding, dict[str, Any]]:
    """The ``vat-extract`` receipt, ready, with a late section: what ties the plan to the loaded bases and the snapshot."""
    body = strict_json(raw, "invalid_extract_receipt")
    late = body.get("late") if isinstance(body, dict) else None
    if not isinstance(body, dict) or body.get("ready") is not True or not isinstance(late, dict):
        refuse("invalid_extract_receipt")
    for field_name in ("snapshot_sha256", "legacy_fingerprint_sha256"):
        sha_text(body.get(field_name), "invalid_extract_receipt")
    sha_text(late.get("late_file_sha256"), "invalid_extract_receipt")
    return Binding(late["late_file_sha256"], body["legacy_fingerprint_sha256"]), body


def cutoff_of(receipt: Mapping[str, Any]) -> date:
    try:
        return date.fromisoformat(str(receipt["cutoff"]))
    except (KeyError, ValueError):
        return refuse("invalid_extract_receipt")
