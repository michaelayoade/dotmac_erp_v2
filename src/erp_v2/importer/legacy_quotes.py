"""v1 quote status: a closed, total map (Michael's ruling 2026-12-15, "Open quotes move, closed kept as records").

- v1 DRAFT, SENT, REJECTED, EXPIRED land in mod_sales.quotes as the lowercase module statuses; VIEWED lands as sent
  (viewed is a sub-state of sent; ``viewed_at`` stays in the residue evidence).
- v1 ACCEPTED, CONVERTED and VOID are NOT imported. They are named refusals (``transform_queue:<reason>``) and stay
  itemised import evidence; their quote_lines are refused by name too, so they never surface as unnamed foreign-key
  failures.
- An unknown or NULL status is a named refusal, never a pass-through.
- Nothing here writes or synthesises an accepted_* / snapshot / handoff field. Re-quoting live accepted quotes is a
  later business step; the ACCEPTED refusal reason splits unconverted from converted, so the exception evidence
  carries a census of accepted-but-unconverted quotes. Scope caveat: the Sub customer-reference refusal runs before
  any lookup, so ACCEPTED quotes of Sub-tagged customers are reported under that reason and are NOT in this census
  (whether they are in scope is Michael's decision; the order is deliberately unchanged).
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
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

    Caveats. (1) ``balanced`` is meaningful only on an apply: on a dry run the executor defines ``written`` as
    ``read`` minus the exception keys, so the equation holds by construction. (2) A row carrying both a named quote
    refusal and another exception is counted once, as named (named refusal wins). That cannot happen for the current
    specs, because status is the first lookup and the executor stops at the first refusal. (3) A Sub-customer
    refusal is an "other" exception here, not a named quote refusal (see the module docstring).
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


QUOTE_TABLES: Final = ("mod_sales.quotes", "mod_sales.quote_lines")


def _digest(keys: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


def receipt_section(reports: Sequence[Any], *, dry_run: bool) -> dict[str, Any]:
    """Per-spec quote reconciliation for the execute receipt (counts and key digests; the itemised keys are already
    in the receipt ``exceptions``). The accepted-unconverted census is the key set refused under
    ``R_ACCEPTED_UNCONVERTED`` (Sub-customer quotes excluded, see the module docstring).

    ``equation_proven`` means: this was an apply (``applied``), AND both quote specs reported (no ``missing_specs``),
    AND no destination reported twice (no ``duplicate_specs``; the first report is kept, a repeat is flagged, never
    overwritten), AND every spec's ``balanced`` (read = written + named refusals + other exception rows) holds. It
    does not require ``fully_named``: other exceptions are allowed by the equation and stay visible per spec.
    ``in_scope`` is false when no quote spec ran (quotes legitimately outside the run); ``equation_proven`` is then
    false too, so a consumer must read ``in_scope`` first."""

    specs: dict[str, Any] = {}
    duplicates: set[str] = set()
    for report in reports:
        if report.destination_table not in QUOTE_TABLES:
            continue
        if report.destination_table in specs:
            duplicates.add(report.destination_table)
            continue
        rec = reconcile(report)
        keys = rec.pop("keys_by_reason")
        entry: dict[str, Any] = {
            "source_table": report.source_table,
            **rec,
            "keys_sha256_by_reason": {r: _digest(k) for r, k in keys.items()},
        }
        if report.destination_table == "mod_sales.quotes":
            unconverted = keys.get(R_ACCEPTED_UNCONVERTED, [])
            entry["accepted_unconverted_census"] = {"count": len(unconverted), "keys_sha256": _digest(unconverted)}
        specs[report.destination_table] = entry
    applied = not dry_run
    missing = sorted(set(QUOTE_TABLES) - set(specs))
    duplicate_specs = sorted(duplicates)
    return {
        "dry_run": dry_run,
        "applied": applied,
        "in_scope": bool(specs),
        "missing_specs": missing,
        "duplicate_specs": duplicate_specs,
        "equation_proven": applied
        and not missing
        and not duplicate_specs
        and all(entry["balanced"] for entry in specs.values()),
        "specs": specs,
    }
