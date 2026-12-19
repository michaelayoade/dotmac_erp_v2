"""The sweep of design c0-status-words 7.3: no v1 fixed-word column reaches v2 without a map, and every constant
written into a status-like column is on a written list.

The test reads every pairing. A destination column named like a fixed word (status, state, kind, type, method, ...)
that is copied raw (no map, no lookup) must be on RAW_WORD_COLUMNS with the reason it is safe, and a constant written
into such a column must be on CONSTANT_WORD_COLUMNS. Both lists are compared in both directions: a new column fails
until it is listed, and a listed column that no longer exists fails until it is removed. This is how the disposal
`completed` constant was missed: nothing listed constants."""

from __future__ import annotations

import re
from collections.abc import Mapping

import sqlalchemy as sa

from erp_v2.importer import cli
from erp_v2.importer.landed_vocabulary import landed_vocabulary
from erp_v2.importer.spec import build_spec, destination_columns_from_table

WORD_COLUMN = re.compile(
    r"(^|_)(status|state|kind|type|method|severity|priority|direction|urgency|outcome|category|class|level|mode|"
    r"phase|stage|classification|action|result)$"
)

# What a listed column is, and what the test proves about it (review M9: a reason is checked, never just written):
EXACT = "exact"  # v1 and v2 use the same words; v2 has a check or enum, so a different word is refused by the database
REFUSED_VISIBLY = "refused_visibly"  # v2 has a real check or enum: a word it cannot hold is refused, 0 rows today
AFTER_LANDING = "checked_after_landing"  # no database check, but landed_vocabulary() names the column after landing
FREE_TEXT = "free_text"  # v2 has no check and no enum: any word is a valid word
NUMBER = "number"  # a number, not a word (an integer column)
NUMBER_TEXT = "number_text"  # v1 holds a number from 1 to 5, v2 keeps it as text
NOT_COPIED = "not_copied"  # v1 has no such column: nothing is copied and the destination default applies
DOES_NOT_RUN = "does_not_run"  # the pairing does not run; it needs a map if it ever does (design 7.1)

RAW_WORD_COLUMNS: Mapping[tuple[str, str], str] = {
    ("mod_people.employees", "status"): EXACT,
    ("mod_people.position_assignments", "assignment_type"): EXACT,
    ("mod_people.positions", "vacancy_routing_policy"): EXACT,
    ("mod_accounting.accounts", "kind"): EXACT,
    ("mod_accounting.accounts", "normal_balance"): EXACT,
    ("mod_accounting.journal_entries", "source_document_kind"): FREE_TEXT,
    ("mod_accounting.posted_ledger_lines", "source_document_kind"): FREE_TEXT,
    ("mod_tax.tax_returns", "status"): REFUSED_VISIBLY,
    ("mod_expenses.expense_policies", "status"): REFUSED_VISIBLY,
    ("mod_expenses.expense_policy_evaluations", "result"): REFUSED_VISIBLY,
    ("mod_expenses.expense_requests", "status"): REFUSED_VISIBLY,
    ("mod_expenses.expense_lifecycle_events", "from_status"): FREE_TEXT,
    ("mod_approvals.approval_requests", "subject_type"): FREE_TEXT,
    ("mod_approvals.approval_requests", "state"): AFTER_LANDING,
    ("mod_approvals.approval_requests", "current_level"): NUMBER,
    ("mod_approvals.approval_decisions", "level"): NUMBER,
    ("mod_approvals.approval_decisions", "action"): AFTER_LANDING,
    ("mod_agreements.agreements", "agreement_type"): FREE_TEXT,
    ("mod_agreements.agreements", "status"): AFTER_LANDING,
    ("mod_inventory.stock_reservations", "status"): AFTER_LANDING,
    ("mod_projects.project_template_task_dependencies", "dependency_type"): AFTER_LANDING,
    ("mod_documents.documents", "state"): DOES_NOT_RUN,
    ("mod_forms.forms", "form_type"): FREE_TEXT,
    ("mod_payments.payment_intents", "status"): REFUSED_VISIBLY,
    ("mod_payroll.pay_structure_rules", "settlement_mode"): NOT_COPIED,
    ("mod_payroll.payroll_calculation_lines", "settlement_mode"): NOT_COPIED,
    ("mod_sales.quotes", "discount_type"): NOT_COPIED,
    ("mod_sales.quotes", "accepted_by_kind"): NOT_COPIED,
    ("hr_appraisal_cycles", "status"): REFUSED_VISIBLY,
    ("hr_appraisals", "status"): REFUSED_VISIBLY,
    ("hr_appraisal_appeals", "status"): REFUSED_VISIBLY,
    ("hr_appraisal_appeals", "requested_outcome"): FREE_TEXT,
    ("hr_appraisal_outcome_actions", "action_type"): FREE_TEXT,
    ("hr_appraisal_feedback", "feedback_type"): FREE_TEXT,
    ("hr_kras", "category"): FREE_TEXT,
    ("hr_disciplinary_cases", "violation_type"): FREE_TEXT,
    ("hr_case_documents", "document_type"): FREE_TEXT,
    ("hr_grievances", "category"): FREE_TEXT,
    ("hr_grievances", "status"): REFUSED_VISIBLY,
    ("hr_job_openings", "employment_type"): FREE_TEXT,
    ("hr_interviews", "interview_type"): FREE_TEXT,
    ("hr_checklist_template_items", "category"): FREE_TEXT,
    ("hr_onboarding_activities", "category"): FREE_TEXT,
    ("hr_onboarding_activities", "status"): REFUSED_VISIBLY,
    ("hr_clearance_items", "category"): FREE_TEXT,
    ("hr_training_programs", "training_type"): FREE_TEXT,
    ("hr_training_programs", "category"): FREE_TEXT,
    ("hr_training_events", "status"): REFUSED_VISIBLY,
    ("hr_training_attendees", "status"): REFUSED_VISIBLY,
    ("hr_competencies", "category"): FREE_TEXT,
    ("hr_skills", "category"): FREE_TEXT,
    ("hr_employee_skills", "proficiency_level"): NUMBER_TEXT,
    ("fleet_vehicle_profiles", "vehicle_type"): FREE_TEXT,
    ("fleet_vehicle_profiles", "fuel_type"): FREE_TEXT,
    ("fleet_fuel_logs", "fuel_type"): FREE_TEXT,
    ("fleet_reservations", "status"): REFUSED_VISIBLY,
    ("fleet_incidents", "status"): REFUSED_VISIBLY,
    ("fleet_vehicle_documents", "document_type"): FREE_TEXT,
    ("ps_commitments", "source_type"): FREE_TEXT,
    ("ps_appropriations", "status"): REFUSED_VISIBLY,
    ("ps_commitments", "status"): REFUSED_VISIBLY,
    ("ps_virements", "status"): REFUSED_VISIBLY,
    ("lease_contracts", "status"): REFUSED_VISIBLY,
    ("lease_payment_schedule", "status"): REFUSED_VISIBLY,
}

# Every constant the importer writes into a word-like column, and why that is the whole truth about the v1 row.
CONSTANT_WORD_COLUMNS: Mapping[tuple[str, str, str], str] = {
    ("parties", "party_type", "person"): "v1 people are people; organisations arrive through their own pairing",
    (
        "mod_payroll.employee_pay_assignments",
        "status",
        "active",
    ): "assignments made for payslips: current by definition",
    (
        "mod_accounting.fiscal_periods",
        "status",
        "FUTURE",
    ): "initial word; the status walk moves a period to its v1 word",
    ("mod_accounting.journal_entries", "status", "DRAFT"): "journals land as drafts; nothing posts to the ledger",
    ("mod_payables.supplier_invoices", "status", "DRAFT"): "invoices land as drafts; the walk moves them",
    ("mod_payments.payment_intents", "provider_type", "paystack"): "the only provider v1 recorded",
    ("mod_sales.quotes", "authored_by_kind", "user"): "v1 quotes are written by users",
    ("mod_projects.project_template_tasks", "status", "todo"): "template tasks have no status in v1",
    ("mod_projects.project_template_tasks", "priority", "medium"): "template tasks have no priority in v1",
    ("mod_projects.project_tasks", "priority", "medium"): "v1 tasks carry no priority",
    ("hr_employment_changes", "change_type", "promotion"): "the pairing reads v1's promotion table",
    ("hr_employment_changes", "change_type", "transfer"): "the pairing reads v1's transfer table",
}


def _has_word_check(table: sa.Table, column: str) -> bool:
    """A real database enum, or a CHECK of the form ``<column> IN (...)``, on the column."""

    if isinstance(table.c[column].type, sa.Enum):
        return True
    return any(
        re.search(rf"(^|\.|\s){column} IN", str(getattr(constraint, "sqltext", ""))) for constraint in table.constraints
    )


def _vocabulary() -> set[tuple[str, str]]:
    return {(v.destination_table, v.column) for v in landed_vocabulary()}


def _is_word_column(table: sa.Table, destination: str, column: str) -> bool:
    """Named like a fixed word, or checked as one by v2's own enum or CHECK, or named by the landed vocabulary."""

    return bool(WORD_COLUMN.search(column) or _has_word_check(table, column) or (destination, column) in _vocabulary())


def _scan(pairings) -> tuple[set[tuple[str, str]], set[tuple[str, str, str]]]:
    tables = cli._destination_tables()
    raw: set[tuple[str, str]] = set()
    constants: set[tuple[str, str, str]] = set()
    for pairing in pairings:
        table = tables.get(pairing.destination)
        if pairing.source is None or table is None or pairing.source_row_refusal:
            continue
        dest_columns = destination_columns_from_table(table)
        source_columns = sorted(set(pairing.renames.values()) | {c.name for c in dest_columns})
        spec = build_spec(
            source_table=pairing.source,
            destination_table=pairing.destination,
            source_columns=source_columns,
            destination_columns=dest_columns,
            renames=pairing.renames,
            constants=pairing.constants,
            fk_rewrites=pairing.fk_rewrites,
            lookups=pairing.lookups,
            computed=pairing.computed,
            row_hash_columns=pairing.row_hash_columns,
            null_fallbacks=pairing.null_fallbacks,
            deferred=pairing.deferred,
            json_columns=pairing.json_columns,
            source_row_refusal=pairing.source_row_refusal,
            sub_origin=None,
        )
        raw |= {
            (pairing.destination, col)
            for col in spec.column_map
            if _is_word_column(table, pairing.destination, col)
            and col not in spec.fk_rewrites
            and col not in spec.lookups
        }
        constants |= {
            (pairing.destination, col, str(value))
            for col, value in spec.constants.items()
            if _is_word_column(table, pairing.destination, col)
            and col not in spec.fk_rewrites
            and col not in spec.lookups
        }
    return raw, constants


def test_every_raw_word_column_is_on_the_written_list() -> None:
    raw, _ = _scan(cli._ALL_PAIRINGS)
    assert raw - RAW_WORD_COLUMNS.keys() == set(), "a v1 word column reaches v2 raw: map it, or list it with a reason"
    assert RAW_WORD_COLUMNS.keys() - raw == set(), "listed but no longer copied raw: remove it from the list"


def test_every_constant_in_a_word_column_is_on_the_written_list() -> None:
    _, constants = _scan(cli._ALL_PAIRINGS)
    assert constants - CONSTANT_WORD_COLUMNS.keys() == set(), "a constant is written into a status-like column"
    assert CONSTANT_WORD_COLUMNS.keys() - constants == set(), "listed but no longer written: remove it from the list"


def test_the_disposal_constant_is_gone_and_the_columns_it_hid_are_mapped() -> None:
    raw, constants = _scan(cli._ALL_PAIRINGS)
    assert not any(dest == "mod_assets.asset_disposals" for dest, *_ in constants)
    for dest, column in (
        ("mod_assets.asset_disposals", "status"),
        ("mod_accounting.journal_entries", "kind"),
        ("mod_banking.bank_accounts", "status"),
        ("mod_banking.bank_statements", "status"),
        ("mod_expenses.expense_claims", "status"),
        ("mod_procurement.purchase_orders", "status"),
        ("mod_procurement.sourcing_events", "status"),
        ("hr_training_programs", "status"),
        ("ps_funds", "status"),
        ("hr_grievances", "severity"),
        ("hr_appraisal_outcome_actions", "status"),
    ):
        assert (dest, column) not in raw, (dest, column)


def test_no_column_is_left_unreviewed_and_every_reason_is_one_of_the_known_kinds() -> None:
    kinds = {EXACT, REFUSED_VISIBLY, AFTER_LANDING, FREE_TEXT, NUMBER, NUMBER_TEXT, NOT_COPIED, DOES_NOT_RUN}
    assert set(RAW_WORD_COLUMNS.values()) <= kinds  # zero unreviewed: a column has a kind or the test fails
    assert all(reason.strip() for reason in CONSTANT_WORD_COLUMNS.values())


def test_each_reason_is_proved_against_the_real_destination_column() -> None:
    """Review M9: a reason is checked, never just written. 'Refused visibly' needs a real check or enum on the column;
    'free text' needs none; 'checked after landing' needs the landed vocabulary; 'number' needs a number type."""

    tables = cli._destination_tables()
    vocabulary = _vocabulary()
    for (destination, column), kind in RAW_WORD_COLUMNS.items():
        table = tables[destination]
        checked = _has_word_check(table, column)
        if kind in (EXACT, REFUSED_VISIBLY):
            assert checked, (destination, column, "no database check or enum: it is not refused visibly")
        if kind == FREE_TEXT:
            assert not checked and (destination, column) not in vocabulary, (destination, column, "it is checked")
        if kind == AFTER_LANDING:
            assert (destination, column) in vocabulary and not checked, (destination, column)
        if kind == NUMBER:
            assert isinstance(table.c[column].type, sa.Integer), (destination, column)
        if kind == NUMBER_TEXT:
            assert not checked, (destination, column)


def test_the_scan_finds_a_raw_column_when_the_map_is_taken_away() -> None:
    from dataclasses import replace

    (journals,) = [p for p in cli._ALL_PAIRINGS if p.destination == "mod_accounting.journal_entries"]
    assert "kind" in journals.fk_rewrites
    raw, _ = _scan((journals,))
    assert ("mod_accounting.journal_entries", "kind") not in raw
    raw, _ = _scan((replace(journals, fk_rewrites={}),))
    assert ("mod_accounting.journal_entries", "kind") in raw
    with_constant = replace(journals, constants={**journals.constants, "status": "completed"})
    _, constants = _scan((with_constant,))
    assert ("mod_accounting.journal_entries", "status", "completed") in constants
