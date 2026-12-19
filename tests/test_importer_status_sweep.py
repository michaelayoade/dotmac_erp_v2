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

from erp_v2.importer import cli
from erp_v2.importer.spec import build_spec, destination_columns_from_table

WORD_COLUMN = re.compile(
    r"(^|_)(status|state|kind|type|method|severity|priority|direction|urgency|outcome|category|class|level|mode|"
    r"phase|stage)$"
)

# Reasons (a column on the list is copied as v1 wrote it):
EXACT = "v1 and v2 words are the same words (design 7.2, 'Already correct')"
FREE_TEXT = "free text in v2, no check to fail (design 7.2, 'Free text in v2')"
REFUSED_VISIBLY = "design 7.2 'Refused visibly': a word v2 cannot hold is refused by the destination, 0 rows in v1"
DOES_NOT_RUN = "the pairing does not run until it has its own design (design 7.1/7.2)"
UNREVIEWED = "NOT reviewed in design c0-status-words: needs a ruling before the word is trusted"

RAW_WORD_COLUMNS: Mapping[tuple[str, str], str] = {
    ("mod_people.employees", "status"): EXACT,
    ("mod_people.position_assignments", "assignment_type"): EXACT,
    ("mod_accounting.accounts", "kind"): EXACT,
    ("mod_accounting.journal_entries", "source_document_kind"): FREE_TEXT,
    ("mod_accounting.posted_ledger_lines", "source_document_kind"): FREE_TEXT,
    ("mod_tax.tax_returns", "status"): DOES_NOT_RUN,
    ("mod_expenses.expense_policies", "status"): REFUSED_VISIBLY,
    ("mod_expenses.expense_requests", "status"): DOES_NOT_RUN,
    ("mod_expenses.expense_lifecycle_events", "from_status"): "event history carries no from_status of its own",
    ("mod_approvals.approval_requests", "subject_type"): REFUSED_VISIBLY,
    ("mod_approvals.approval_requests", "state"): REFUSED_VISIBLY,
    ("mod_approvals.approval_requests", "current_level"): REFUSED_VISIBLY,
    ("mod_approvals.approval_decisions", "level"): REFUSED_VISIBLY,
    ("mod_agreements.agreements", "agreement_type"): REFUSED_VISIBLY,
    ("mod_agreements.agreements", "status"): REFUSED_VISIBLY,
    ("mod_inventory.stock_reservations", "status"): REFUSED_VISIBLY,
    ("mod_projects.project_template_task_dependencies", "dependency_type"): REFUSED_VISIBLY,
    ("mod_documents.documents", "state"): DOES_NOT_RUN,
    ("mod_forms.forms", "form_type"): FREE_TEXT,
    (
        "mod_payments.payment_intents",
        "status",
    ): "online payment attempts: nearly all refused as their purpose is not exact",
    ("mod_payroll.pay_structure_rules", "settlement_mode"): UNREVIEWED,
    ("mod_payroll.payroll_calculation_lines", "settlement_mode"): UNREVIEWED,
    ("mod_sales.quotes", "discount_type"): UNREVIEWED,
    ("mod_sales.quotes", "accepted_by_kind"): UNREVIEWED,
    ("hr_appraisal_cycles", "status"): REFUSED_VISIBLY,
    ("hr_appraisals", "status"): REFUSED_VISIBLY,
    ("hr_appraisal_appeals", "status"): REFUSED_VISIBLY,
    ("hr_appraisal_appeals", "requested_outcome"): UNREVIEWED,
    ("hr_appraisal_outcome_actions", "action_type"): FREE_TEXT,
    ("hr_appraisal_feedback", "feedback_type"): UNREVIEWED,
    ("hr_kras", "category"): FREE_TEXT,
    ("hr_disciplinary_cases", "violation_type"): FREE_TEXT,
    ("hr_case_actions", "action_type"): UNREVIEWED,
    ("hr_case_documents", "document_type"): FREE_TEXT,
    ("hr_grievances", "category"): FREE_TEXT,
    ("hr_grievances", "status"): REFUSED_VISIBLY,
    ("hr_job_openings", "employment_type"): UNREVIEWED,
    ("hr_interviews", "interview_type"): UNREVIEWED,
    ("hr_checklist_templates", "template_type"): FREE_TEXT,
    ("hr_checklist_template_items", "category"): FREE_TEXT,
    ("hr_onboarding_activities", "category"): FREE_TEXT,
    ("hr_onboarding_activities", "status"): "the task status is free text in v1 (design 7.2)",
    ("hr_employee_separations", "separation_type"): UNREVIEWED,
    ("hr_clearance_items", "category"): FREE_TEXT,
    ("hr_training_programs", "training_type"): FREE_TEXT,
    ("hr_training_programs", "category"): FREE_TEXT,
    ("hr_training_events", "status"): REFUSED_VISIBLY,
    ("hr_training_attendees", "status"): REFUSED_VISIBLY,
    ("hr_qualifications", "qualification_type"): UNREVIEWED,
    ("hr_competencies", "category"): FREE_TEXT,
    ("hr_skills", "category"): FREE_TEXT,
    ("hr_employee_skills", "proficiency_level"): UNREVIEWED,
    ("fleet_vehicle_profiles", "vehicle_type"): FREE_TEXT,
    ("fleet_vehicle_profiles", "fuel_type"): FREE_TEXT,
    ("fleet_fuel_logs", "fuel_type"): FREE_TEXT,
    ("fleet_reservations", "status"): REFUSED_VISIBLY,
    ("fleet_incidents", "incident_type"): UNREVIEWED,
    ("fleet_incidents", "status"): REFUSED_VISIBLY,
    ("fleet_maintenance_records", "maintenance_type"): UNREVIEWED,
    ("fleet_vehicle_documents", "document_type"): FREE_TEXT,
    ("ps_funds", "fund_type"): UNREVIEWED,
    ("ps_appropriations", "appropriation_type"): UNREVIEWED,
    ("ps_appropriations", "status"): REFUSED_VISIBLY,
    ("ps_commitments", "commitment_type"): UNREVIEWED,
    ("ps_commitments", "status"): REFUSED_VISIBLY,
    ("ps_commitments", "source_type"): UNREVIEWED,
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
            if WORD_COLUMN.search(col) and col not in spec.fk_rewrites and col not in spec.lookups
        }
        constants |= {
            (pairing.destination, col, str(value))
            for col, value in spec.constants.items()
            if WORD_COLUMN.search(col) and col not in spec.fk_rewrites and col not in spec.lookups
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


def test_every_listed_entry_has_a_reason_and_the_unreviewed_ones_are_few_and_named() -> None:
    assert all(reason.strip() for reason in RAW_WORD_COLUMNS.values())
    assert all(reason.strip() for reason in CONSTANT_WORD_COLUMNS.values())
    unreviewed = sorted(key for key, reason in RAW_WORD_COLUMNS.items() if reason == UNREVIEWED)
    assert len(unreviewed) <= 25, unreviewed  # the list is a debt register: it may shrink, not grow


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
