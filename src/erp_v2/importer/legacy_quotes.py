"""v1 quote status: a closed, total map (Michael's ruling 2026-12-15, "Open quotes move, closed kept as records").

- v1 DRAFT, SENT, REJECTED, EXPIRED land in mod_sales.quotes as the lowercase module statuses; VIEWED lands as sent
  (viewed is a sub-state of sent; ``viewed_at`` stays in the residue evidence).
- v1 ACCEPTED, CONVERTED and VOID are NOT imported. They are named refusals (``transform_queue:<reason>``) and stay
  itemised import evidence; their quote_lines are refused by name too, so they never surface as unnamed foreign-key
  failures.
- An unknown or NULL status is a named refusal, never a pass-through.
- Nothing here writes or synthesises an accepted_* / snapshot / handoff field. Re-quoting live accepted quotes is a
  later business step; the ACCEPTED refusal reason splits unconverted from converted so the existing evidence
  mechanism doubles as the census of live accepted-but-unconverted quotes.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any, Final

REFUSAL_KEY: Final = "_refusal"  # == executor.TRANSFORM_REFUSAL_KEY

# v1 enum label -> mod_sales.quotes.status (ck_sales_quotes_status admits draft, sent, accepted, rejected, expired).
OPEN_STATUS_BY_LEGACY: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "SENT": "sent",
    "VIEWED": "sent",
    "REJECTED": "rejected",
    "EXPIRED": "expired",
}

R_ACCEPTED_UNCONVERTED: Final = "legacy_quote_accepted_unconverted_evidence_only"
R_ACCEPTED_CONVERTED: Final = "legacy_quote_accepted_converted_evidence_only"
R_CONVERTED: Final = "legacy_quote_converted_evidence_only"
R_VOID: Final = "legacy_quote_void_evidence_only"
R_UNKNOWN: Final = "legacy_quote_status_unknown"

CLOSED_LEGACY_STATUSES: Final = ("ACCEPTED", "CONVERTED", "VOID")
ALL_LEGACY_STATUSES: Final = (*OPEN_STATUS_BY_LEGACY, *CLOSED_LEGACY_STATUSES)
REFUSAL_REASONS: Final = frozenset({R_ACCEPTED_UNCONVERTED, R_ACCEPTED_CONVERTED, R_CONVERTED, R_VOID, R_UNKNOWN})
LINE_REASON_PREFIX: Final = "legacy_quote_line_of_"
NAMED_PREFIX: Final = "transform_queue:"


def line_reason(quote_reason: str) -> str:
    return LINE_REASON_PREFIX + quote_reason.removeprefix("legacy_quote_")


def classify(status: Any, converted_to_invoice_id: Any = None, converted_to_so_id: Any = None) -> dict[str, str]:
    """Total over every input: ``{"status": x}`` for an open quote, else ``{"_refusal": reason}``."""

    label = str(status) if status is not None else None
    if label in OPEN_STATUS_BY_LEGACY:
        return {"status": OPEN_STATUS_BY_LEGACY[label]}
    if label == "ACCEPTED":
        converted = converted_to_invoice_id is not None or converted_to_so_id is not None
        return {REFUSAL_KEY: R_ACCEPTED_CONVERTED if converted else R_ACCEPTED_UNCONVERTED}
    if label == "CONVERTED":
        return {REFUSAL_KEY: R_CONVERTED}
    if label == "VOID":
        return {REFUSAL_KEY: R_VOID}
    return {REFUSAL_KEY: R_UNKNOWN}


def reconcile(report: Any) -> dict[str, Any]:
    """rows read = rows written + named refusals + other exception rows, itemised by reason.

    ``report`` is a ``TransformReport`` (read, written, exceptions). Rows are counted by distinct source key, so a row
    with several exceptions counts once. ``balanced`` is the equation; ``fully_named`` additionally requires that
    every non-written row carries a named quote refusal (no other destination or lookup failure).
    """

    named: dict[str, set[str]] = {}
    other: set[str] = set()
    for exc in report.exceptions:
        reason = exc.reason.removeprefix(NAMED_PREFIX) if exc.reason.startswith(NAMED_PREFIX) else None
        if reason is not None and (reason in REFUSAL_REASONS or reason.startswith(LINE_REASON_PREFIX)):
            named.setdefault(reason, set()).add(exc.source_key)
        else:
            other.add(exc.source_key)
    named_keys = set().union(*named.values()) if named else set()
    other -= named_keys
    refused = len(named_keys)
    return {
        "read": report.read,
        "written": report.written,
        "named_refusals": refused,
        "other_exception_rows": len(other),
        "by_reason": {r: len(k) for r, k in sorted(named.items())},
        "keys_by_reason": {r: sorted(k) for r, k in sorted(named.items())},
        "balanced": report.read == report.written + refused + len(other),
        "fully_named": not other and report.read == report.written + refused,
    }


def count_by_reason(reasons: Iterable[str]) -> dict[str, int]:
    return dict(sorted(Counter(reasons).items()))
