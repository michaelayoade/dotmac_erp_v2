"""Tax treatment and rate of a legacy invoice, for the AR opening's original-document tax evidence.

Amounts are NEVER read here: the opening takes every amount (tax, taxable basis) from the invoice HEADER, because the
GL VAT credit equals the header tax while ``ar.invoice_line_tax`` amounts disagree for Splynx and native invoices (their
lines are back-calculated VAT-inclusive). Only the IDENTITY of the tax on an invoice (which treatment, at which recorded
rate) cannot be taken from the header, so it is read from the line tax rows that carry a non-zero tax.

The treatment vocabulary and map format are the F7 late path's (``vat-extract --treatment-map``): a JSON object
``{legacy tax_code: dotmac_tax code}``; a code the map does not list stands for itself (``treatment_for``).
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

# dotmac_tax's codes (``billing_gl.settings_cli.TAX_TREATMENTS`` is asserted equal in the tests)
TREATMENTS: Final = frozenset({"standard_rated", "zero_rated", "exempt", "out_of_scope"})

# One row per invoice line tax with a non-zero tax on a VAT/GST code. Amounts are selected only to drop zero rows.
LINE_TAX_CODES_SQL: Final = (
    "SELECT l.invoice_id::text AS invoice_id, t.tax_code AS tax_code, lt.tax_rate AS tax_rate "
    "FROM ar.invoice_line_tax lt "
    "JOIN ar.invoice_line l ON l.line_id = lt.line_id "
    "JOIN tax.tax_code t ON t.tax_code_id = lt.tax_code_id "
    "WHERE lt.tax_amount <> 0 AND t.tax_type::text IN ('VAT', 'GST') "
    "ORDER BY l.invoice_id, l.line_number, lt.sequence"
)


# Invoices having ANY line with a tax code set (ar.invoice_line.tax_code_id), with or without a line-tax row.
LINE_CODE_PRESENT_SQL: Final = (
    "SELECT DISTINCT invoice_id::text AS invoice_id FROM ar.invoice_line WHERE tax_code_id IS NOT NULL"
)


def treatment_for(code: str, mapping: Mapping[str, str]) -> str:
    """The treatment of a legacy tax code: the map's, else the code itself (shared with the late path)."""
    return mapping.get(code, code)


def load_treatment_map(path: Path) -> tuple[dict[str, str], str]:
    """The map and the sha256 of its bytes (the census and plan bind the sha)."""
    from erp_v2.migration_ledger.common import strict_json

    raw = path.read_bytes()
    try:
        parsed = strict_json(raw)
    except ValueError as exc:  # malformed JSON, duplicate keys
        raise ValueError("treatment_map_invalid") from exc
    # a JSON object of string -> string, every value one of dotmac_tax's four codes (anything else would silently
    # leave every taxed invoice unresolved)
    if not isinstance(parsed, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v in TREATMENTS for k, v in parsed.items()
    ):
        raise ValueError("treatment_map_invalid")
    return dict(parsed), hashlib.sha256(raw).hexdigest()


def _rate_text(rate: object) -> str:
    """0.075 and 0.0750 are one rate; anything that is not a number stays as text (the translator refuses it)."""
    try:
        value = Decimal(str(rate))
        return format(value.normalize(), "f") if value.is_finite() else str(rate)
    except ArithmeticError:
        return str(rate)


def attach_tax_treatments(
    invoices: Sequence[dict[str, Any]],
    line_taxes: Sequence[Mapping[str, Any]],
    mapping: Mapping[str, str],
    coded_invoices: Sequence[str] | None = None,
) -> None:
    """Set ``tax_treatments`` on every invoice row: the distinct ``[treatment, rate]`` pairs of its taxed lines (sorted,
    rate as text). An invoice with no taxed line gets an empty list. ``tax_line_code_present`` is True when the invoice
    has any line with a tax code set or any taxed line-tax row; it is only set when ``coded_invoices`` was read (an
    absent flag never permits the header-rate fallback)."""
    found: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for row in line_taxes:
        found[str(row["invoice_id"])].add((treatment_for(str(row["tax_code"]), mapping), _rate_text(row["tax_rate"])))
    coded = {str(i) for i in coded_invoices} if coded_invoices is not None else None
    for invoice in invoices:
        if coded is not None:
            key = str(invoice["invoice_id"])
            invoice["tax_line_code_present"] = key in coded or key in found
        invoice["tax_treatments"] = [list(pair) for pair in sorted(found.get(str(invoice["invoice_id"]), ()))]
