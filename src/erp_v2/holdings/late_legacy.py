# ruff: noqa: E501
"""R8 G1: the legacy facts a late-item owner command is derived from (READ ONLY, on the restored legacy snapshot).

One reader, no policy. For each legacy ``ar.invoice`` it yields identity (key, number, customer, currency, dates), the
totals as recorded, the receivable residual at the cutoff (total less the legacy allocations, the same derivation the
opening import used: ``ar_census.load_legacy_rows``), and the per-treatment tax AS RECORDED on ``ar.invoice_line_tax``
(base, rate, tax). Nothing is typed in and nothing is recomputed from a policy: a tax code the extract does not know, a
rate that differs inside one treatment, or an amount that is not exact in minor units REFUSES.

The reader runs on a connection the caller has put in ``SET TRANSACTION READ ONLY`` (``row_security = off``), exactly
like ``vat-extract``. ``LegacyFacts.fingerprint_sha256`` is the fingerprint ``vat-extract`` recorded, so the caller can
prove the snapshot is the one the loaded bases came from.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from erp_v2.holdings.errors import refuse
from erp_v2.importer.tax_treatment import treatment_for
from erp_v2.migration_ledger.common import canonical_sha

CENT = Decimal("0.01")
ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class LegacyTax:
    """The recorded tax of one treatment on one document: Σ base, the recorded rate, Σ tax."""

    treatment: str
    base: Decimal
    rate: Decimal
    tax: Decimal


@dataclass(frozen=True, slots=True)
class LegacyDoc:
    key: str
    number: str
    customer_key: str
    currency: str
    issued_at: datetime  # UTC
    due_at: datetime | None  # UTC midnight of the legacy due date
    subtotal: Decimal
    tax_total: Decimal
    total: Decimal
    is_credit_note: bool
    residual: Decimal  # total less legacy allocations (an invoice); equals ``total`` for an unapplied note
    taxes: tuple[LegacyTax, ...]
    digest: str  # sha256 of the legacy row as read (the evidence digest input, never printed)


@dataclass(frozen=True, slots=True)
class LegacyFacts:
    docs: Mapping[str, LegacyDoc]
    customer_rows: tuple[Mapping[str, Any], ...]  # the legacy customer rows (``CUSTOMER_SQL``) as the opening read them
    fingerprint_sha256: str


def exact(value: object, code: str = "late_amount_not_exact") -> Decimal:
    """A money amount that is exact at two decimals (NGN minor units); otherwise refuse, never round."""
    amount = Decimal(str(value))
    quantized = amount.quantize(CENT)
    if quantized != amount:
        refuse(code)
    return quantized


def _utc(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return refuse("late_legacy_date_invalid")


def _treatment(tax: Mapping[str, Any], tax_id: str, mapping: Mapping[str, str]) -> str:
    info = tax.get(tax_id)
    if info is None:
        refuse("late_tax_code_unknown", "an invoice line tax is not a configured VAT/GST code")
    return treatment_for(info.code, mapping)


def build_docs(
    invoices: list[dict[str, Any]],
    allocations: list[dict[str, Any]],
    line_taxes: list[tuple[str, str, Decimal, Decimal, Decimal]],
    tax_codes: Mapping[str, Any],
    treatment_map: Mapping[str, str],
    wanted: set[str],
) -> dict[str, LegacyDoc]:
    """Pure: the wanted documents from already-read rows. ``line_taxes``: (invoice_id, tax_code_id, base, rate, tax)."""
    allocated: dict[str, Decimal] = defaultdict(Decimal)
    for row in allocations:
        allocated[str(row["invoice_id"])] += Decimal(str(row["amount_allocated"]))
    taxes: dict[str, dict[str, list[tuple[Decimal, Decimal, Decimal]]]] = defaultdict(lambda: defaultdict(list))
    for invoice_id, tax_id, base, rate, tax in line_taxes:
        taxes[invoice_id][_treatment(tax_codes, tax_id, treatment_map)].append((base, rate, tax))
    out: dict[str, LegacyDoc] = {}
    for row in invoices:
        key = str(row["invoice_id"])
        if key not in wanted:
            continue
        per: list[LegacyTax] = []
        for treatment, parts in sorted(taxes.get(key, {}).items()):
            rates = {rate for _, rate, _ in parts}
            if len(rates) != 1:
                refuse("late_tax_rate_mixed", "one treatment carries different recorded rates on one document")
            if not 0 <= next(iter(rates)) <= 1:
                # billing's native snapshots and the legacy tax code carry a FRACTION (0.075); a percent or a flat levy
                # recorded in the same column is never converted by guess
                refuse("late_tax_rate_unit", "the recorded rate is not a fraction between 0 and 1")
            per.append(
                LegacyTax(
                    treatment,
                    exact(sum((b for b, _, _ in parts), ZERO)),
                    next(iter(rates)),
                    exact(sum((t for _, _, t in parts), ZERO)),
                )
            )
        total = exact(row["total_amount"])
        residual = exact(total - allocated.get(key, ZERO))
        due = row.get("due_date")
        out[key] = LegacyDoc(
            key=key,
            number=str(row["invoice_number"]),
            customer_key=str(row["customer_key"]),
            currency=str(row["currency_code"]),
            issued_at=_utc(row["invoice_date"]),
            due_at=None if due is None else _utc(due),
            subtotal=exact(row.get("subtotal", total)),
            tax_total=exact(row.get("tax_amount") or 0),
            total=total,
            is_credit_note=str(row.get("invoice_type", "")).upper() == "CREDIT_NOTE",
            residual=residual,
            taxes=tuple(per),
            digest=canonical_sha({"invoice": {k: str(v) for k, v in sorted(row.items())}}),
        )
    return out


LINE_TAX_SQL = (
    "SELECT l.invoice_id::text, lt.tax_code_id::text, lt.base_amount, lt.tax_rate, lt.tax_amount "
    "FROM ar.invoice_line_tax lt JOIN ar.invoice_line l ON l.line_id = lt.line_id "
    "WHERE l.invoice_id = ANY(CAST(:i AS uuid[])) ORDER BY l.invoice_id, l.line_number, lt.sequence"
)


def read(
    conn: Any,
    organization_id: UUID,
    cutoff: date,
    treatment_map: Mapping[str, str],
    wanted: set[str],
) -> LegacyFacts:
    """Read the wanted documents on a READ ONLY legacy connection. The late and credit-note keys are the loaded bases'."""
    import sqlalchemy as sa

    from erp_v2.billing_gl import vat_extract
    from erp_v2.importer import ar_census
    from erp_v2.importer.ar_opening_cli import CUSTOMER_SQL

    data = vat_extract.read_legacy(conn, organization_id, cutoff, [])  # the carried set is not needed here
    rows = ar_census.load_legacy_rows(conn, datetime(cutoff.year, cutoff.month, cutoff.day, tzinfo=UTC))
    line_taxes = [
        (str(i), str(t), Decimal(str(b)), Decimal(str(r)), Decimal(str(x)))
        for i, t, b, r, x in conn.execute(sa.text(LINE_TAX_SQL), {"i": sorted(wanted)})
    ]
    docs = build_docs(rows["invoices"], rows["allocations"], line_taxes, data.tax, treatment_map, wanted)
    customers = tuple(dict(row) for row in conn.execute(sa.text(CUSTOMER_SQL)).mappings())
    return LegacyFacts(docs, customers, canonical_sha(data.fingerprint))
