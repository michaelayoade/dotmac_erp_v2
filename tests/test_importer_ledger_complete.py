"""DR11 option A: ``ledger_complete``, ``ledger_checks`` and ``exceptions_sha256`` (pure; no database)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from erp_v2.importer import ledger_complete as lc
from erp_v2.importer.executor import RowException

JOURNAL_SOURCE = "gl.journal_entry"
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class Rep:
    destination_table: str
    complete: bool = True
    read: int = 10
    history_cutoff: str | None = "2025-12-31"
    history_cutoff_source: int | None = 25
    history_cutoff_excluded: int = 10
    history_cutoff_undated: int = 1
    history_cutoff_unit_refused: int = 2
    history_cutoff_straddle_excluded: int = 2  # 10 + 1 + 2 + 2 + read 10 = 25


@dataclass
class Outcome:
    destination_table: str
    exceptions: list[RowException] = field(default_factory=list)


def exc(table="gl.x", key="k1", column="c", reason="r") -> RowException:
    return RowException(source_table=table, source_key=key, column=column, reason=reason)


APPROVED = lc.NO_MODULE_STATUS_REASON.format(status="APPROVED")
SUBMITTED = lc.NO_MODULE_STATUS_REASON.format(status="SUBMITTED")


def journal_exc(key="j1", reason=APPROVED, column="status") -> RowException:
    return exc(JOURNAL_SOURCE, key, column, reason)


def _base_reports() -> list[Rep]:
    return [
        Rep(
            t,
            history_cutoff="2025-12-31" if t in lc.CUTOFF_TABLES else None,
            history_cutoff_source=25 if t in lc.CUTOFF_TABLES else None,
        )
        for t in sorted(lc.LEDGER_FAMILY)
    ]


def reports_with(**changes_by_table: Any) -> list[Rep]:
    out = []
    for r in _base_reports():
        change = changes_by_table.get(r.destination_table.rpartition(".")[2])
        out.append(replace(r, **change) if change else r)
    return out


def good(**over: Any) -> dict[str, bool]:
    args: dict[str, Any] = {
        "dry_run": False,
        "history_cutoff": "2025-12-31",
        "reports": _base_reports(),
        "non_executable": [],
        "unsupplied": [],
        "parent_blocked": [],
        "transition_outcomes": (),
        "proven_no_posted_lines": set(),
        "cutoff_side_error": None,
        "cutoff_sections": {
            "straddlers": {"side_file": "r.straddlers.json"},
            "subkobo": {"side_file": "r.subkobo.json"},
        },
        "cutoff_side_sha": "a" * 64,
        "itemised_file_written": True,
        "refusal_sources_incomplete": False,
        "destination_not_empty": False,
    }
    args.update(over)
    return lc.ledger_checks(**args)


def test_the_baseline_is_ledger_complete_and_every_check_is_a_strict_bool() -> None:
    checks = good()
    assert set(checks) == set(lc.CHECK_KEYS)
    assert all(v is True for v in checks.values())
    assert lc.ledger_complete(checks) is True


# one case per condition: (name, overrides, the check that must flip)
CONDITIONS = [
    ("dry run", {"dry_run": True}, "not_dry_run"),
    ("no history cutoff", {"history_cutoff": None}, "history_cutoff_set"),
    (
        "a ledger report is incomplete",
        {"reports": reports_with(journal_lines={"complete": False})},
        "ledger_reports_complete",
    ),
    ("a ledger table has no report", {"reports": _base_reports()[1:]}, "ledger_reports_present"),
    ("ledger table non-executable", {"non_executable": ["mod_accounting.accounts"]}, "ledger_tables_executable"),
    ("ledger table unsupplied", {"unsupplied": ["mod_accounting.fiscal_years"]}, "ledger_tables_executable"),
    ("ledger table parent-blocked", {"parent_blocked": ["mod_accounting.journal_lines"]}, "ledger_tables_executable"),
    (
        "cutoff census does not balance",
        {"reports": reports_with(posted_ledger_lines={"history_cutoff_excluded": 9})},
        "cutoff_census_balanced",
    ),
    (
        "cutoff census was not taken",
        {"reports": reports_with(journal_entries={"history_cutoff": None, "history_cutoff_source": None})},
        "cutoff_census_balanced",
    ),
    ("cutoff side file error", {"cutoff_side_error": "OSError"}, "cutoff_side_files_written"),
    ("history side file sha missing", {"cutoff_side_sha": None}, "cutoff_side_files_written"),
    (
        "straddlers side file missing",
        {"cutoff_sections": {"straddlers": {"side_file": None}, "subkobo": {"side_file": "x"}}},
        "cutoff_side_files_written",
    ),
    (
        "subkobo side file missing",
        {"cutoff_sections": {"straddlers": {"side_file": "x"}, "subkobo": {"side_file": None}}},
        "cutoff_side_files_written",
    ),
    ("itemised file not written", {"itemised_file_written": False}, "itemised_file_written_and_balanced"),
    ("refusal sources incomplete", {"refusal_sources_incomplete": True}, "refusal_sources_complete"),
    ("destination not empty", {"destination_not_empty": True}, "destination_guard_passed"),
    (
        "a ledger transition exception",
        {"transition_outcomes": (Outcome("mod_accounting.fiscal_periods", [exc("gl.fiscal_period")]),)},
        "ledger_transition_exceptions_zero",
    ),
]


@pytest.mark.parametrize(("name", "over", "key"), CONDITIONS, ids=[c[0] for c in CONDITIONS])
def test_flipping_each_condition_gives_false_with_the_matching_check(name: str, over: dict, key: str) -> None:
    checks = good(**over)
    assert checks[key] is False, name
    assert lc.ledger_complete(checks) is False
    assert [k for k, v in checks.items() if v is False] == [key], name  # only the matching key flips


def test_non_ledger_gaps_do_not_affect_ledger_complete() -> None:
    """Non-GL rows (AP lines, HR, inventory, the blocked specs) are caught at the F8 gate, not here."""
    checks = good(
        non_executable=["mod_tax.tax_returns", "mod_hr.documents"],
        unsupplied=["mod_expenses.claims"],
        parent_blocked=["mod_payables.supplier_invoice_lines"],
        transition_outcomes=(Outcome("mod_payables.supplier_invoices", [exc("ap.invoice", "i1", "status", "x")]),),
    )
    assert lc.ledger_complete(checks) is True


def test_the_allow_list_is_closed_and_each_row_must_be_proven_to_have_no_posted_lines() -> None:
    def run(*exceptions: RowException, proven=("j1", "j2"), table="mod_accounting.journal_entries") -> bool:
        return good(transition_outcomes=(Outcome(table, list(exceptions)),), proven_no_posted_lines=proven)[
            "ledger_transition_exceptions_zero"
        ]

    assert run(journal_exc("j1", APPROVED), journal_exc("j2", SUBMITTED)) is True
    assert run(journal_exc("j1", APPROVED), proven=("j2",)) is False  # not proven for this journal
    assert run(journal_exc("j1", APPROVED), proven=()) is False
    assert run(journal_exc("j1", APPROVED), proven=None) is False  # the proof could not be taken
    assert run(journal_exc("j1", lc.NO_MODULE_STATUS_REASON.format(status="REJECTED"))) is False
    assert run(journal_exc("j1", "transition to POSTED rejected (IntegrityError): x")) is False
    assert run(journal_exc("j1", "legacy status 'SUBMITTED' has no ruled module lifecycle mapping")) is False
    assert run(journal_exc("j1", APPROVED, column="posting_date")) is False
    assert run(journal_exc("j1", APPROVED), table="mod_accounting.fiscal_periods") is False  # periods: never allowed
    assert run(journal_exc("j1", APPROVED), journal_exc("j9", APPROVED)) is False  # one unproven row refuses all
    refusing, allowed = lc.ledger_transition_exceptions_remaining(
        (Outcome("mod_accounting.journal_entries", [journal_exc("j1"), journal_exc("j9")]),), {"j1"}
    )
    assert (refusing, allowed) == (1, 1)
    assert lc.allowlisted_journal_keys(
        (Outcome("mod_accounting.journal_entries", [journal_exc("j1"), journal_exc("j3", "other")]),)
    ) == {"j1"}


def test_the_allow_listed_reasons_are_the_ones_the_transition_step_emits() -> None:
    from erp_v2.importer import transitions

    assert transitions.NO_MODULE_STATUS_REASON is lc.NO_MODULE_STATUS_REASON
    assert lc.ALLOWED_TRANSITION_REASONS == {APPROVED, SUBMITTED}
    lifecycle = transitions._LIFECYCLES["mod_accounting.journal_entries"]
    assert {s for s, path in lifecycle.items() if path is None} == set(lc.ALLOWED_NO_POSTED_LINES_STATUSES)


def test_the_cutoff_census_equation() -> None:
    assert lc.census_balanced(Rep("t")) is True
    assert lc.census_balanced(Rep("t", history_cutoff_source=26)) is False
    assert lc.census_balanced(Rep("t", history_cutoff_straddle_excluded=3)) is False  # double counted
    assert lc.census_balanced(Rep("t", history_cutoff_source=None)) is False
    assert lc.census_balanced(Rep("t", history_cutoff=None)) is False


def test_the_itemised_file_rule() -> None:
    balanced = {"balanced": True}
    assert lc.itemised_written({"ran": True, "itemised_file": "r.json.transforms.json", "partition": balanced}) is True
    # F2: an unbalanced (or missing) partition means the itemised file misses items
    assert lc.itemised_written({"ran": True, "itemised_file": "f", "partition": {"balanced": False}}) is False
    assert lc.itemised_written({"ran": True, "itemised_file": "f", "partition": {"balanced": 1}}) is False
    assert lc.itemised_written({"ran": True, "itemised_file": "f", "partition": {}}) is False
    assert lc.itemised_written({"ran": True, "itemised_file": "f"}) is False
    # a non-empty queue is the as-is ruling and stays allowed
    assert lc.itemised_written(
        {"ran": True, "itemised_file": "f", "partition": balanced, "queue": {"invoices": 3}, "incomplete": ["q"]}
    )
    assert lc.itemised_written({"ran": False}) is True  # no transforms in this run: nothing to itemise
    assert lc.itemised_written({"ran": True, "itemised_file_error": "OSError"}) is False
    assert lc.itemised_written({"ran": True}) is False  # ran but no file recorded


def test_ledger_complete_demands_exactly_the_named_boolean_checks() -> None:
    checks = good()
    assert lc.ledger_complete({**checks, "not_dry_run": 1}) is False  # truthy is not True
    assert lc.ledger_complete({k: v for k, v in checks.items() if k != "itemised_file_written_and_balanced"}) is False
    assert lc.ledger_complete({**checks, "extra": True}) is False
    assert lc.ledger_complete({}) is False


def test_exceptions_sha256_is_order_independent_and_changes_on_any_edit() -> None:
    a, b, c = exc(key="1"), exc(key="2", reason="other"), exc("ap.invoice", "9", "total", "mismatch")

    def sha(exceptions, **blocked) -> str:
        args = {"non_executable": [], "unsupplied": [], "parent_blocked": []} | blocked
        return lc.exceptions_sha256(exceptions, **args)

    base = sha([a, b, c], non_executable=["t1", "t2"], unsupplied=["u"], parent_blocked=["p"])
    assert SHA_RE.fullmatch(base)
    assert base == sha([c, a, b], non_executable=["t2", "t1"], unsupplied=["u"], parent_blocked=["p"])  # order only
    assert base != sha([a, b], non_executable=["t1", "t2"], unsupplied=["u"], parent_blocked=["p"])  # removed
    assert base != sha([a, b, c, exc(key="3")], non_executable=["t1", "t2"], unsupplied=["u"], parent_blocked=["p"])
    assert base != sha([a, b, c, c], non_executable=["t1", "t2"], unsupplied=["u"], parent_blocked=["p"])  # duplicate
    for edited in (
        replace(a, source_table="gl.y"),
        replace(a, source_key="1x"),
        replace(a, column="d"),
        replace(a, reason="r2"),
    ):
        assert base != sha([edited, b, c], non_executable=["t1", "t2"], unsupplied=["u"], parent_blocked=["p"])
    # the blocked names count, and so does the kind of block
    assert base != sha([a, b, c], non_executable=["t1"], unsupplied=["u"], parent_blocked=["p"])
    assert base != sha([a, b, c], non_executable=["t1", "t2", "t3"], unsupplied=["u"], parent_blocked=["p"])
    assert base != sha([a, b, c], non_executable=["t1", "t2"], unsupplied=["p"], parent_blocked=["u"])
    assert sha([]) == sha(()) and sha([]) != sha([a])


def test_the_sha_recomputed_from_a_receipt_equals_the_sha_the_importer_computes() -> None:
    """F5: the parser re-derives exceptions_sha256 from the receipt's own lists; both sides must agree."""
    rows = [exc(key="2", reason="b"), exc("ap.invoice", "9", "total", "mismatch")]
    direct = lc.exceptions_sha256(rows, non_executable=["t1"], unsupplied=["u"], parent_blocked=["p"])
    receipt = {
        "exceptions": [
            {"source_table": e.source_table, "source_key": e.source_key, "column": e.column, "reason": e.reason}
            for e in reversed(rows)
        ],
        "specs_skipped_non_executable": ["t1"],
        "specs_skipped_unsupplied_run_constants": ["u"],
        "specs_skipped_parent_not_imported": ["p"],
    }
    assert lc.exceptions_sha256_from_receipt(receipt) == direct
    assert lc.exceptions_sha256_from_receipt({**receipt, "exceptions": None}) is None
    assert lc.exceptions_sha256_from_receipt({**receipt, "specs_skipped_non_executable": "t1"}) is None
    assert lc.exceptions_sha256_from_receipt({**receipt, "exceptions": [{"source_table": "t"}]}) is None


def test_every_mod_accounting_table_is_classified() -> None:
    """A new accounting table must be put in LEDGER_FAMILY or NON_LEDGER_ACCOUNTING (with a reason), or this fails."""
    from erp_v2.importer.cli import _destination_tables
    from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

    assert not (lc.LEDGER_FAMILY & set(lc.NON_LEDGER_ACCOUNTING)), "a table is in both lists"
    assert all(reason.strip() for reason in lc.NON_LEDGER_ACCOUNTING.values())
    classified = lc.LEDGER_FAMILY | set(lc.NON_LEDGER_ACCOUNTING)
    assert all(t.startswith("mod_accounting.") for t in classified)
    in_metadata = {t for t in _destination_tables() if t.startswith("mod_accounting.")}
    assert in_metadata - classified == set(), "unclassified mod_accounting tables"
    assert classified - in_metadata == set(), "classified tables that no longer exist"
    pairings = {p.destination for p in ALL_WAVE_PAIRINGS if p.destination.startswith("mod_accounting.")}
    assert pairings - classified == set(), "unclassified mod_accounting destination specs"
    # every ledger-family table is imported from a source, or the family check could never be satisfied
    assert {p.destination for p in ALL_WAVE_PAIRINGS if p.source is not None} >= lc.LEDGER_FAMILY
