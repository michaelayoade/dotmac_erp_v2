"""B-15 tables (e2_0031_billing_fact_postings): one disposition row per (fact, fact version) and the window ledger.

The mapper runs as the RUNTIME role (W4, approved by Michael 2026-11-19), so these are the first runtime-writable
migration-family tables. Triggers bound that: identity and digest are immutable, terminal dispositions never change,
no DELETE.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Final
from uuid import UUID

from dotmac_kernel.models import Base, uuid_pk
from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from erp_v2.hr.models import _tenant_fk

POSTINGS_TABLE: Final = "erp_billing_fact_postings"
WINDOWS_TABLE: Final = "erp_billing_fact_windows"

POSTED: Final = "POSTED"
SKIP: Final = "SKIP"
NO_GL: Final = "NO_GL"
REFUSED: Final = "REFUSED"
BLOCKED: Final = "BLOCKED"
WAITING: Final = "WAITING"
DISPOSITIONS: Final = (POSTED, SKIP, NO_GL, REFUSED, BLOCKED, WAITING)
TERMINAL: Final = (POSTED, SKIP, NO_GL)
PENDING: Final = (BLOCKED, WAITING)
# SKIP is only ever an opening import / unwind fact (V4/V5).
OPENING_SKIP_KINDS: Final = (
    "opening_cash_imported",
    "opening_cash_import_reversed",
    "opening_account_imported",
    "opening_account_import_reversed",
)


class FactPosting(Base):
    __tablename__ = POSTINGS_TABLE
    __table_args__ = (UniqueConstraint("tenant_id", "fact_id", "fact_version", name=f"uq_{POSTINGS_TABLE}_fact"),)

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    fact_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    fact_version: Mapped[int] = mapped_column(Integer, nullable=False)
    effect_kind: Mapped[str] = mapped_column(String(60), nullable=False)
    fact_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    billing_account_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    currency: Mapped[str | None] = mapped_column(String(3))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    disposition: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(80))
    journal_id: Mapped[UUID | None] = mapped_column(Uuid())
    map_digest: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class FactWindow(Base):
    __tablename__ = WINDOWS_TABLE
    __table_args__ = (UniqueConstraint("tenant_id", "occurred_from", name=f"uq_{WINDOWS_TABLE}_from"),)

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    occurred_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurred_to: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rechecked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


VAT_POSITIONS_TABLE: Final = "erp_billing_vat_positions"
VAT_MOVEMENTS_TABLE: Final = "erp_billing_vat_movements"
ORIGIN_NATIVE: Final = "native"
ORIGIN_OPENING: Final = "opening"
ORIGIN_LATE: Final = "late"  # R8 PR-4b: a position created by a recorded opening late debit (migration role only)
# kinds: defer, release, unrelease, credit_reduce, credit_current, closeout, uncloseout, reverse
MOVE_KINDS: Final = (
    "defer",
    "release",
    "unrelease",
    "credit_reduce",
    "credit_current",
    "closeout",
    "uncloseout",
    "reverse",
)


class VatPosition(Base):
    """One output-VAT deferral position per (document, treatment): D_k is what was deferred on 1455 at issue."""

    __tablename__ = VAT_POSITIONS_TABLE
    __table_args__ = (
        UniqueConstraint("tenant_id", "document_id", "treatment_code", name=f"uq_{VAT_POSITIONS_TABLE}_key"),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    document_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    treatment_code: Mapped[str] = mapped_column(String(80), nullable=False)
    deferral_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    current_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    origin: Mapped[str] = mapped_column(String(10), nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    deferred: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    open_initial: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    source: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class VatMovement(Base):
    """Append-only. ``deferral_delta`` moves R_k (the 1455 balance of the position), ``current_delta`` the 1440 side."""

    __tablename__ = VAT_MOVEMENTS_TABLE
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "fact_id",
            "fact_version",
            "position_id",
            "kind",
            "allocation_ref",
            name=f"uq_{VAT_MOVEMENTS_TABLE}_key",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    position_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    fact_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    fact_version: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    deferral_delta: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    current_delta: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    # Document-level change of the open amount; recorded on ONE carrier position row per fact so it is never doubled.
    open_delta: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False, default=0, server_default="0")
    carrier: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    allocation_ref: Mapped[str] = mapped_column(String(80), nullable=False, default="", server_default="")
    journal_id: Mapped[UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


# --- R8 PR-4b: the late-item VAT basis and evidence (e2_0036) -------------------------------------------------------
LATE_LOADS_TABLE: Final = "erp_billing_vat_late_basis_loads"
LATE_BASES_TABLE: Final = "erp_billing_vat_late_bases"
LATE_EVIDENCE_TABLE: Final = "erp_billing_late_item_vat"
CARRIED_BASES_TABLE: Final = "erp_billing_vat_carried_bases"  # G2c (e2_0038)
BASIS_LATE_INVOICE: Final = "late_invoice"
BASIS_CREDIT_NOTE: Final = "credit_note"
BASIS_KINDS: Final = (BASIS_LATE_INVOICE, BASIS_CREDIT_NOTE)
EVIDENCE_DEBIT: Final = "debit"
EVIDENCE_CREDIT: Final = "credit"
EVIDENCE_KINDS: Final = (EVIDENCE_DEBIT, EVIDENCE_CREDIT)
#: The V7 effect kind each evidence kind stands behind (the e2_0037 SKIP guard and the mapper both use it).
EVIDENCE_KIND_OF_EFFECT: Final = {
    "opening_late_debit_recorded": EVIDENCE_DEBIT,
    "opening_late_credit_applied": EVIDENCE_CREDIT,
}


class LateBasisLoad(Base):
    """One load of the late-item VAT bases (generation 1 = the F7 load, n > 1 = Finance override loads). Migration role
    only (append-only; ``app_user`` reads)."""

    __tablename__ = LATE_LOADS_TABLE
    __table_args__ = (
        UniqueConstraint("tenant_id", "generation", name=f"uq_{LATE_LOADS_TABLE}_generation"),
        UniqueConstraint("tenant_id", "id", name=f"uq_{LATE_LOADS_TABLE}_tenant_id"),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    extract_items_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    late_file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    residue_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    plan_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    installation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_system: Mapped[str] = mapped_column(String(120), nullable=False)
    # The extract's named residue that is neither a late invoice nor a credit note (C5), as net credit.
    residue_ar_unowned: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    residue_reclass_mismatch: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    residue_manual: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    counts: Mapped[dict] = mapped_column(JSON, nullable=False)  # counts only (report), never an input to an amount
    loaded_by: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LateBasis(Base):
    """One row per (load, basis kind, legacy key, treatment): a non-carried invoice remainder or a legacy credit note's
    1455 share. ``deferred`` is D_k for an invoice and the absorbable share for a credit note; NULL means E38."""

    __tablename__ = LATE_BASES_TABLE
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "basis_kind",
            "installation_id",
            "source_system",
            "legacy_key",
            "treatment_code",
            "load_id",
            name=f"uq_{LATE_BASES_TABLE}_key",
        ),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    load_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    basis_kind: Mapped[str] = mapped_column(String(12), nullable=False)
    installation_id: Mapped[str] = mapped_column(String(255), nullable=False)
    source_system: Mapped[str] = mapped_column(String(120), nullable=False)
    legacy_key: Mapped[str] = mapped_column(String(255), nullable=False)
    treatment_code: Mapped[str] = mapped_column(String(80), nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    tax: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    journal_1455: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    reclass_total: Mapped[Decimal | None] = mapped_column(Numeric(20, 6))
    remainder: Mapped[Decimal | None] = mapped_column(Numeric(20, 6))  # invoices: the GL 1455 the row stands for
    deferred: Mapped[Decimal | None] = mapped_column(Numeric(20, 6))
    deferral_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    current_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    e38_reason: Mapped[str | None] = mapped_column(String(80))
    finance_override_sha256: Mapped[str | None] = mapped_column(String(64))
    legacy_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CarriedBasis(Base):
    """G2c: one sealed row per carried (legacy key, treatment): the GL 1455 ``remainder`` the extract's own tie
    holds for it, and the ``deferred`` / E38 state ``vat-opening`` is meant to load. Generation 1 only; migration role
    only."""

    __tablename__ = CARRIED_BASES_TABLE
    __table_args__ = (
        UniqueConstraint("tenant_id", "document_id", "treatment_code", name=f"uq_{CARRIED_BASES_TABLE}_document"),
        UniqueConstraint("tenant_id", "legacy_key", "treatment_code", name=f"uq_{CARRIED_BASES_TABLE}_key"),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    load_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    legacy_key: Mapped[str] = mapped_column(String(255), nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    treatment_code: Mapped[str] = mapped_column(String(80), nullable=False)
    tax: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    remainder: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    deferred: Mapped[Decimal | None] = mapped_column(Numeric(20, 6))
    e38_reason: Mapped[str | None] = mapped_column(String(80))
    finance_override_sha256: Mapped[str | None] = mapped_column(String(64))
    deferral_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    current_account_id: Mapped[UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class LateItemVat(Base):
    """The VAT evidence of one recorded late item, written by the holdings release in the SAME transaction as the item.
    A V7 SKIP row can exist only when its evidence row does (e2_0037)."""

    __tablename__ = LATE_EVIDENCE_TABLE
    __table_args__ = (
        UniqueConstraint("tenant_id", "item_id", name=f"uq_{LATE_EVIDENCE_TABLE}_item"),
        UniqueConstraint("tenant_id", "fact_id", name=f"uq_{LATE_EVIDENCE_TABLE}_fact"),
    )

    id: Mapped[UUID] = uuid_pk()
    tenant_id: Mapped[UUID] = _tenant_fk()
    item_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    fact_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    posting_group_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    legacy_key: Mapped[str] = mapped_column(String(255), nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    target_document_id: Mapped[UUID | None] = mapped_column(Uuid())
    basis_load_id: Mapped[UUID] = mapped_column(Uuid(), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    source_total: Mapped[Decimal | None] = mapped_column(Numeric(20, 6))
    absorbed: Mapped[dict] = mapped_column(JSON, nullable=False)  # {treatment: amount}; a credit's absorbed 1455 shares
    closeout_journal_id: Mapped[UUID | None] = mapped_column(Uuid())
    evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
