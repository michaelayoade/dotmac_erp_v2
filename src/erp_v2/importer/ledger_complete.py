"""DR11 option A: ledger-scoped completeness of an importer EXECUTE receipt.

``complete`` stays the all-tables verdict (the F8 gate input) and is false by design under the as-is ruling. The
opening and GL-attribution tools need a narrower, still fail-closed statement: the GENERAL LEDGER landed as legacy
posted it. ``ledger_complete`` is that statement, a strict boolean with a ``ledger_checks`` breakdown of named
booleans (diagnosis only; the verdict is ``all(ledger_checks.values())``).

``exceptions_sha256`` pins exactly what did not land (every row exception, transition exceptions included, plus the
names of the blocked specs) so the opening plan and the attribution manifest are bound to one itemised outcome.

Pure functions over plain values: no database access here. The caller proves, on the legacy snapshot, which
allow-listed journals carry no posted ledger lines (``proven_no_posted_lines``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any, Final, Protocol

from erp_v2.migration_ledger.common import canonical_sha

JOURNAL_TABLE: Final = "mod_accounting.journal_entries"
LINE_TABLE: Final = "mod_accounting.journal_lines"
POSTED_TABLE: Final = "mod_accounting.posted_ledger_lines"

# The general ledger: charts, years, periods, journals, their lines and the posted ledger. If ANY of these is
# incomplete the opening cannot be trusted, so a table here may never be silently dropped from the family.
LEDGER_FAMILY: Final[frozenset[str]] = frozenset(
    {
        "mod_accounting.account_categories",
        "mod_accounting.accounts",
        "mod_accounting.fiscal_years",
        "mod_accounting.fiscal_periods",
        JOURNAL_TABLE,
        LINE_TABLE,
        POSTED_TABLE,
    }
)

# Every other mod_accounting table, with the reason it does not decide ledger completeness. A new accounting table
# must be added to exactly one of the two constants: tests/test_importer_ledger_complete.py fails otherwise.
NON_LEDGER_ACCOUNTING: Final[dict[str, str]] = {
    "mod_accounting.accounting_dimensions": "analysis tags on lines; no amount, so the TB does not depend on them",
    "mod_accounting.accounting_dimension_values": "analysis tag values; no amount",
    "mod_accounting.journal_line_dimensions": "GENERATED from legacy line columns; tags only, no amount",
    "mod_accounting.posted_ledger_dimensions": "GENERATED from legacy ledger columns; tags only, no amount",
    "mod_accounting.period_events": "GENERATED audit trail of period state changes; not a balance",
    "mod_accounting.account_changes": "audit trail of account edits made in v2; never imported",
}

# Transition exceptions on a ledger-family table that leave NO posted ledger line are tolerated: a legacy APPROVED or
# SUBMITTED journal has no module status and stays DRAFT, so it posts nothing. Closed list; each row must also be
# proven, on the legacy snapshot, to have no posted ledger lines. Anything else on a ledger table is a refusal.
NO_MODULE_STATUS_REASON: Final = (
    "legacy status {status!r} has no module status; row imported at the initial status for manual review"
)
ALLOWED_NO_POSTED_LINES_STATUSES: Final = ("APPROVED", "SUBMITTED")
ALLOWED_TRANSITION_REASONS: Final[frozenset[str]] = frozenset(
    NO_MODULE_STATUS_REASON.format(status=s) for s in ALLOWED_NO_POSTED_LINES_STATUSES
)
ALLOWED_TRANSITION_COLUMN: Final = "status"

# The cutoff pairings whose census must exist and balance: the journal, its lines and the posted ledger.
CUTOFF_TABLES: Final = (JOURNAL_TABLE, LINE_TABLE, POSTED_TABLE)

CHECK_KEYS: Final = (
    "not_dry_run",
    "history_cutoff_set",
    "ledger_reports_present",
    "ledger_reports_complete",
    "ledger_tables_executable",
    "cutoff_census_balanced",
    "cutoff_side_files_written",
    "itemised_file_written_and_balanced",
    "refusal_sources_complete",
    "destination_guard_passed",
    "ledger_transition_exceptions_zero",
)


class _Exception(Protocol):
    source_table: str
    source_key: str
    column: str
    reason: str


class _Report(Protocol):
    destination_table: str
    complete: bool
    read: int
    history_cutoff: str | None
    history_cutoff_source: int | None
    history_cutoff_excluded: int
    history_cutoff_undated: int
    history_cutoff_unit_refused: int
    history_cutoff_straddle_excluded: int


class _Outcome(Protocol):
    destination_table: str
    exceptions: Sequence[_Exception]


def exceptions_sha256(
    exceptions: Iterable[_Exception],
    *,
    non_executable: Iterable[str],
    unsupplied: Iterable[str],
    parent_blocked: Iterable[str],
) -> str:
    """sha256 over a sorted canonical list of every row exception plus the blocked spec names (order-independent).

    A duplicate exception is kept (a sorted list, not a set), so a repeated fault changes the digest."""
    return _digest(
        [[e.source_table, e.source_key, e.column, e.reason] for e in exceptions],
        {
            "non_executable": list(non_executable),
            "unsupplied": list(unsupplied),
            "parent_blocked": list(parent_blocked),
        },
    )


def _digest(rows: list[list[str]], blocked: Mapping[str, Sequence[str]]) -> str:
    return canonical_sha(
        {
            "version": 1,
            "exceptions": sorted(rows),
            "blocked": sorted([kind, name] for kind, names in blocked.items() for name in names),
        }
    )


# Receipt keys that carry the blocked spec names (the importer writes them; the parser recomputes the sha from them).
RECEIPT_BLOCKED_KEYS: Final = {
    "non_executable": "specs_skipped_non_executable",
    "unsupplied": "specs_skipped_unsupplied_run_constants",
    "parent_blocked": "specs_skipped_parent_not_imported",
}
_EXCEPTION_FIELDS: Final = ("source_table", "source_key", "column", "reason")


def exceptions_sha256_from_receipt(raw: Mapping[str, Any]) -> str | None:
    """Recompute ``exceptions_sha256`` from a receipt's own ``exceptions`` and blocked-spec lists; ``None`` when the
    receipt lacks them or they are malformed (the caller refuses)."""
    rows = raw.get("exceptions")
    if not isinstance(rows, list):
        return None
    flat: list[list[str]] = []
    for row in rows:
        if not isinstance(row, Mapping) or not all(isinstance(row.get(f), str) for f in _EXCEPTION_FIELDS):
            return None
        flat.append([row[f] for f in _EXCEPTION_FIELDS])
    blocked: dict[str, list[str]] = {}
    for kind, key in RECEIPT_BLOCKED_KEYS.items():
        names = raw.get(key)
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            return None
        blocked[kind] = names
    return _digest(flat, blocked)


def census_balanced(report: _Report) -> bool:
    """source = excluded (pre-cutoff) + straddle unit + unbalanced unit + undated + read, for one cutoff pairing.

    Fail closed: a census that was not taken, or rows counted twice (the predicates overlap), is not balanced."""
    if report.history_cutoff is None or report.history_cutoff_source is None:
        return False
    accounted = (
        report.history_cutoff_excluded
        + report.history_cutoff_straddle_excluded
        + report.history_cutoff_unit_refused
        + report.history_cutoff_undated
        + report.read
    )
    return accounted == report.history_cutoff_source


def ledger_transition_exceptions_remaining(
    outcomes: Iterable[_Outcome], proven_no_posted_lines: Collection[str] | None
) -> tuple[int, int]:
    """(refusing, allow-listed) transition exceptions on ledger-family tables.

    An exception is allow-listed only if it is on the journal table, on the ``status`` column, has one of the closed
    reasons, AND its journal key is in ``proven_no_posted_lines`` (proven on the legacy snapshot to have no posted
    ledger line). ``None`` means the proof could not be taken: nothing is allow-listed."""
    proven = frozenset(proven_no_posted_lines or ())
    refusing = allowed = 0
    for outcome in outcomes:
        if outcome.destination_table not in LEDGER_FAMILY:
            continue
        for e in outcome.exceptions:
            if (
                outcome.destination_table == JOURNAL_TABLE
                and e.column == ALLOWED_TRANSITION_COLUMN
                and e.reason in ALLOWED_TRANSITION_REASONS
                and str(e.source_key) in proven
            ):
                allowed += 1
            else:
                refusing += 1
    return refusing, allowed


def allowlisted_journal_keys(outcomes: Iterable[_Outcome]) -> set[str]:
    """Keys of the journal transition exceptions that carry an allow-listed reason (the caller must prove each)."""
    return {
        str(e.source_key)
        for outcome in outcomes
        if outcome.destination_table == JOURNAL_TABLE
        for e in outcome.exceptions
        if e.column == ALLOWED_TRANSITION_COLUMN and e.reason in ALLOWED_TRANSITION_REASONS
    }


def ledger_checks(
    *,
    dry_run: bool,
    history_cutoff: object,
    reports: Sequence[_Report],
    non_executable: Iterable[str],
    unsupplied: Iterable[str],
    parent_blocked: Iterable[str],
    transition_outcomes: Iterable[_Outcome],
    proven_no_posted_lines: Collection[str] | None,
    cutoff_side_error: str | None,
    cutoff_sections: Mapping[str, Any],
    cutoff_side_sha: str | None,
    itemised_file_written: bool,
    refusal_sources_incomplete: bool,
    destination_not_empty: bool,
) -> dict[str, bool]:
    """The named booleans behind ``ledger_complete`` (strict ``bool`` values only)."""
    ledger_reports = [r for r in reports if r.destination_table in LEDGER_FAMILY]
    present = {r.destination_table for r in ledger_reports}
    blocked = set(non_executable) | set(unsupplied) | set(parent_blocked)
    cutoff_reports = [r for r in ledger_reports if r.destination_table in CUTOFF_TABLES]
    refusing, _allowed = ledger_transition_exceptions_remaining(transition_outcomes, proven_no_posted_lines)
    straddlers = cutoff_sections.get("straddlers")
    subkobo = cutoff_sections.get("subkobo")
    return {
        "not_dry_run": dry_run is False,
        "history_cutoff_set": history_cutoff is not None,
        "ledger_reports_present": present == LEDGER_FAMILY,
        "ledger_reports_complete": bool(ledger_reports) and all(r.complete for r in ledger_reports),
        "ledger_tables_executable": not (blocked & LEDGER_FAMILY),
        "cutoff_census_balanced": {r.destination_table for r in cutoff_reports} == set(CUTOFF_TABLES)
        and all(census_balanced(r) for r in cutoff_reports),
        "cutoff_side_files_written": (
            cutoff_side_error is None
            and cutoff_side_sha is not None
            and isinstance(straddlers, Mapping)
            and straddlers.get("side_file") is not None
            and isinstance(subkobo, Mapping)
            and subkobo.get("side_file") is not None
        ),
        "itemised_file_written_and_balanced": itemised_file_written is True,
        "refusal_sources_complete": not refusal_sources_incomplete,
        "destination_guard_passed": not destination_not_empty,
        "ledger_transition_exceptions_zero": refusing == 0,
    }


def ledger_complete(checks: Mapping[str, bool]) -> bool:
    """True only when every named check is the boolean ``True`` (and none is missing)."""
    return set(checks) == set(CHECK_KEYS) and all(v is True for v in checks.values())


def itemised_written(transforms_section: Mapping[str, Any]) -> bool:
    """The supplier-invoice transforms' itemised bridge file is written (no write error) AND its partition balances
    (legacy = carried + transformed + queued), or the transforms did not run. A non-empty queue is allowed: it is the
    as-is ruling. An unbalanced partition means the file misses items, so it is never complete."""
    if "itemised_file_error" in transforms_section:
        return False
    if transforms_section.get("ran") is False:
        return True
    if transforms_section.get("itemised_file") is None:
        return False
    partition = transforms_section.get("partition")
    return isinstance(partition, Mapping) and partition.get("balanced") is True
