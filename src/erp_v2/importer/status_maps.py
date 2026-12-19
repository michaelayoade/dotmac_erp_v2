"""Closed, total v1 -> v2 label maps (design c0-importer-fix, sections 1.1-1.3).

Pattern of ``legacy_quotes.classify``: every v1 enum label is either mapped or a named refusal, and NULL or an
unknown label is a named refusal, never a pass-through. The refusal reason is ``<table>_<column>_unmapped`` (the
executor renders it as ``transform_queue:<reason>``) and never carries the label itself.

A map is a plain dict the executor reads as an ``fk_rewrites`` map:

- ``label -> v2 value`` for a mapped label;
- ``label -> {"_refusal": reason}`` for a v1 label that is ruled out;
- ``None -> {"_refusal": reason}``: a NULL value is refused (the executor only consults the map for NULL when the map
  has this entry);
- ``"_unmapped" -> {"_refusal": reason}``: the answer for any label not listed.

The tables here are NOT the shared ``legacy_lowercase_status`` map: six columns use that one, and a new token added
there would leak into the others. Only the exact v1 upper-case labels are accepted.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

REFUSAL_KEY: Final = "_refusal"  # == executor.TRANSFORM_REFUSAL_KEY
UNMAPPED_KEY: Final = "_unmapped"  # == executor.TRANSFORM_UNMAPPED_KEY


def build_map(
    reason: str, mapped: Mapping[Any, str], refused: Iterable[Any] = (), *, null_ok: bool = False
) -> dict[Any, Any]:
    """Closed total map: ``mapped`` labels translate, ``refused`` labels and everything else are named refusals.

    NULL is refused too, unless ``null_ok`` or the map itself maps NULL (``None`` among ``mapped``: the ruled answer is
    kept, never overwritten by a refusal). With ``null_ok`` the map carries no NULL entry, so a NULL value passes
    through to the column (for an optional column such as a lifecycle event's previous state)."""

    refusal = {REFUSAL_KEY: reason}
    result: dict[Any, Any] = {label: dict(refusal) for label in refused}
    overlap = set(result) & set(mapped)
    if overlap:
        raise ValueError(f"labels both mapped and refused: {sorted(overlap)}")
    result.update(mapped)
    if not null_ok and None not in mapped:
        result[None] = dict(refusal)
    result[UNMAPPED_KEY] = dict(refusal)
    return result


# --- recruitment (ruled: applicants, interviews and offers migrate) ---------------------------------------------

# v1 ApplicantStatus -> hr_job_applicants.status (ck_hr_applicants_status). OFFER_DECLINED -> withdrawn is what the v2
# respond_offer command does. SELECTED and OFFER_ACCEPTED are refused: v2 sets `hired` at acceptance and fills a slot,
# so either choice would state something v1 did not.
APPLICANT_MAPPED: Final[Mapping[str, str]] = {
    "NEW": "applied",
    "SCREENING": "screening",
    "SHORTLISTED": "screening",
    "INTERVIEW_SCHEDULED": "interview",
    "INTERVIEW_COMPLETED": "interview",
    "OFFER_EXTENDED": "offer",
    "OFFER_DECLINED": "withdrawn",
    "HIRED": "hired",
    "REJECTED": "rejected",
    "WITHDRAWN": "withdrawn",
}
APPLICANT_REFUSED: Final = ("SELECTED", "OFFER_ACCEPTED")

# v1 InterviewStatus -> hr_interviews.status (ck_hr_interviews_status). IN_PROGRESS has no v2 state.
INTERVIEW_MAPPED: Final[Mapping[str, str]] = {
    "SCHEDULED": "scheduled",
    "RESCHEDULED": "scheduled",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
    "NO_SHOW": "no_show",
}
INTERVIEW_REFUSED: Final = ("IN_PROGRESS",)

# v1 OfferStatus -> hr_job_offers.status (ck_hr_job_offers_status). The approval states have no v2 equivalent.
OFFER_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "EXTENDED": "extended",
    "DECLINED": "declined",
    "WITHDRAWN": "withdrawn",
    "EXPIRED": "expired",
    "ACCEPTED": "accepted",
    "CONVERTED": "accepted",
}
OFFER_REFUSED: Final = ("PENDING_APPROVAL", "APPROVED")

# --- disciplinary cases (section 1.2) ------------------------------------------------------------------------------

# Each target keeps the same onward moves as the v1 state (v1 discipline_service vs v2 hr/discipline.py).
CASE_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "reported",
    "QUERY_ISSUED": "queried",
    "RESPONSE_RECEIVED": "queried",
    "UNDER_INVESTIGATION": "queried",
    "HEARING_SCHEDULED": "hearing",
    "HEARING_COMPLETED": "hearing",
    "DECISION_MADE": "decided",
    "APPEAL_FILED": "appealed",
    "APPEAL_DECIDED": "appealed",
    "CLOSED": "closed",
    "WITHDRAWN": "withdrawn",
}

# CRITICAL is "Critical/gross misconduct" in v1's own comment. MODERATE lands as `moderate`: migration
# e2_0042_case_severity_moderate widens ck_hr_cases_severity (ruling M1), so no case is rewritten to minor or major.
CASE_SEVERITY_MAPPED: Final[Mapping[str, str]] = {
    "MINOR": "minor",
    "MODERATE": "moderate",
    "MAJOR": "major",
    "CRITICAL": "gross",
}
CASE_SEVERITY_REFUSED: Final[tuple[str, ...]] = ()

# --- procurement, fleet, attendance (section 1.3) -----------------------------------------------------------------

# v1 RequisitionStatus -> procurement_requisition_status. CONVERTED is refused: v2 `sourced` is not the same fact.
# SUBMITTED and BUDGET_VERIFIED are refused by name until the importer runs Starter's submit step: a requisition landed
# there has no content digest, so procurement then refuses its budget step, approval and rejection (review M5).
REQUISITION_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "APPROVED": "approved",
    "REJECTED": "rejected",
    "CANCELLED": "cancelled",
}
REQUISITION_SUBMIT_STEP: Final = "requisition_submit_step_unavailable"
REQUISITION_SUBMIT_STEP_WORDS: Final = ("SUBMITTED", "BUDGET_VERIFIED")
REQUISITION_STATUS_REFUSED: Final = ("CONVERTED", *REQUISITION_SUBMIT_STEP_WORDS)

# v1 RFQStatus -> sourcing_events.status (procurement_sourcing_status): the same words, lower case (design 5).
RFQ_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "PUBLISHED": "published",
    "CLOSED": "closed",
    "EVALUATED": "evaluated",
    "AWARDED": "awarded",
    "CANCELLED": "cancelled",
}
# v1 ProcurementMethod -> sourcing_events.method (procurement_sourcing_method): the same words, lower case.
RFQ_METHOD_MAPPED: Final[Mapping[str, str]] = {
    "DIRECT": "direct",
    "SELECTIVE": "selective",
    "OPEN_COMPETITIVE": "open_competitive",
}
# v1 QuotationResponseStatus -> bid_submissions.status (procurement_bid_status).
QUOTATION_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "RECEIVED": "submitted",
    "UNDER_EVALUATION": "under_evaluation",
    "ACCEPTED": "selected",
    "REJECTED": "rejected",
}
# v1 EvaluationStatus -> bid_evaluations.status (procurement_evaluation_status). v2 only holds finished evaluations, so
# DRAFT and IN_PROGRESS are refused by their own name, `evaluation_not_finished`.
EVALUATION_STATUS_MAPPED: Final[Mapping[str, str]] = {"COMPLETED": "completed", "APPROVED": "approved"}
EVALUATION_NOT_FINISHED: Final = "evaluation_not_finished"
EVALUATION_NOT_FINISHED_WORDS: Final = ("DRAFT", "IN_PROGRESS")
# v1 DisposalType -> asset_disposals.method (ck_asset_disposals_method): lower case, SCRAPPING -> scrap and
# INSURANCE_CLAIM -> insurance (design 6).
DISPOSAL_METHOD_MAPPED: Final[Mapping[str, str]] = {
    "SALE": "sale",
    "SCRAPPING": "scrap",
    "DONATION": "donation",
    "THEFT": "theft",
    "INSURANCE_CLAIM": "insurance",
    "TRADE_IN": "trade_in",
    "TRANSFER": "transfer",
}

# v1 UrgencyLevel; purchase_requisitions.urgency is free text in v2 whose default is "normal".
REQUISITION_URGENCY_MAPPED: Final[Mapping[str, str]] = {
    "NORMAL": "normal",
    "URGENT": "urgent",
    "EMERGENCY": "emergency",
}

# v1 MaintenanceStatus -> ck_fleet_maintenance_status.
MAINTENANCE_MAPPED: Final[Mapping[str, str]] = {
    "SCHEDULED": "scheduled",
    "IN_PROGRESS": "in_progress",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
}

# v1 AttendanceRequestStatus -> ck_hr_attendance_requests_status (v2 has no `pending`: it is `submitted`).
ATTENDANCE_REQUEST_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "PENDING": "submitted",
    "APPROVED": "approved",
    "REJECTED": "rejected",
}

# --- fixed assets (design 2.2; importer fix 3) -----------------------------------------------------------------------

# v1 AssetStatus -> mod_assets.assets.state (ck_assets_state). v1 PRE_USE_ASSET_STATUSES is exactly NOT_IN_USE and
# IN_STORE. FAULTY and UNDER_REPAIR are out of service. v1 sets RETIRED when it approves a disposal, so a RETIRED asset
# lands as `retired`, never `disposed` (Starter sets `disposed` only together with a disposal record); there are none
# on the 7-Dec snapshot, and the final extract must be checked again (review L-6).
ASSET_STATE_MAPPED: Final[Mapping[str, str]] = {
    "IN_USE": "in_service",
    "FULLY_DEPRECIATED": "in_service",
    "NOT_IN_USE": "registered",
    "IN_STORE": "registered",
    "FAULTY": "out_of_service",
    "UNDER_REPAIR": "out_of_service",
    "RETIRED": "retired",
}

# The same translation for a lifecycle event's previous/new state. Both columns are optional, so NULL passes through;
# any other label (for example a maintenance status carried by a maintenance event) is a named refusal.
ASSET_EVENT_STATE_MAPPED: Final[Mapping[str, str]] = ASSET_STATE_MAPPED

# v1 hr.AssignmentStatus -> mod_assets.asset_assignments.status (ck_asset_assignments_status). ISSUED is the one current
# holder (v1 refuses a second ISSUED row for an asset in its service); the other three are closed assignments. The
# v1 words are the enum NAMES (upper case): a lower-case or unknown word is a named refusal.
ASSET_ASSIGNMENT_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "ISSUED": "active",
    "RETURNED": "returned",
    "TRANSFERRED": "transferred",
    "LOST": "lost",
}

# v1 hr.AssetCondition -> the Starter dotmac-assets AssetCondition (ck_asset_assignments_issue_condition and
# ck_asset_assignments_return_condition). Both columns are optional, so NULL passes through.
ASSET_CONDITION_MAPPED: Final[Mapping[str, str]] = {
    "NEW": "new",
    "GOOD": "good",
    "FAIR": "fair",
    "POOR": "poor",
    "DAMAGED": "damaged",
}

# v1 AssetLifecycleEvent.event_type -> the Starter dotmac-assets event names (service.py). OWNERSHIP_CHANGED has no
# exact v2 name and keeps its v1 label; the free-form maintenance label (<entity>_<from>_TO_<to>) is not listed, so it
# is refused by name.
ASSET_EVENT_TYPE_MAPPED: Final[Mapping[str, str]] = {
    "STATE_CHANGED": "asset_state_changed",
    "LOCATION_CHANGED": "asset_location_changed",
    "ASSIGNED": "assignment_started",
    "RETURNED": "assignment_returned",
    "OWNERSHIP_TRANSFERRED": "assignment_transferred",
    "OWNERSHIP_CHANGED": "OWNERSHIP_CHANGED",
}

# --- projects, tickets, stock, forms (importer fix 5, plan section 2 F-1, review c0-pr-fix5-review H-2) ---------------
#
# These Starter columns have no database check, so an unreadable v1 word used to land and count as success; the
# first status change or stock receipt then failed. Targets are the vocabularies of the LOCKED module versions (uv.lock:
# dotmac-projects 0.1.0a1 `contracts.ProjectStatus`/`Priority`, dotmac-ticketing 0.1.0a4 `lifecycle.Status`/`Priority`,
# dotmac-inventory 0.2.0a1 `contracts.CostingMethod`/`SerialStatus`, dotmac-forms 0.2.0a1
# `contracts.FieldType`); tests/test_importer_fix5_units.py asserts every target against the
# installed enums, so a pin move that drops a word fails CI.

# v1 ProjectStatus (core_org.project_status) -> dotmac_projects ProjectStatus. v2 `open` has no v1 source.
PROJECT_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "PLANNING": "planned",
    "ACTIVE": "active",
    "ON_HOLD": "on_hold",
    "COMPLETED": "completed",
    "CANCELLED": "canceled",
}

# v1 ProjectPriority -> dotmac_projects Priority (a superset: lower, low, medium, normal, high, urgent, critical).
PROJECT_PRIORITY_MAPPED: Final[Mapping[str, str]] = {
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "CRITICAL": "critical",
}

# --- project tasks (importer fix 6, plan section 3.2) -----------------------------------------------------------------
#
# v1 pm.TaskStatus -> dotmac_projects TaskStatus (the plan's table). ON_HOLD -> blocked: v2 has no `on_hold` task word,
# and `blocked` is the one that keeps the task from moving to `done`, as v1's hold did. `backlog` has no v1 source.
TASK_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "OPEN": "todo",
    "IN_PROGRESS": "in_progress",
    "PENDING_REVIEW": "review",
    "COMPLETED": "done",
    "CANCELLED": "canceled",
    "ON_HOLD": "blocked",
}

# v1 pm.TaskPriority -> dotmac_projects Priority (a superset: the same four words, lower case).
TASK_PRIORITY_MAPPED: Final[Mapping[str, str]] = {
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "URGENT": "urgent",
}

# v1 pm.MilestoneStatus -> the task status a milestone lands with (milestones land in project_tasks too). MISSED has no
# v2 meaning (v2 has no state for "target date passed, not achieved"; `blocked` or `canceled` would state something
# v1 did not), so it is a named refusal and never guessed.
MILESTONE_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "PENDING": "todo",
    "ACHIEVED": "done",
    "CANCELLED": "canceled",
}
MILESTONE_STATUS_REFUSED: Final = ("MISSED",)

# v1 TicketStatus -> dotmac_ticketing Status. REPLIED -> open is Michael's ruling of 2026-12-19 (projects-c0, review
# c0-pr-fix5-review.md M-1): v1 uses REPLIED for two things (staff "we replied" and Sub's "in progress"), the importer
# cannot tell them apart, and `waiting_on_customer` would pause the service clock on tickets that are being worked.
# `open` is true for both and never blames the customer.
TICKET_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "OPEN": "open",
    "REPLIED": "open",
    "ON_HOLD": "on_hold",
    "RESOLVED": "resolved",
    "CLOSED": "closed",
}

# v1 TicketPriority -> dotmac_ticketing Priority (four rungs, the same four words).
TICKET_PRIORITY_MAPPED: Final[Mapping[str, str]] = {
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "URGENT": "urgent",
}

# v1 CostingMethod -> dotmac_inventory CostingMethod (the same four methods, lower case).
ITEM_COSTING_METHOD_MAPPED: Final[Mapping[str, str]] = {
    "FIFO": "fifo",
    "WEIGHTED_AVERAGE": "weighted_average",
    "SPECIFIC_IDENTIFICATION": "specific_identification",
    "STANDARD_COST": "standard_cost",
}

# v1 inv.inventory_serial.status is free text; v1 code writes exactly AVAILABLE and ISSUED
# (services/inventory/serial.py).
# Starter's `SerialStatus` also has `quarantined`, which v1 never writes. Any other word is a named refusal.
SERIAL_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "AVAILABLE": "available",
    "ISSUED": "issued",
}

# v1 FormFieldType -> dotmac_forms 0.2.0a1 FieldType: the same 17 words, lower case. Used for form_field.field_type and
# for the form answer's field_type_snapshot.
FORM_FIELD_TYPE_MAPPED: Final[Mapping[str, str]] = {
    label: label.lower()
    for label in (
        "TEXT",
        "LONG_TEXT",
        "NUMBER",
        "DATE",
        "EMAIL",
        "PHONE",
        "URL",
        "SINGLE_CHOICE",
        "MULTI_CHOICE",
        "DROPDOWN",
        "CHECKBOX",
        "YES_NO",
        "FILE",
        "IMAGE",
        "PDF",
        "CONSENT",
        "RATING",
    )
}

# v1 FormSubmissionStatus -> mod_forms.form_submissions.status. v2 writes only `submitted`; v1 VOIDED has no v2
# state, so it is a named refusal (never guessed as submitted).
FORM_SUBMISSION_STATUS_MAPPED: Final[Mapping[str, str]] = {"SUBMITTED": "submitted"}
FORM_SUBMISSION_STATUS_REFUSED: Final = ("VOIDED",)

# v1 ``is_active`` (a boolean) -> a v2 customer account status (importer small fixes 7, review H-1). v1 deactivation is
# reversible (it refuses invoices and receipts, and the flag can be set again), so it is ``SUSPENDED``, never ``CLOSED``
# (final). Nothing lands as ``PROSPECT``. The v2 words are upper case (dotmac_customers AccountStatus). The keys are the
# two booleans: a NULL or any other value is a named refusal (v1 holds a NOT NULL boolean, so none is expected).
CUSTOMER_ACTIVE_MAPPED: Final[Mapping[Any, str]] = {True: "ACTIVE", False: "SUSPENDED"}

# v1 ``is_active`` -> the status of a reference row that v2 holds as ``active`` or ``retired`` (pay components, pay
# structures, tax jurisdictions, tax codes, bank institutions; review M-3). One shared closed map. v1 hides a row with
# the flag false; it is retired, not refused, because history (assignments, payslips, invoices) still points at it.
ACTIVE_RETIRED_MAPPED: Final[Mapping[Any, str]] = {True: "active", False: "retired"}

# The same flag for the two payroll catalogue tables only (pay components, pay structures; review N-1). Their v1 column
# is nullable with no database default, and v1 reads NULL as off everywhere (every picker tests ``is True``), so NULL
# lands ``retired`` like false, not as a refusal that would take the structure's assignments and payslips with it. The
# other three tables keep refusing NULL (their v1 columns are NOT NULL).
PAY_CATALOGUE_ACTIVE_MAPPED: Final[Mapping[Any, str]] = {True: "active", False: "retired", None: "retired"}

# Maps whose NULL is not an error (see ASSET_EVENT_STATE_MAPPED).
# --- journal types, bank words and plain lower-case maps (design c0-status-words 7.1, 7.2, PR 4) -----------------
# v1 JournalType -> journal_entries.kind (ck: STANDARD, ADJUSTMENT, CLOSING, OPENING, REVERSAL). RECURRING lands as
# STANDARD and REVALUATION as ADJUSTMENT (the amounts do not change; each is counted by name, see journal_kinds.py);
# INTERCOMPANY and CONSOLIDATION have no v2 kind and stay refused.
JOURNAL_KIND_MAPPED: Final[Mapping[str, str]] = {
    "STANDARD": "STANDARD",
    "ADJUSTMENT": "ADJUSTMENT",
    "CLOSING": "CLOSING",
    "OPENING": "OPENING",
    "REVERSAL": "REVERSAL",
    "RECURRING": "STANDARD",
    "REVALUATION": "ADJUSTMENT",
}
JOURNAL_KIND_REFUSED: Final = ("INTERCOMPANY", "CONSOLIDATION")
# v1 BankAccountStatus is lower case already; v2 has no `inactive` (ck_bank_accounts_status): refused by name.
BANK_ACCOUNT_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "active": "active",
    "suspended": "suspended",
    "closed": "closed",
}
BANK_ACCOUNT_STATUS_REFUSED: Final = ("inactive",)
# v1 BankStatementStatus is lower case already; v2 has no `processing` (ck_bank_statements_status): refused by name.
BANK_STATEMENT_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "imported": "imported",
    "reconciled": "reconciled",
    "closed": "closed",
}
BANK_STATEMENT_STATUS_REFUSED: Final = ("processing",)
# Upper case beside v2's lower case; nothing reads it (design 7.1: cosmetic).
OUTCOME_ACTION_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "PENDING": "pending",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
}
TRAINING_PROGRAM_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "ACTIVE": "active",
    "ARCHIVED": "archived",
}
FUND_STATUS_MAPPED: Final[Mapping[str, str]] = {"ACTIVE": "active", "FROZEN": "frozen", "CLOSED": "closed"}
GRIEVANCE_SEVERITY_MAPPED: Final[Mapping[str, str]] = {
    "LOW": "low",
    "MEDIUM": "medium",
    "HIGH": "high",
    "CRITICAL": "critical",
}


# Type words (design 7.2 and review M9): v1 writes capitals, v2 reads lower case. Each map is closed on v1's own enum:
# every word is that word in lower case, anything else (an unknown word, NULL, a lower-case or padded word) is refused.
def _lower_case(*words: str) -> Mapping[str, str]:
    return {word: word.lower() for word in words}


CASE_ACTION_TYPE_MAPPED: Final = _lower_case(
    "VERBAL_WARNING",
    "WRITTEN_WARNING",
    "FINAL_WARNING",
    "SUSPENSION_PAID",
    "SUSPENSION_UNPAID",
    "DEMOTION",
    "SALARY_REDUCTION",
    "TRANSFER",
    "MANDATORY_TRAINING",
    "PROBATION",
    "TERMINATION",
    "NO_ACTION",
    "EXONERATED",
)
SEPARATION_TYPE_MAPPED: Final = _lower_case(
    "RESIGNATION", "TERMINATION", "RETIREMENT", "REDUNDANCY", "CONTRACT_END", "DEATH", "OTHER"
)
QUALIFICATION_TYPE_MAPPED: Final = _lower_case(
    "HIGH_SCHOOL",
    "DIPLOMA",
    "ASSOCIATE",
    "BACHELORS",
    "MASTERS",
    "DOCTORATE",
    "PROFESSIONAL",
    "CERTIFICATION",
    "OTHER",
)
INCIDENT_TYPE_MAPPED: Final = _lower_case("ACCIDENT", "THEFT", "VANDALISM", "BREAKDOWN", "TRAFFIC_VIOLATION", "OTHER")
MAINTENANCE_TYPE_MAPPED: Final = _lower_case(
    "PREVENTIVE", "CORRECTIVE", "INSPECTION", "TIRE", "BODY", "ACCIDENT_REPAIR"
)
FUND_TYPE_MAPPED: Final = _lower_case("GENERAL", "CAPITAL", "SPECIAL", "DONOR", "TRUST", "REVOLVING", "CONSOLIDATED")
APPROPRIATION_TYPE_MAPPED: Final = _lower_case("ORIGINAL", "SUPPLEMENTARY", "VIREMENT_IN", "VIREMENT_OUT", "REDUCTION")
COMMITMENT_TYPE_MAPPED: Final = _lower_case("PURCHASE_ORDER", "CONTRACT", "PAYROLL", "OTHER")
# v2 allows only onboarding and separation (ck on hr_checklist_templates.template_type)
CHECKLIST_TEMPLATE_TYPE_MAPPED: Final = _lower_case("ONBOARDING", "SEPARATION")
LEASE_CLASSIFICATION_MAPPED: Final = _lower_case("FINANCE", "OPERATING", "SHORT_TERM", "LOW_VALUE")

NULL_PASSES: Final = frozenset({"asset_event_state_by_legacy", "asset_condition_by_legacy"})

# map name (as declared in a pairing's fk_rewrites) -> (refusal reason, mapped labels, ruled-out labels)
STATUS_MAP_SPECS: Final[Mapping[str, tuple[str, Mapping[Any, str], tuple[Any, ...]]]] = {
    "applicant_status_by_legacy": ("job_applicant_status_unmapped", APPLICANT_MAPPED, APPLICANT_REFUSED),
    "interview_status_by_legacy": ("interview_status_unmapped", INTERVIEW_MAPPED, INTERVIEW_REFUSED),
    "offer_status_by_legacy": ("job_offer_status_unmapped", OFFER_MAPPED, OFFER_REFUSED),
    "case_status_by_legacy": ("disciplinary_case_status_unmapped", CASE_STATUS_MAPPED, ()),
    "case_severity_by_legacy": (
        "disciplinary_case_severity_unmapped",
        CASE_SEVERITY_MAPPED,
        CASE_SEVERITY_REFUSED,
    ),
    "requisition_status_by_legacy": (
        "purchase_requisition_status_unmapped",
        REQUISITION_STATUS_MAPPED,
        REQUISITION_STATUS_REFUSED,
    ),
    "rfq_status_by_legacy": ("sourcing_event_status_unmapped", RFQ_STATUS_MAPPED, ()),
    "rfq_method_by_legacy": ("sourcing_event_method_unmapped", RFQ_METHOD_MAPPED, ()),
    "quotation_status_by_legacy": ("bid_submission_status_unmapped", QUOTATION_STATUS_MAPPED, ()),
    "evaluation_status_by_legacy": (
        "bid_evaluation_status_unmapped",
        EVALUATION_STATUS_MAPPED,
        EVALUATION_NOT_FINISHED_WORDS,
    ),
    "asset_disposal_method_by_legacy": ("asset_disposal_method_unmapped", DISPOSAL_METHOD_MAPPED, ()),
    "case_action_type_by_legacy": ("case_action_type_unmapped", CASE_ACTION_TYPE_MAPPED, ()),
    "separation_type_by_legacy": ("employee_separation_type_unmapped", SEPARATION_TYPE_MAPPED, ()),
    "qualification_type_by_legacy": ("qualification_type_unmapped", QUALIFICATION_TYPE_MAPPED, ()),
    "incident_type_by_legacy": ("vehicle_incident_type_unmapped", INCIDENT_TYPE_MAPPED, ()),
    "maintenance_type_by_legacy": ("maintenance_record_type_unmapped", MAINTENANCE_TYPE_MAPPED, ()),
    "fund_type_by_legacy": ("fund_type_unmapped", FUND_TYPE_MAPPED, ()),
    "appropriation_type_by_legacy": ("appropriation_type_unmapped", APPROPRIATION_TYPE_MAPPED, ()),
    "commitment_type_by_legacy": ("commitment_type_unmapped", COMMITMENT_TYPE_MAPPED, ()),
    "checklist_template_type_by_legacy": ("checklist_template_type_unmapped", CHECKLIST_TEMPLATE_TYPE_MAPPED, ()),
    "lease_classification_by_legacy": ("lease_classification_unmapped", LEASE_CLASSIFICATION_MAPPED, ()),
    "journal_kind_by_legacy": ("journal_entry_kind_unmapped", JOURNAL_KIND_MAPPED, JOURNAL_KIND_REFUSED),
    "bank_account_status_by_legacy": (
        "bank_account_status_unmapped",
        BANK_ACCOUNT_STATUS_MAPPED,
        BANK_ACCOUNT_STATUS_REFUSED,
    ),
    "bank_statement_status_by_legacy": (
        "bank_statement_status_unmapped",
        BANK_STATEMENT_STATUS_MAPPED,
        BANK_STATEMENT_STATUS_REFUSED,
    ),
    "outcome_action_status_by_legacy": ("outcome_action_status_unmapped", OUTCOME_ACTION_STATUS_MAPPED, ()),
    "training_program_status_by_legacy": ("training_program_status_unmapped", TRAINING_PROGRAM_STATUS_MAPPED, ()),
    "fund_status_by_legacy": ("fund_status_unmapped", FUND_STATUS_MAPPED, ()),
    "grievance_severity_by_legacy": ("grievance_severity_unmapped", GRIEVANCE_SEVERITY_MAPPED, ()),
    "requisition_urgency_by_legacy": ("purchase_requisition_urgency_unmapped", REQUISITION_URGENCY_MAPPED, ()),
    "maintenance_status_by_legacy": ("maintenance_record_status_unmapped", MAINTENANCE_MAPPED, ()),
    "attendance_request_status_by_legacy": (
        "attendance_request_status_unmapped",
        ATTENDANCE_REQUEST_MAPPED,
        (),
    ),
    "asset_state_by_legacy": ("asset_state_unmapped", ASSET_STATE_MAPPED, ()),
    "asset_event_state_by_legacy": ("asset_lifecycle_event_state_unmapped", ASSET_EVENT_STATE_MAPPED, ()),
    "asset_event_type_by_legacy": ("asset_lifecycle_event_type_unmapped", ASSET_EVENT_TYPE_MAPPED, ()),
    "asset_assignment_status_by_legacy": (
        "asset_assignment_status_unmapped",
        ASSET_ASSIGNMENT_STATUS_MAPPED,
        (),
    ),
    "asset_condition_by_legacy": ("asset_assignment_condition_unmapped", ASSET_CONDITION_MAPPED, ()),
    "project_status_by_legacy": ("project_status_unmapped", PROJECT_STATUS_MAPPED, ()),
    "project_priority_by_legacy": ("project_priority_unmapped", PROJECT_PRIORITY_MAPPED, ()),
    "task_status_by_legacy": ("project_task_status_unmapped", TASK_STATUS_MAPPED, ()),
    "task_priority_by_legacy": ("project_task_priority_unmapped", TASK_PRIORITY_MAPPED, ()),
    "milestone_status_by_legacy": (
        "project_milestone_status_unmapped",
        MILESTONE_STATUS_MAPPED,
        MILESTONE_STATUS_REFUSED,
    ),
    "ticket_status_by_legacy": ("ticket_status_unmapped", TICKET_STATUS_MAPPED, ()),
    "ticket_priority_by_legacy": ("ticket_priority_unmapped", TICKET_PRIORITY_MAPPED, ()),
    "item_costing_method_by_legacy": ("inventory_item_costing_method_unmapped", ITEM_COSTING_METHOD_MAPPED, ()),
    "valuation_costing_method_by_legacy": (
        "inventory_valuation_costing_method_unmapped",
        ITEM_COSTING_METHOD_MAPPED,
        (),
    ),
    "serial_status_by_legacy": ("inventory_serial_status_unmapped", SERIAL_STATUS_MAPPED, ()),
    "form_field_type_by_legacy": ("form_field_type_unmapped", FORM_FIELD_TYPE_MAPPED, ()),
    "form_answer_field_type_by_legacy": ("form_answer_field_type_unmapped", FORM_FIELD_TYPE_MAPPED, ()),
    "customer_status_by_active_flag": ("customer_active_flag_unmapped", CUSTOMER_ACTIVE_MAPPED, ()),
    "active_retired_status_by_active_flag": ("active_flag_unmapped", ACTIVE_RETIRED_MAPPED, ()),
    "pay_catalogue_status_by_active_flag": ("pay_catalogue_active_flag_unmapped", PAY_CATALOGUE_ACTIVE_MAPPED, ()),
    "form_submission_status_by_legacy": (
        "form_submission_status_unmapped",
        FORM_SUBMISSION_STATUS_MAPPED,
        FORM_SUBMISSION_STATUS_REFUSED,
    ),
}


def status_map(name: str) -> dict[Any, Any]:
    """The closed total map registered under ``name`` (a fresh dict per call)."""

    reason, mapped, refused = STATUS_MAP_SPECS[name]
    result = build_map(reason, mapped, refused, null_ok=name in NULL_PASSES)
    if name == "requisition_status_by_legacy":
        for word in REQUISITION_SUBMIT_STEP_WORDS:  # waiting for approval needs the submit step: its own name
            result[word] = {REFUSAL_KEY: REQUISITION_SUBMIT_STEP}
    if name == "evaluation_status_by_legacy":
        for word in EVALUATION_NOT_FINISHED_WORDS:  # a v1 evaluation that is not finished has its own name
            result[word] = {REFUSAL_KEY: EVALUATION_NOT_FINISHED}
    return result


__all__ = [
    "REFUSAL_KEY",
    "STATUS_MAP_SPECS",
    "UNMAPPED_KEY",
    "build_map",
    "status_map",
]
