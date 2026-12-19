"""Enrolment maps: builders for every id-map the specs declare.

Transform specs reference maps by name in two places (see spec.py):

- `fk_rewrites`: scalar value -> value (e.g. a legacy structure id
  becomes the generated revision id);
- `lookups`: key -> {field: value} (module tables that denormalize
  parent facts, e.g. component code/name/kind on payroll rules).

This module builds each declared map from its authoritative side:

- **static** value tables ruled in the pairing notes;
- **source** maps read from the legacy snapshot (identity links and
  parent rows whose UUIDs are preserved by the import);
- **destination** maps read from already-imported or enrolment-minted
  module rows. Builders only READ: minting the generated rows
  (pay-structure revisions, tax authorities, sourcing lines) is a
  separate enrolment action that must run before the specs that
  consume these maps. Until then the map is empty and dependent
  rows exception - loudly, in the receipt.

Rules: a key with two different values is a MapConflict, never a
silent pick. UUID keys/values are normalized to the 32-char hex form
module CHAR(32) ids use, so Postgres UUID objects and hex strings
meet in the middle (executor.py tries the same candidate forms).
Maps are keyed by globally-unique UUIDs, so they are tenant-extent
agnostic; the tenant extent still bounds which source rows import.
"""

from __future__ import annotations

import json
import posixpath
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer import (
    asset_register,
    claims,
    disposals,
    draft_first,
    journal_kinds,
    legacy_quotes,
    payslip_lines,
    project_tasks,
    status_maps,
    stock_history,
)
from erp_v2.importer.minting import (
    MAP_MINTS,
    VEHICLE_ASSET_SOURCE_PREFIX,
    MintContext,
    MintResult,
    asset_serials,
    run_mint_step,
)
from erp_v2.importer.payroll_formula import convert_rule
from erp_v2.importer.spec import TransformSpec
from erp_v2.importer.tax_accounts import (
    DEFERRAL_JOURNAL_SQL,
    GLOBAL_TAX_ACCOUNT_SQL,
    INVOICE_LINE_SQL,
    LEDGER_DEBIT_SQL,
    canonical,
    class_counts,
    classify_snapshot,
)
from erp_v2.importer.transforms import (
    ACCOUNT_CLASS_BY_LEGACY,
    TransformBuild,
    TransformParams,
    TransformParamsError,
    destination_chart,
    read_and_build,
    read_destination_chart,
)
from erp_v2.migration_ledger.common import canonical_sha


class MapConflict(ValueError):
    """One enrolment-map key produced two different values."""


def _norm(value: Any) -> Any:
    """UUID objects -> 32-char hex (the module id form); else unchanged."""

    return value.hex if isinstance(value, uuid.UUID) else value


def _put(mapping: dict[Any, Any], map_name: str, key: Any, value: Any) -> None:
    key = _norm(key)
    if key is None:
        return
    existing = mapping.get(key)
    if existing is not None and existing != value:
        raise MapConflict(f"enrolment map {map_name!r}: key {key!r} maps to both {existing!r} and {value!r}")
    mapping[key] = value


def _scalar(rows: Any, map_name: str) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key, value in rows:
        _put(mapping, map_name, key, _norm(value))
    return mapping


def _lookup(rows: Any, map_name: str, fields: Sequence[str]) -> dict[Any, dict[str, Any]]:
    mapping: dict[Any, dict[str, Any]] = {}
    for row in rows:
        entry = {field: _norm(row[field]) for field in fields}
        _put(mapping, map_name, row["key"], entry)
    return mapping


# --- static -----------------------------------------------------------------


def _attendance_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # e2 AttendanceStatus is lowercase; legacy HR enum is uppercase.
    # Closed literal mapping over both spellings.
    return {
        "PRESENT": "present",
        "ABSENT": "absent",
        "HALF_DAY": "half_day",
        "ON_LEAVE": "on_leave",
        "HOLIDAY": "holiday",
        "WEEKLY_OFF": "weekly_off",
        "present": "present",
        "absent": "absent",
        "half_day": "half_day",
        "on_leave": "on_leave",
        "holiday": "holiday",
        "weekly_off": "weekly_off",
    }


def _form_version_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # mod_forms CHECK: draft/published/archived; legacy enum is
    # uppercase. Closed literal mapping over both spellings.
    return {
        "DRAFT": "draft",
        "PUBLISHED": "published",
        "ARCHIVED": "archived",
        "draft": "draft",
        "published": "published",
        "archived": "archived",
    }


def _legacy_lowercase_status(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Closed token set: e2 HR enums are lowercase, legacy HR enums
    # are uppercase. Only tokens that are valid destination values
    # in the columns using this map are listed; anything else
    # (e.g. disciplinary MODERATE/CRITICAL, which e2 does not
    # model) exceptions by name.
    tokens = (
        "DRAFT",
        "SUBMITTED",
        "APPROVED",
        "REJECTED",
        "CANCELLED",
        "IN_PROGRESS",
        "COMPLETED",
        "OPEN",
        "CLOSED",
        "MINOR",
        "MAJOR",
        "GROSS",
        "FINALIZED",
    )
    mapping: dict[Any, Any] = {}
    for token in tokens:
        mapping[token] = token.lower()
        mapping[token.lower()] = token.lower()
    return mapping


def _applicant_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("applicant_status_by_legacy")


def _interview_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("interview_status_by_legacy")


def _offer_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("offer_status_by_legacy")


def _case_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("case_status_by_legacy")


def _case_severity_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("case_severity_by_legacy")


def _rfq_method_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("rfq_method_by_legacy")


def _evaluation_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("evaluation_status_by_legacy")


def _asset_disposal_method_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_disposal_method_by_legacy")


def _journal_kind_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map(journal_kinds.MAP_NAME)  # the counted build is in COUNTED_MAP_BUILDERS


def _bank_account_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("bank_account_status_by_legacy")


def _bank_statement_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("bank_statement_status_by_legacy")


def _outcome_action_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("outcome_action_status_by_legacy")


def _training_program_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("training_program_status_by_legacy")


def _fund_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("fund_status_by_legacy")


def _grievance_severity_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("grievance_severity_by_legacy")


def _plain_map(name: str) -> Any:
    def build(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
        return status_maps.status_map(name)

    return build


# closed lower-case maps with no row-level basis (review M9): one builder each, the map itself is the answer
PLAIN_TYPE_MAPS: Final = (
    "case_action_type_by_legacy",
    "separation_type_by_legacy",
    "qualification_type_by_legacy",
    "incident_type_by_legacy",
    "maintenance_type_by_legacy",
    "fund_type_by_legacy",
    "appropriation_type_by_legacy",
    "commitment_type_by_legacy",
    "checklist_template_type_by_legacy",
    "lease_classification_by_legacy",
)


def _requisition_urgency_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("requisition_urgency_by_legacy")


def _maintenance_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("maintenance_status_by_legacy")


def _attendance_request_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("attendance_request_status_by_legacy")


def _asset_state_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_state_by_legacy")


def _asset_event_state_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_event_state_by_legacy")


def _asset_event_type_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_event_type_by_legacy")


def _asset_assignment_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_assignment_status_by_legacy")


def _asset_condition_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("asset_condition_by_legacy")


def asset_register_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 asset: the serial number and tag it lands with, or a named refusal (asset register, no values).

    A blank code or name is refused by name; a serial or tag that two landing assets share is withheld from both and
    counted; the v1 value columns are counted as waiting for Finance's signed list (``asset_register.py``). Counts of
    assets only, never a figure, a serial or a name."""

    return asset_register.asset_basis(source)


def asset_assignment_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 asset assignment: the end date it lands with, or a named refusal (two active assignments for one asset,
    an active assignment with an end date). Closed assignments with no end date are counted."""

    return asset_register.assignment_basis(source)


def _asset_register_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return asset_register_basis(source)[0]


def _asset_assignment_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return asset_assignment_basis(source)[0]


def _project_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("project_status_by_legacy")


def _project_priority_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("project_priority_by_legacy")


def _task_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("task_status_by_legacy")


def _task_priority_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("task_priority_by_legacy")


def _milestone_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("milestone_status_by_legacy")


def project_task_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 task: the whole hours and the completion time it lands with, or a named refusal (importer fix 6).

    The tasks are judged as a whole (``project_tasks.judge_tasks``): a parent in another project, a parent that is not
    in the extract, a parent cycle, a parent that is itself refused, a task id that is also a milestone id, an unusable
    title or hour value are refused by name before anything lands. Fractional hours land as their whole part and are
    counted, with the end dates that are not a completion time (counts of tasks, never values)."""

    mapping, counts = project_tasks.basis(source)
    return {key: dict(entry) for key, entry in mapping.items()}, counts


def _project_task_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return project_task_basis(source)[0]


def stock_movement_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 stock movement: the change, cost, value and running figures it lands with, or a named refusal (importer
    fix 7, design c0-asset-stock-design 2.2).

    The histories are judged as a whole (``stock_history.build_plan``): every movement lands unless v1's on-hand for its
    history is negative, a count or a movement changes nothing, or a field is unusable. The counted conditions
    (counts landing as a computed change, supplier returns that lower stock, costs estimated or capped) are counts of
    movements, never values."""

    mapping, counts, _plan = stock_history.basis(source)
    return {key: dict(entry) for key, entry in mapping.items()}, counts


def _stock_movement_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return stock_movement_basis(source)[0]


REASON_COMMENT_DELETED: Final = "comment_deleted_in_v1"


def ticket_comment_basis(source: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Per v1 ticket comment: whether it lands (and its visibility flag), or a named refusal (importer small fixes 7).

    v1 deletes a ticket comment by setting ``is_active`` to false (the column is NOT NULL, default true; the row stays).
    A comment deleted in v1 must not reappear in v2: it is refused by name, ``comment_deleted_in_v1``, and counted
    through the census and the gate like every refusal. A NULL (impossible in v1) is read as not deleted. Only the two
    flags are read: no comment text reaches this map, a reason or a count."""

    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(sa.text("SELECT comment_id, is_internal, is_active FROM ticket_comment")).mappings()
    for row in rows:
        if row["is_active"] is not None and not row["is_active"]:
            entry: dict[str, Any] = {"_refusal": REASON_COMMENT_DELETED}
        else:
            entry = {"is_internal": bool(row["is_internal"])}
        _put(mapping, "ticket_comment_basis", row["comment_id"], entry)
    return mapping


def _ticket_comment_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return ticket_comment_basis(source)


def _claim_status_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return claims.claim_status_basis(source)[0]


def _claim_landed(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return claims.claim_landed(source)


def _claim_action_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return claims.claim_action_basis(source)


def _draft_first_basis(family: draft_first.Family) -> Any:
    return lambda source, dest: draft_first.basis(source, family)


def _draft_first_landed(family: draft_first.Family) -> Any:
    return lambda source, dest: draft_first.landed(source, family)


def _asset_disposal_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return disposals.basis(source)


def _customer_status_by_active_flag(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("customer_status_by_active_flag")


def _active_retired_status_by_active_flag(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("active_retired_status_by_active_flag")


def _pay_catalogue_status_by_active_flag(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("pay_catalogue_status_by_active_flag")


REASON_QUALIFICATION_DELETED: Final = "qualification_deleted_in_v1"
REASON_INCIDENT_DELETED: Final = "incident_deleted_in_v1"


def _soft_deleted_basis(
    source: sa.Connection, *, map_name: str, table: str, key: str, carry: str, reason: str
) -> dict[Any, dict[str, Any]]:
    """Per v1 row of a table that deletes by setting ``is_active`` false: the row's ``carry`` value, or a named refusal.

    ``carry`` is a column the v2 pairing reads through this map (a lookup) so that the refusal can act on the row; its
    value passes through unchanged (a NULL stays NULL). A NULL ``is_active`` (impossible in v1: NOT NULL) is read as not
    deleted. The names are fixed code literals, never input. No other column is read, so no text reaches the map."""

    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(sa.text(f"SELECT {key} AS k, {carry} AS c, is_active AS a FROM {table}")).mappings()  # noqa: S608
    for row in rows:
        entry = {"_refusal": reason} if row["a"] is not None and not row["a"] else {carry: row["c"]}
        _put(mapping, map_name, row["k"], entry)
    return mapping


def _qualification_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Qualifications HR deleted in v1 (``is_active`` false) are refused by name, ``qualification_deleted_in_v1``."""

    return _soft_deleted_basis(
        source,
        map_name="qualification_basis",
        table="employee_qualification",
        key="qualification_id",
        carry="is_verified",
        reason=REASON_QUALIFICATION_DELETED,
    )


def _vehicle_incident_basis(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Vehicle incidents deleted in v1 (``is_active`` false) are refused by name, ``incident_deleted_in_v1``."""

    return _soft_deleted_basis(
        source,
        map_name="vehicle_incident_basis",
        table="vehicle_incident",
        key="incident_id",
        carry="severity",
        reason=REASON_INCIDENT_DELETED,
    )


def _ticket_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("ticket_status_by_legacy")


def _ticket_priority_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("ticket_priority_by_legacy")


def _item_costing_method_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("item_costing_method_by_legacy")


def _valuation_costing_method_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("valuation_costing_method_by_legacy")


def _serial_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("serial_status_by_legacy")


def _form_field_type_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("form_field_type_by_legacy")


def _form_answer_field_type_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("form_answer_field_type_by_legacy")


def _form_submission_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    return status_maps.status_map("form_submission_status_by_legacy")


def _interview_round(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """v2 ``round`` is an integer; v1's is an enum label (kept as residue, not used: a stage's enum position would
    record a first interview as "round 5"). The round is the 1-based sequence of the applicant's interviews by
    (scheduled_from, interview_id); every v1 interview is numbered, whatever its status."""

    mapping: dict[Any, dict[str, Any]] = {}
    for interview_id, number in source.execute(
        sa.text(
            "SELECT interview_id, ROW_NUMBER() OVER (PARTITION BY applicant_id ORDER BY scheduled_from, interview_id) "
            "FROM interview"
        )
    ):
        _put(mapping, "interview_round", interview_id, {"round": int(number)})
    return mapping


PAYROLL_RUN_NOT_POSTED: Final = "payroll_run_status_not_posted"


def _payroll_run_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Closed total map (design c0-payslip-lines section 4): only POSTED (locked with slips and GL evidence, which is
    # the module's finalized) and FINALIZED runs migrate. DRAFT, APPROVED, CANCELLED and every other v1 status
    # (PENDING, SLIPS_CREATED, SUBMITTED, NULL, an unknown label) are named refusals, never a guess: a run that v1 never
    # finished must not land beside lines, where only empty account references would stand between it and a posting.
    return status_maps.build_map(
        PAYROLL_RUN_NOT_POSTED,
        {"POSTED": "finalized", "FINALIZED": "finalized", "finalized": "finalized"},
    )


def _account_class_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Module CHECK uses singular IFRS classes; legacy GL categories
    # are plural. Literal closed mapping (live values verified on
    # the production snapshot at Gate 4). The table lives in transforms.py
    # so the legacy-chart projection of the fallback check uses the same one.
    return dict(ACCOUNT_CLASS_BY_LEGACY)


@dataclass(frozen=True)
class AccountPostingReading:
    """What the legacy chart says about posting (T-ACCOUNT-NONPOSTING). Source-only, read once per call."""

    values: dict[Any, dict[str, Any]]  # account id -> {"posting_allowed": bool}; guarded/NULL accounts have no entry
    normalised: tuple[tuple[str, str], ...]  # (account_code, legacy kind): allowed in v1, land with posting off
    withheld: tuple[tuple[str, str], ...]  # same change but with legacy ledger lines: no entry, a named exception


def read_account_posting(source: sa.Connection) -> AccountPostingReading:
    """``posting_allowed`` = legacy ``is_posting_allowed`` AND ``account_type`` = POSTING (the module CHECK
    ``kind = 'POSTING' OR posting_allowed = false``). An account whose value would CHANGE (allowed, not POSTING) and
    that any legacy journal or posted ledger line references gets NO entry: it becomes a named row exception and is
    never silently re-classed with ledger evidence on it. A NULL ``is_posting_allowed`` also gets no entry."""

    referenced: set[Any] = set()
    for table in ("posted_ledger_line", "journal_entry_line"):
        for (account_id,) in source.execute(sa.text(f"SELECT DISTINCT account_id FROM {table}")):  # noqa: S608
            referenced.add(_norm(account_id))
    values: dict[Any, dict[str, Any]] = {}
    normalised: list[tuple[str, str]] = []
    withheld: list[tuple[str, str]] = []
    rows = source.execute(
        sa.text("SELECT account_id, account_code, account_type, is_posting_allowed FROM account")
    ).mappings()
    for row in rows:
        key = _norm(row["account_id"])
        if key is None or row["is_posting_allowed"] is None:
            continue
        kind = str(row["account_type"])
        legacy_allowed = bool(row["is_posting_allowed"])
        changed = legacy_allowed and kind != "POSTING"
        if changed and key in referenced:
            withheld.append((str(row["account_code"]), kind))
            continue
        _put(values, "account_posting_allowed", key, {"posting_allowed": legacy_allowed and kind == "POSTING"})
        if changed:
            normalised.append((str(row["account_code"]), kind))
    return AccountPostingReading(values, tuple(sorted(normalised)), tuple(sorted(withheld)))


def _account_posting_allowed(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return read_account_posting(source).values


def account_posting_receipt(reading: AccountPostingReading) -> dict[str, Any]:
    """Receipt section ``account_posting_normalised``: counts and chart codes only (no names, no amounts). Evidence
    for the opening plan; NOT part of exceptions_sha256 (these rows land)."""

    by_kind: dict[str, int] = {}
    for _code, kind in reading.normalised:
        by_kind[kind] = by_kind.get(kind, 0) + 1
    body: dict[str, Any] = {
        "rule": "T-ACCOUNT-NONPOSTING",
        "count": len(reading.normalised),
        "by_kind": dict(sorted(by_kind.items())),
        "account_codes": sorted(code for code, _kind in reading.normalised),
        "withheld_with_ledger_lines": sorted(code for code, _kind in reading.withheld),
    }
    return {**body, "sha256": canonical_sha(body)}


def pay_component_kind_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """The v2 kind of every v1 component, decided by the COMPONENT (design 3.1, finding H1).

    The employer pension is an employer cost (``employer_liability``): v1 types it DEDUCTION because it has only two
    types, but a v2 structure that used it as a deduction would really take it from pay. Every other component follows
    its v1 type; a type nobody ruled is a named refusal. The count (never a value) is a gate family."""

    mapping: dict[Any, dict[str, Any]] = {}
    reclassified = 0
    for component_id, code, component_type in source.execute(
        sa.text("SELECT component_id, component_code, component_type FROM salary_component")
    ):
        kind = payslip_lines.component_kind(code, component_type)
        if kind is None:
            _put(mapping, "pay_component_kind", component_id, {"_refusal": payslip_lines.REASON_COMPONENT_TYPE})
            continue
        _put(mapping, "pay_component_kind", component_id, {"kind": kind})
        reclassified += kind != payslip_lines.type_kind(component_type)
    return mapping, {payslip_lines.COUNT_EMPLOYER_COST: reclassified}


def _pay_component_kind(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return pay_component_kind_basis(source)[0]


def _workflow_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Module CHECK: pending/running/succeeded/failed/cancelled.
    # Legacy automation executions record SUCCESS/FAILED.
    return {
        "SUCCESS": "succeeded",
        "FAILED": "failed",
        "PENDING": "pending",
        "RUNNING": "running",
        "CANCELLED": "cancelled",
        "pending": "pending",
        "running": "running",
        "succeeded": "succeeded",
        "failed": "failed",
        "cancelled": "cancelled",
    }


def _bank_direction_by_type(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Module check constraint: direction IN ('credit','debit'). Only the
    # literal legacy spellings are ruled; anything else exceptions.
    return {"CREDIT": "credit", "DEBIT": "debit", "credit": "credit", "debit": "debit"}


# --- source (legacy snapshot) -----------------------------------------------


def _employee_party(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Legacy employee.person_id IS the kernel Party UUID (preserved).
    rows = source.execute(sa.text("SELECT employee_id, person_id FROM employee"))
    return _scalar(rows, "employee_party")


# v1 `party_projection` limits (MAX_PERSON_NAME_LENGTH, MAX_DISPLAY_NAME_LENGTH): the rule is repeated here, not
# imported, because the importer reads a snapshot and never the v1 code.
_PERSON_NAME_MAX: Final = 100
_PERSON_DISPLAY_MAX: Final = 200


def _person_party(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """The party catalogue row of each v1 person, by v1's own projection rule (design M4).

    ``display_name`` is the explicit name, else first + last; the name parts are trimmed. A person with no name or a
    name over the kernel limits cannot be represented truthfully: a named refusal, never a truncation."""

    mapping: dict[Any, dict[str, Any]] = {}
    for person_id, first, last, display in source.execute(
        sa.text("SELECT id, first_name, last_name, display_name FROM people")
    ):
        first_name, last_name = (first or "").strip(), (last or "").strip()
        shown = (display or "").strip() or f"{first_name} {last_name}".strip()
        if (
            not shown
            or len(shown) > _PERSON_DISPLAY_MAX
            or len(first_name) > _PERSON_NAME_MAX
            or len(last_name) > _PERSON_NAME_MAX
        ):
            _put(mapping, "person_party", person_id, {"_refusal": "person_party_projection_refused"})
            continue
        _put(
            mapping,
            "person_party",
            person_id,
            {"display_name": shown, "first_name": first_name, "last_name": last_name},
        )
    return mapping


def _user_party(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Legacy user_credentials.id is the user UUID created_by columns
    # reference; person_id is the kernel Party UUID (preserved).
    rows = source.execute(sa.text("SELECT id, person_id FROM user_credentials"))
    return _scalar(rows, "user_party")


def _supplier(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    rows = source.execute(
        sa.text("SELECT supplier_id AS key, COALESCE(NULLIF(legal_name, ''), trading_name) AS name FROM supplier")
    ).mappings()
    return _lookup(rows, "supplier", ("name",))


def _project_template_task(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    rows = source.execute(
        sa.text("SELECT template_task_id AS key, template_id AS template_id FROM project_template_task")
    ).mappings()
    return _lookup(rows, "project_template_task", ("template_id",))


def _bid_submission(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    # UUIDs are preserved, so the legacy rfq_id IS the module event id.
    rows = source.execute(sa.text("SELECT response_id AS key, rfq_id AS event_id FROM quotation_response")).mappings()
    return _lookup(rows, "bid_submission", ("event_id",))


# --- destination (imported / enrolment-minted module rows) -----------------


def _structure_revision(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Enrolment mints one published v1 revision per structure; the
    # import binds to v1 by ruling (later versions are post-flip facts).
    rows = dest.execute(sa.text("SELECT structure_id, id FROM mod_payroll.pay_structure_revisions WHERE version = 1"))
    return _scalar(rows, "structure_revision")


def _tax_authority_by_level(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Enrolment mints one authority per legacy jurisdiction level with
    # authority_level_code carrying the legacy level value.
    rows = dest.execute(sa.text("SELECT authority_level_code, id FROM mod_tax.tax_authorities"))
    return _scalar(rows, "tax_authority_by_level")


def _sourcing_line_by_requisition_line(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    rows = dest.execute(
        sa.text(
            "SELECT source_requisition_line_id, id FROM mod_procurement.sourcing_event_lines "
            "WHERE source_requisition_line_id IS NOT NULL"
        )
    )
    return _scalar(rows, "sourcing_line_by_requisition_line")


def _bank_institution_by_account(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Legacy accounts reference institutions by free bank_code
    # (CBN sort code for traditional banks, placeholder text for
    # fintechs) plus bank_name. Resolve per account: exact code
    # match first, then case-folded name match (the mint step
    # enrols unmatched names before this map builds).
    by_code: dict[str, Any] = {}
    by_name: dict[str, Any] = {}
    for code, name, inst_id in dest.execute(sa.text("SELECT code, name, id FROM mod_banking.bank_institutions")):
        by_code[str(code)] = _norm(inst_id)
        by_name[str(name).casefold()] = _norm(inst_id)
    mapping: dict[Any, Any] = {}
    rows = source.execute(sa.text("SELECT bank_account_id, bank_name, bank_code FROM bank_accounts")).mappings()
    for row in rows:
        code = str(row["bank_code"] or "").strip()
        name = str(row["bank_name"] or "").strip()
        inst_id = by_code.get(code) if code else None
        if inst_id is None and name:
            inst_id = by_name.get(name.casefold())
        if inst_id is not None:
            _put(mapping, "bank_institution_by_account", row["bank_account_id"], inst_id)
    return mapping


def _journal_line(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    # Ledger -> entry-line identity (UUIDs preserved), plus
    # phantom resolution: some legacy postings (payroll JE0001/
    # JE0002; 9 rows in production data) wrote ledger rows whose
    # journal_line_id never existed as an entry line, so the FK
    # guard dropped the ledger evidence and the journals could
    # not post. A phantom resolves ONLY to the unique entry line
    # in the same journal with the same account and amounts;
    # ambiguous or unmatched phantoms stay unmapped and the
    # executor names them as exceptions.
    mapping: dict[Any, Any] = {}
    by_fact: dict[tuple[Any, ...], list[Any]] = {}
    lines = source.execute(
        sa.text("SELECT line_id, journal_entry_id, account_id, debit_amount, credit_amount FROM journal_entry_line")
    ).mappings()
    for row in lines:
        line_id = _norm(row["line_id"])
        _put(mapping, "journal_line", line_id, line_id)
        fact = (
            _norm(row["journal_entry_id"]),
            _norm(row["account_id"]),
            row["debit_amount"],
            row["credit_amount"],
        )
        by_fact.setdefault(fact, []).append(line_id)
    candidates: dict[Any, set[Any]] = {}
    ledger_refs = source.execute(
        sa.text(
            "SELECT journal_line_id, journal_entry_id, account_id, debit_amount, credit_amount FROM posted_ledger_line"
        )
    ).mappings()
    for row in ledger_refs:
        ref = _norm(row["journal_line_id"])
        if ref is None or ref in mapping:
            continue
        fact = (
            _norm(row["journal_entry_id"]),
            _norm(row["account_id"]),
            row["debit_amount"],
            row["credit_amount"],
        )
        candidates.setdefault(ref, set()).update(by_fact.get(fact, ()))
    for ref, found in candidates.items():
        if len(found) == 1:
            _put(mapping, "journal_line", ref, next(iter(found)))
    return mapping


def _journal_number_by_entry(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    # Posted ledger lines denormalize the entry's journal number.
    # The ledger's own journal_reference is free text (NULL on 16k
    # rows, up to 100 chars - not the number); the entry row is the
    # authority. Dest-side read: entries already imported.
    rows = dest.execute(
        sa.text("SELECT id AS key, number AS journal_number FROM mod_accounting.journal_entries")
    ).mappings()
    return _lookup(rows, "journal_number_by_entry", ("journal_number",))


def _inventory_item(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    rows = dest.execute(sa.text("SELECT id AS key, base_uom AS base_uom FROM mod_inventory.items")).mappings()
    return _lookup(rows, "inventory_item", ("base_uom",))


def _pay_component(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    # code/name/kind from the IMPORTED components (module vocabulary
    # wins); prorates from the legacy depends_on_payment_days flag,
    # which the module stores on rules, not on components.
    prorates = {
        _norm(key): bool(flag)
        for key, flag in source.execute(sa.text("SELECT component_id, depends_on_payment_days FROM salary_component"))
    }
    mapping: dict[Any, dict[str, Any]] = {}
    rows = dest.execute(
        sa.text("SELECT id, component_code AS code, name, kind FROM mod_payroll.pay_components")
    ).mappings()
    for row in rows:
        key = _norm(row["id"])
        if key not in prorates:
            raise MapConflict(
                f"enrolment map 'pay_component': imported component {key!r} has no legacy prorates source"
            )
        _put(
            mapping,
            "pay_component",
            key,
            {"code": row["code"], "name": row["name"], "kind": row["kind"], "prorates": prorates[key]},
        )
    return mapping


# --- enrolment computations (derived values, never copied columns) --------


def _known_abbrs(source: sa.Connection) -> set[str]:
    return {str(r[0]) for r in source.execute(sa.text("SELECT abbr FROM salary_component WHERE abbr IS NOT NULL"))}


def _convert_row(row: Mapping[str, Any], abbrs: set[str]):
    return convert_rule(
        amount=row["amount"],
        amount_based_on_formula=row["amount_based_on_formula"],
        formula=row["formula"],
        condition=row["condition"],
        known_abbrs=abbrs,
    )


def _statutory_components(source: sa.Connection) -> dict[Any, bool]:
    """component id -> whether v1 computes its amount in code (tax bands, statutory rates): design F-3."""

    return {
        _norm(component_id): payslip_lines.is_statutory_component(code, is_statutory)
        for component_id, code, is_statutory in source.execute(
            sa.text("SELECT component_id, component_code, is_statutory FROM salary_component")
        )
    }


def _payroll_rule_conversion(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Per legacy rule row: typed method, rate, and fixed amount (fixed only).

    A rule of a STATUTORY component (PAYE, PENSION, NHF, employer pension) is a named refusal whatever its formula
    says: v1 ignores that row and computes the amount in code (PAYE from tax bands), so a v2 rule built from it would
    state a rate or a fixed amount v1 never used (design F-3: PAYE would read as fixed, at 0.00). Other
    unconvertible formulas produce NO entry - the executor then exception-queues the rule for a human ruling (see
    payroll_formula).
    """

    abbrs = _known_abbrs(source)
    statutory = _statutory_components(source)
    mapping: dict[Any, dict[str, Any]] = {}
    for table, pk in (("salary_structure_earning", "earning_id"), ("salary_structure_deduction", "deduction_id")):
        rows = source.execute(
            sa.text(
                f"SELECT {pk} AS key, component_id, amount, amount_based_on_formula, formula, condition "  # noqa: S608
                f"FROM {table}"
            )
        ).mappings()
        for row in rows:
            if statutory.get(_norm(row["component_id"])):
                _put(mapping, "payroll_rule_conversion", row["key"], {"_refusal": payslip_lines.REASON_STATUTORY_RULE})
                continue
            conversion = _convert_row(row, abbrs)
            if conversion is None:
                continue
            _put(
                mapping,
                "payroll_rule_conversion",
                row["key"],
                {
                    "calculation_method": conversion.method,
                    "rate": conversion.rate,
                    "fixed_amount": row["amount"] if conversion.method == "fixed" else None,
                },
            )
    return mapping


def payslip_line_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """Per v1 payslip line: the method ``input`` (an amount supplied from outside, never computed), or a named refusal.

    The payslip is judged as a whole (``payslip_lines.judge``): a payslip that is not POSTED or PAID, or sits in a run
    that is not POSTED, or whose lines do not add up to its recorded totals, has ALL its lines refused by name, and its
    totals still land as v1 recorded them (design 3.2). Nothing is adjusted. The counts (payslips, never values) are
    gate families: the nets v1 rounded, the payslips whose lines a check refused (the payslip itself may still be
    refused later for another reason, for example an employee that was not imported), those among them that held an
    employer line, and payslips with no line at all.
    """

    mapping: dict[Any, dict[str, Any]] = {}
    counts = {
        payslip_lines.COUNT_NET_ROUNDED: 0,
        payslip_lines.COUNT_TOTALS_KEPT: 0,
        payslip_lines.COUNT_EMPLOYER_DROPPED: 0,
        payslip_lines.COUNT_NO_LINES: 0,
    }
    for slip in payslip_lines.read_slips(source):
        reason = payslip_lines.slip_refusal(slip)
        verdict = payslip_lines.Verdict(None)
        if reason is None:
            verdict = payslip_lines.judge(slip)
            reason = verdict.reason
            if not slip.lines:
                counts[payslip_lines.COUNT_NO_LINES] += 1
            elif reason is not None:
                counts[payslip_lines.COUNT_TOTALS_KEPT] += 1
                # the payslip then lands with an employer cost of 0 although v1 held one: counted, never silent
                if any(line.kind == "employer_liability" for line in slip.lines):
                    counts[payslip_lines.COUNT_EMPLOYER_DROPPED] += 1
            elif verdict.net_rounded:
                counts[payslip_lines.COUNT_NET_ROUNDED] += 1
        for line in slip.lines:
            entry = {"_refusal": reason} if reason else {"calculation_method": payslip_lines.LINE_METHOD}
            _put(mapping, "payslip_line", line.line_id, entry)
    return mapping, counts


def _payslip_line(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return payslip_line_basis(source)[0]


def _payroll_calculation(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Per legacy slip: assignment, proration factor, employer liability.

    A payslip that is not POSTED or PAID, or whose run is not POSTED, is a named refusal. The assignment is the one
    assignment of that employee on the slip's structure that OVERLAPS the slip period (design 3.1: a mid-month starter
    is assigned inside the period, and v2's own payroll looks at the period end); none, or more than one, gives no entry
    and the slip is a named exception at execution. The employer liability is the sum of the slip's employer lines when
    its lines land (else 0): the totals of a slip and its lines then always agree.
    """

    revision_structure = {
        _norm(r[0]): _norm(r[1])
        for r in dest.execute(sa.text("SELECT id, structure_id FROM mod_payroll.pay_structure_revisions"))
    }
    assignments = list(
        dest.execute(
            sa.text(
                "SELECT id, employee_ref, revision_id, effective_from, effective_to "
                "FROM mod_payroll.employee_pay_assignments"
            )
        ).mappings()
    )
    mapping: dict[Any, dict[str, Any]] = {}
    for slip in payslip_lines.read_slips(source):
        slip_key = slip.slip_id
        refusal = payslip_lines.slip_refusal(slip)
        if refusal is not None:
            _put(mapping, "payroll_calculation", slip_key, {"_refusal": refusal})
            continue
        try:
            working = Decimal(str(slip.working_days))
            factor = Decimal(str(slip.payment_days)) / working if working else None
        except (InvalidOperation, TypeError, ValueError):
            factor = None
        if factor is None:
            continue
        candidates = [
            a
            for a in assignments
            if payslip_lines.same_id(a["employee_ref"], slip.employee_id)
            and payslip_lines.same_id(revision_structure.get(_norm(a["revision_id"])), slip.structure_id)
            and payslip_lines.overlaps(a["effective_from"], a["effective_to"], slip.start_date, slip.end_date)
        ]
        if len(candidates) != 1:
            continue
        _put(
            mapping,
            "payroll_calculation",
            slip_key,
            {
                "assignment_id": _norm(candidates[0]["id"]),
                "proration_factor": factor,
                "employer_liability_amount": payslip_lines.employer_cost(slip, payslip_lines.judge(slip)),
            },
        )
    return mapping


def _supplier_payment_schedule(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Single-instalment schedule JSON (module shape, sums to the total)."""

    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(sa.text("SELECT invoice_id AS key, due_date, total_amount FROM supplier_invoice")).mappings()
    for row in rows:
        if row["due_date"] is None or row["total_amount"] is None:
            continue
        schedule = [{"due_date": str(row["due_date"])[:10], "amount": format(Decimal(str(row["total_amount"])), "f")}]
        _put(mapping, "supplier_payment_schedule", row["key"], {"payment_schedule": json.dumps(schedule)})
    return mapping


def _supplier_line_dimensions(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """dimension_refs JSON: sorted [CODE, value] pairs (module shape).

    Codes COST_CENTER/PROJECT/SEGMENT are the declared enrolment
    dimension codes; the rehearsal dimension enrolment must define
    them (accounting_dimensions) for reporting to join up.
    """

    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(
        sa.text("SELECT line_id AS key, cost_center_id, project_id, segment_id FROM supplier_invoice_line")
    ).mappings()
    for row in rows:
        refs = sorted(
            [code, str(_norm(row[col]))]
            for code, col in (("COST_CENTER", "cost_center_id"), ("PROJECT", "project_id"), ("SEGMENT", "segment_id"))
            if row[col] is not None
        )
        _put(mapping, "supplier_line_dimensions", row["key"], {"dimension_refs": json.dumps(refs)})
    return mapping


def _build_supplier_line_tax_accounts(
    source: sa.Connection,
) -> tuple[dict[Any, dict[str, Any]], dict[str, Any]]:
    """tax_account_ref per supplier invoice line (two-regime rule, see tax_accounts.py).

    Legacy-posted invoices follow the posted ledger lines (A1 split, A2 folded, A3 other lands the
    folded form and is refused by the verifiers); unposted ones follow legacy's current posting
    rule (B1 split, B2 folded). Untaxed lines map to NULL. A referenced tax code or account row
    that is absent raises a named TaxAccountMappingError, never a guess. Also returns the per-class
    counts for the receipt.
    """

    rows = [dict(r) for r in source.execute(sa.text(INVOICE_LINE_SQL)).mappings()]
    ledger = [dict(r) for r in source.execute(sa.text(LEDGER_DEBIT_SQL)).mappings()]
    every_code = [dict(r) for r in source.execute(sa.text(GLOBAL_TAX_ACCOUNT_SQL)).mappings()]
    deferral = [dict(r) for r in source.execute(sa.text(DEFERRAL_JOURNAL_SQL)).mappings()]
    outcomes = classify_snapshot(rows, ledger, every_code, deferral)
    by_line = {canonical(line_id): line for outcome in outcomes.values() for line_id, line in outcome.lines.items()}
    mapping: dict[Any, dict[str, Any]] = {}
    for row in rows:
        _put(
            mapping,
            "supplier_line_tax_accounts",
            row["line_id"],
            {"tax_account_ref": by_line[canonical(row["line_id"])].ref},
        )
    return mapping, class_counts(outcomes.values())


def _supplier_line_tax_accounts(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return _build_supplier_line_tax_accounts(source)[0]


TRANSFORM_MAPS: Final = ("supplier_line_transforms", "supplier_invoice_transforms")


def _transform_map_needs_run_inputs(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Registered so the map names are known; the build needs the declared params, so it runs only through
    ``EnrolmentMaps`` (``transform_params``). Called directly it refuses."""

    raise TransformParamsError("fallback_expense_account_missing")


def _receipt_lines(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """lines_json in the module's canonical form (sorted-keys compact JSON
    of [{order_line_id, quantity_received}], dashed UUID spellings)."""

    grouped: dict[Any, list[dict[str, str]]] = {}
    rows = source.execute(
        sa.text(
            "SELECT receipt_id, po_line_id, quantity_received, line_number FROM goods_receipt_line ORDER BY line_number"
        )
    ).mappings()
    for row in rows:
        try:
            quantity = Decimal(str(row["quantity_received"]))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if quantity <= 0 or row["po_line_id"] is None:
            continue
        try:
            order_line = str(uuid.UUID(str(_norm(row["po_line_id"]))))
        except ValueError:
            order_line = str(row["po_line_id"])
        grouped.setdefault(_norm(row["receipt_id"]), []).append(
            {"order_line_id": order_line, "quantity_received": format(quantity.normalize(), "f")}
        )
    return {
        key: {"lines_json": json.dumps(lines, sort_keys=True, separators=(",", ":"))} for key, lines in grouped.items()
    }


def _approval_request_policy(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    workflows = {
        _norm(r[0]): r[1] for r in source.execute(sa.text("SELECT workflow_id, workflow_code FROM approval_workflow"))
    }
    mapping: dict[Any, dict[str, Any]] = {}
    for request_id, workflow_id in source.execute(sa.text("SELECT request_id, workflow_id FROM approval_request")):
        code = workflows.get(_norm(workflow_id))
        if code is None:
            continue
        # Policies enrol as v1 (approval_policies pairing constant).
        _put(mapping, "approval_request_policy", request_id, {"policy_code": code, "policy_version": 1})
    return mapping


def _expense_evaluation_batch(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(sa.text("SELECT DISTINCT claim_id FROM expense_limit_evaluation"))
    for (claim_id,) in rows:
        batch = uuid.uuid5(uuid.NAMESPACE_URL, f"erp-v2-enrolment:expense_evaluation_batch:{_norm(claim_id)}").hex
        _put(mapping, "expense_evaluation_batch", claim_id, {"batch_id": batch})
    return mapping


def _agreement_family(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """One deterministic family id per contract chain.

    Amendment links (contract_amendment_workflow.contract_id ->
    original_contract_id) union contracts; the family id is uuid5
    of the chain root (smallest id in the component, deterministic).
    """

    parent: dict[Any, Any] = {}

    def find(x: Any) -> Any:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    contracts = [_norm(r[0]) for r in source.execute(sa.text("SELECT contract_id FROM contract"))]
    for contract in contracts:
        find(contract)
    for contract_id, original_id in source.execute(
        sa.text(
            "SELECT contract_id, original_contract_id FROM contract_amendment_workflow "
            "WHERE original_contract_id IS NOT NULL"
        )
    ):
        ra, rb = find(_norm(contract_id)), find(_norm(original_id))
        if ra != rb:
            parent[max(ra, rb, key=str)] = min(ra, rb, key=str)
    mapping: dict[Any, dict[str, Any]] = {}
    for contract in contracts:
        family = uuid.uuid5(uuid.NAMESPACE_URL, f"erp-v2-enrolment:agreement_family:{find(contract)}").hex
        _put(mapping, "agreement_family", contract, {"family_id": family})
    return mapping


def _asset_kind(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    categories = {
        _norm(r[0]): r[1] for r in source.execute(sa.text("SELECT category_id, category_code FROM asset_category"))
    }
    mapping: dict[Any, dict[str, Any]] = {}
    for asset_id, category_id in source.execute(sa.text("SELECT asset_id, category_id FROM asset")):
        kind = categories.get(_norm(category_id))
        if kind:
            _put(mapping, "asset_kind", asset_id, {"kind": kind})
    return mapping


def _lot_status(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """LotStatus from balance evidence: quarantined > depleted > available."""

    totals: dict[Any, Decimal] = {}
    quarantined: set[Any] = set()
    for lot_id, quantity, is_quarantined in source.execute(
        sa.text("SELECT lot_id, quantity_on_hand, is_quarantined FROM inventory_lot_balance")
    ):
        key = _norm(lot_id)
        try:
            totals[key] = totals.get(key, Decimal(0)) + Decimal(str(quantity or 0))
        except InvalidOperation:
            continue
        if is_quarantined:
            quarantined.add(key)
    mapping: dict[Any, dict[str, Any]] = {}
    for (lot_id,) in source.execute(sa.text("SELECT lot_id FROM inventory_lot")):
        key = _norm(lot_id)
        if key in quarantined:
            status = "quarantined"
        elif totals.get(key, Decimal(0)) <= 0:
            status = "depleted"
        else:
            status = "available"
        _put(mapping, "lot_status", lot_id, {"status": status})
    return mapping


def _quote_lead(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    leads = {
        (_norm(r[0]), str(r[1]).replace("-", "")): _norm(r[2])
        for r in dest.execute(sa.text("SELECT tenant_id, subject_opaque_id, id FROM mod_sales.leads"))
    }
    mapping: dict[Any, dict[str, Any]] = {}
    for quote_id, tenant, customer_id in source.execute(
        sa.text("SELECT quote_id, organization_id, customer_id FROM quote")
    ):
        lead = leads.get((_norm(tenant), str(_norm(customer_id)).replace("-", "")))
        if lead is not None:
            _put(mapping, "quote_lead", quote_id, {"lead_id": lead})
    return mapping


def _quote_status_by_legacy(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Closed total map keyed on quote id: open status, or a named ``_refusal`` (importer/legacy_quotes.py)."""

    mapping: dict[Any, dict[str, Any]] = {}
    for quote_id, status, invoice_id, so_id in source.execute(
        sa.text("SELECT quote_id, CAST(status AS TEXT), converted_to_invoice_id, converted_to_so_id FROM quote")
    ):
        _put(mapping, "quote_status_by_legacy", quote_id, legacy_quotes.classify(status, invoice_id, so_id))
    return mapping


def _quote_line_parent(source: sa.Connection, dest: sa.Connection) -> dict[Any, Any]:
    """quote_line.quote_id rewrite: the quote id for an open parent, else the parent's refusal named for lines."""

    mapping: dict[Any, Any] = {}
    for quote_id, status, invoice_id, so_id in source.execute(
        sa.text("SELECT quote_id, CAST(status AS TEXT), converted_to_invoice_id, converted_to_so_id FROM quote")
    ):
        verdict = legacy_quotes.classify(status, invoice_id, so_id)
        reason = verdict.get(legacy_quotes.REFUSAL_KEY)
        _put(
            mapping,
            "quote_line_parent",
            quote_id,
            quote_id if reason is None else {legacy_quotes.REFUSAL_KEY: legacy_quotes.line_reason(reason)},
        )
    return mapping


def _user_label(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    rows = source.execute(sa.text("SELECT id AS key, username AS label FROM user_credentials")).mappings()
    return _lookup(rows, "user_label", ("label",))


def _document_library(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    # The enrolment HR library (minting default code "hr").
    rows = dest.execute(
        sa.text("SELECT tenant_id AS key, id AS library_id FROM mod_documents.document_libraries WHERE code = 'hr'")
    ).mappings()
    return _lookup(rows, "document_library", ("library_id",))


def _document_type(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(sa.text("SELECT document_id AS key, category, file_path FROM hr_document")).mappings()
    for row in rows:
        type_code = re.sub(r"[^a-z0-9]+", "-", str(row["category"] or "").lower()).strip("-")[:80].rstrip("-")
        folder = posixpath.dirname(str(row["file_path"] or ""))
        if not type_code or not folder:
            continue
        _put(mapping, "document_type", row["key"], {"type_code": type_code, "folder_path": folder})
    return mapping


def _bid_scores(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """scores_json + selected_total_score from legacy per-criterion scores.

    Module canonical shape: [{bid_id, scores: {code: str},
    weighted_total: str, comments}]. Criterion codes slugify from
    legacy criterion_name (declared); weighted_total sums the
    legacy weighted_score column per response.
    """

    selected = {
        _norm(r[0]): _norm(r[1])
        for r in source.execute(sa.text("SELECT evaluation_id, recommended_response_id FROM bid_evaluation"))
    }
    grouped: dict[Any, dict[Any, dict[str, Any]]] = {}
    rows = source.execute(
        sa.text(
            "SELECT evaluation_id, response_id, criterion_name, score, weighted_score, comments "
            "FROM bid_evaluation_score"
        )
    ).mappings()
    for row in rows:
        per_bid = grouped.setdefault(_norm(row["evaluation_id"]), {})
        entry = per_bid.setdefault(_norm(row["response_id"]), {"scores": {}, "weighted": Decimal(0), "comments": []})
        code = re.sub(r"[^a-z0-9]+", "-", str(row["criterion_name"] or "").lower()).strip("-")
        if code:
            entry["scores"][code] = str(row["score"])
        try:
            entry["weighted"] += Decimal(str(row["weighted_score"] or 0))
        except InvalidOperation:
            pass
        if row["comments"]:
            entry["comments"].append(str(row["comments"]))
    mapping: dict[Any, dict[str, Any]] = {}
    for evaluation_id, per_bid in grouped.items():
        documents = []
        selected_total: Decimal | None = None
        for bid_id, entry in sorted(per_bid.items(), key=lambda kv: str(kv[0])):
            total = entry["weighted"]
            documents.append(
                {
                    "bid_id": bid_id,
                    "scores": dict(sorted(entry["scores"].items())),
                    "weighted_total": format(total.normalize(), "f"),
                    "comments": "; ".join(entry["comments"]),
                }
            )
            if selected.get(evaluation_id) == bid_id:
                selected_total = total
        if selected_total is None:
            continue
        _put(
            mapping,
            "bid_scores",
            evaluation_id,
            {
                "scores_json": json.dumps(documents, sort_keys=True, separators=(",", ":")),
                "selected_total_score": selected_total,
            },
        )
    return mapping


def _quote_tax_rate(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Single-rate quotes only: every line's tax code at one rate.

    Module semantics: tax_total = taxable x tax_rate / 100, so the
    rate is a percent. Legacy tax_code.tax_rate is a fraction
    (0.075) in the census estate - converted x100. Mixed-rate or
    unrated quotes get no entry.
    """

    rates = {_norm(r[0]): r[1] for r in source.execute(sa.text("SELECT tax_code_id, tax_rate FROM tax_code"))}
    per_quote: dict[Any, set[Decimal]] = {}
    for quote_id, tax_code_id in source.execute(sa.text("SELECT quote_id, tax_code_id FROM quote_line")):
        rate = rates.get(_norm(tax_code_id))
        if rate is None:
            continue
        per_quote.setdefault(_norm(quote_id), set()).add(Decimal(str(rate)))
    mapping: dict[Any, dict[str, Any]] = {}
    for quote_id, found in per_quote.items():
        if len(found) == 1:
            _put(mapping, "quote_tax_rate", quote_id, {"tax_rate": next(iter(found)) * 100})
    return mapping


# Ruling M2: v1 never recorded a condition, so an asset without evidence is registered as Starter's own default
# (`AssetCreate.condition` is GOOD), and the 16 that v1 marks faulty as damaged. The counts go to the receipt.
ASSET_CONDITION_ASSUMED_GOOD: Final = "asset_condition_assumed_good"
ASSET_CONDITION_ASSUMED_DAMAGED: Final = "asset_condition_assumed_damaged"
ASSET_CONDITION_FROM_EVIDENCE: Final = "asset_condition_from_evidence"


def _asset_condition_evidence(source: sa.Connection) -> dict[Any, str]:
    """Latest assignment condition evidence (enum-exact values only), by asset key."""

    valid = {"new", "good", "fair", "poor", "damaged"}
    latest: dict[Any, tuple[str, str]] = {}
    rows = source.execute(
        sa.text(
            "SELECT asset_id, issued_on, returned_on, condition_on_issue, condition_on_return FROM asset_assignment"
        )
    ).mappings()
    for row in rows:
        for when, value in (
            (row["issued_on"], row["condition_on_issue"]),
            (row["returned_on"], row["condition_on_return"]),
        ):
            if when is None or value is None:
                continue
            normalized = str(value).strip().lower()
            if normalized not in valid:
                continue
            key = _norm(row["asset_id"])
            stamp = str(when)[:10]
            if key not in latest or stamp >= latest[key][0]:
                latest[key] = (stamp, normalized)
    return {key: value for key, (_stamp, value) in latest.items()}


def asset_condition_basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """The condition of every v1 asset and how many of them are evidence or assumption (ruling M2).

    Evidence first (the latest assignment condition). Without it: FAULTY is ``damaged`` and every other asset is
    ``good``. The counts are over source assets, whatever happens to the row later; they never carry a value."""

    evidence = _asset_condition_evidence(source)
    mapping: dict[Any, dict[str, Any]] = {}
    counts = {ASSET_CONDITION_FROM_EVIDENCE: 0, ASSET_CONDITION_ASSUMED_GOOD: 0, ASSET_CONDITION_ASSUMED_DAMAGED: 0}
    for asset_id, status in source.execute(sa.text("SELECT asset_id, status FROM asset")):
        key = _norm(asset_id)
        if key is None:
            continue
        if key in evidence:
            condition, counter = evidence[key], ASSET_CONDITION_FROM_EVIDENCE
        elif str(status).strip().upper() == "FAULTY":
            condition, counter = "damaged", ASSET_CONDITION_ASSUMED_DAMAGED
        else:
            condition, counter = "good", ASSET_CONDITION_ASSUMED_GOOD
        _put(mapping, "asset_condition", key, {"condition": condition})
        counts[counter] += 1
    return mapping, counts


def _asset_condition(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Evidence first, then the ruled assumption (see ``asset_condition_basis``)."""

    return asset_condition_basis(source)[0]


def _payment_intent_terms(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """payer/purpose/channel for legacy Paystack intents, derivable only.

    Evidence (legacy model): source_type in {INVOICE, EXPENSE_CLAIM,
    GENERAL}; only INVOICE maps exactly to a module PaymentPurpose.
    Payer derives for INBOUND intents (the paying customer's email);
    outbound payer is the organisation itself, which no legacy
    column names. Channel parses from the gateway response JSON.
    """

    mapping: dict[Any, dict[str, Any]] = {}
    rows = source.execute(
        sa.text("SELECT intent_id AS key, direction, email, source_type, gateway_response FROM payment_intent")
    ).mappings()
    for row in rows:
        entry: dict[str, Any] = {}
        if str(row["direction"] or "").upper().startswith("IN") and row["email"]:
            entry["payer_reference"] = str(row["email"])
        if str(row["source_type"] or "").upper() == "INVOICE":
            entry["purpose"] = "INVOICE_SETTLEMENT"
        gateway = row["gateway_response"]
        if isinstance(gateway, str):
            try:
                gateway = json.loads(gateway)
            except ValueError:
                gateway = None
        if isinstance(gateway, Mapping) and gateway.get("channel"):
            entry["channel"] = str(gateway["channel"])
        if entry:
            _put(mapping, "payment_intent_terms", row["key"], entry)
    return mapping


def _stored_file_map(dest: sa.Connection) -> dict[str, Any]:
    """storage_key -> stored file id (destination mod_files estate)."""

    by_key: dict[str, Any] = {}
    ambiguous: set[str] = set()
    for file_id, storage_key in dest.execute(sa.text("SELECT id, storage_key FROM mod_files.stored_files")):
        key = str(storage_key)
        if key in by_key and by_key[key] != _norm(file_id):
            ambiguous.add(key)
        by_key[key] = _norm(file_id)
    return {k: v for k, v in by_key.items() if k not in ambiguous}


def _file_by_path(source: sa.Connection, dest: sa.Connection, table: str, pk: str, map_name: str):
    stored = _stored_file_map(dest)
    mapping: dict[Any, dict[str, Any]] = {}
    for doc_id, file_path in source.execute(
        sa.text(f"SELECT {pk}, file_path FROM {table} WHERE file_path IS NOT NULL")  # noqa: S608
    ):
        file_id = stored.get(str(file_path))
        if file_id is not None:
            _put(mapping, map_name, doc_id, {"file_id": file_id})
    return mapping


def _case_document_file(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return _file_by_path(source, dest, "case_document", "document_id", "case_document_file")


def _vehicle_document_file(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    return _file_by_path(source, dest, "vehicle_document", "document_id", "vehicle_document_file")


def _vehicle_asset(source: sa.Connection, dest: sa.Connection) -> dict[Any, dict[str, Any]]:
    """Vehicle -> fixed-asset link: an exact VIN = serial_number match, else the register entry the ``vehicle_assets``
    mint made for that vehicle (ruling M3; its ``source_ref`` names the vehicle). Never fuzzy."""

    by_serial, ambiguous = asset_serials(dest)
    minted: dict[str, Any] = {}
    for asset_id, source_ref in dest.execute(
        sa.text("SELECT id, source_ref FROM mod_assets.assets WHERE source_ref LIKE :p"),
        {"p": f"{VEHICLE_ASSET_SOURCE_PREFIX}%"},
    ):
        minted[str(source_ref).removeprefix(VEHICLE_ASSET_SOURCE_PREFIX)] = _norm(asset_id)
    mapping: dict[Any, dict[str, Any]] = {}
    for vehicle_id, vin in source.execute(sa.text("SELECT vehicle_id, vin FROM vehicle")):
        key = str(vin).strip().upper() if vin is not None else ""
        asset_id = by_serial.get(key) if key and key not in ambiguous else None
        if asset_id is None:
            asset_id = minted.get(str(_norm(vehicle_id)))
        if asset_id is not None:
            _put(mapping, "vehicle_asset", vehicle_id, {"asset_id": asset_id})
    return mapping


MAP_BUILDERS: Final[Mapping[str, Any]] = {
    "agreement_family": _agreement_family,
    "approval_request_policy": _approval_request_policy,
    "asset_condition": _asset_condition,
    "asset_assignment_basis": _asset_assignment_basis,
    "asset_assignment_status_by_legacy": _asset_assignment_status_by_legacy,
    "asset_condition_by_legacy": _asset_condition_by_legacy,
    "asset_register_basis": _asset_register_basis,
    "asset_event_state_by_legacy": _asset_event_state_by_legacy,
    "asset_event_type_by_legacy": _asset_event_type_by_legacy,
    "asset_state_by_legacy": _asset_state_by_legacy,
    "asset_kind": _asset_kind,
    "bid_scores": _bid_scores,
    "account_class_by_legacy": _account_class_by_legacy,
    "account_posting_allowed": _account_posting_allowed,
    "applicant_status_by_legacy": _applicant_status_by_legacy,
    "attendance_request_status_by_legacy": _attendance_request_status_by_legacy,
    "attendance_status_by_legacy": _attendance_status_by_legacy,
    "case_severity_by_legacy": _case_severity_by_legacy,
    "case_status_by_legacy": _case_status_by_legacy,
    "interview_round": _interview_round,
    "interview_status_by_legacy": _interview_status_by_legacy,
    "item_costing_method_by_legacy": _item_costing_method_by_legacy,
    "valuation_costing_method_by_legacy": _valuation_costing_method_by_legacy,
    "serial_status_by_legacy": _serial_status_by_legacy,
    "form_field_type_by_legacy": _form_field_type_by_legacy,
    "form_answer_field_type_by_legacy": _form_answer_field_type_by_legacy,
    "form_submission_status_by_legacy": _form_submission_status_by_legacy,
    "milestone_status_by_legacy": _milestone_status_by_legacy,
    "project_priority_by_legacy": _project_priority_by_legacy,
    "project_status_by_legacy": _project_status_by_legacy,
    "project_task_basis": _project_task_basis,
    "stock_movement_basis": _stock_movement_basis,
    "task_priority_by_legacy": _task_priority_by_legacy,
    "task_status_by_legacy": _task_status_by_legacy,
    "ticket_comment_basis": _ticket_comment_basis,
    **{f.basis_map: _draft_first_basis(f) for f in draft_first.FAMILIES.values()},
    **{f.landed_map: _draft_first_landed(f) for f in draft_first.FAMILIES.values()},
    disposals.MAP_NAME: _asset_disposal_basis,
    claims.STATUS_MAP: _claim_status_basis,
    claims.LANDED_MAP: _claim_landed,
    claims.ACTION_MAP: _claim_action_basis,
    "qualification_basis": _qualification_basis,
    "vehicle_incident_basis": _vehicle_incident_basis,
    "customer_status_by_active_flag": _customer_status_by_active_flag,
    "active_retired_status_by_active_flag": _active_retired_status_by_active_flag,
    "pay_catalogue_status_by_active_flag": _pay_catalogue_status_by_active_flag,
    "ticket_priority_by_legacy": _ticket_priority_by_legacy,
    "ticket_status_by_legacy": _ticket_status_by_legacy,
    "maintenance_status_by_legacy": _maintenance_status_by_legacy,
    "offer_status_by_legacy": _offer_status_by_legacy,
    "rfq_method_by_legacy": _rfq_method_by_legacy,
    "evaluation_status_by_legacy": _evaluation_status_by_legacy,
    "asset_disposal_method_by_legacy": _asset_disposal_method_by_legacy,
    **{name: _plain_map(name) for name in PLAIN_TYPE_MAPS},
    "journal_kind_by_legacy": _journal_kind_by_legacy,
    "bank_account_status_by_legacy": _bank_account_status_by_legacy,
    "bank_statement_status_by_legacy": _bank_statement_status_by_legacy,
    "outcome_action_status_by_legacy": _outcome_action_status_by_legacy,
    "training_program_status_by_legacy": _training_program_status_by_legacy,
    "fund_status_by_legacy": _fund_status_by_legacy,
    "grievance_severity_by_legacy": _grievance_severity_by_legacy,
    "requisition_urgency_by_legacy": _requisition_urgency_by_legacy,
    "form_version_status_by_legacy": _form_version_status_by_legacy,
    "legacy_lowercase_status": _legacy_lowercase_status,
    "payroll_run_status_by_legacy": _payroll_run_status_by_legacy,
    "pay_component_kind": _pay_component_kind,
    "workflow_status_by_legacy": _workflow_status_by_legacy,
    "bank_direction_by_type": _bank_direction_by_type,
    "bank_institution_by_account": _bank_institution_by_account,
    "bid_submission": _bid_submission,
    "case_document_file": _case_document_file,
    "document_library": _document_library,
    "document_type": _document_type,
    "employee_party": _employee_party,
    "expense_evaluation_batch": _expense_evaluation_batch,
    "journal_line": _journal_line,
    "journal_number_by_entry": _journal_number_by_entry,
    "inventory_item": _inventory_item,
    "lot_status": _lot_status,
    "pay_component": _pay_component,
    "payroll_calculation": _payroll_calculation,
    "payslip_line": _payslip_line,
    "payment_intent_terms": _payment_intent_terms,
    "person_party": _person_party,
    "payroll_rule_conversion": _payroll_rule_conversion,
    "project_template_task": _project_template_task,
    "quote_lead": _quote_lead,
    "quote_line_parent": _quote_line_parent,
    "quote_status_by_legacy": _quote_status_by_legacy,
    "quote_tax_rate": _quote_tax_rate,
    "receipt_lines": _receipt_lines,
    "sourcing_line_by_requisition_line": _sourcing_line_by_requisition_line,
    "structure_revision": _structure_revision,
    "supplier": _supplier,
    "supplier_line_dimensions": _supplier_line_dimensions,
    "supplier_line_tax_accounts": _supplier_line_tax_accounts,
    "supplier_line_transforms": _transform_map_needs_run_inputs,
    "supplier_invoice_transforms": _transform_map_needs_run_inputs,
    "supplier_payment_schedule": _supplier_payment_schedule,
    "tax_authority_by_level": _tax_authority_by_level,
    "user_label": _user_label,
    "user_party": _user_party,
    "vehicle_asset": _vehicle_asset,
    "vehicle_document_file": _vehicle_document_file,
}


# Maps whose build also counts what the importer decided (never a value): the counts reach the receipt's assumptions,
# the census and the gate (``census.MAP_ASSUMPTION_TABLES`` names the tables each is about). ``asset_condition`` has its
# own branch in ``EnrolmentMaps.get``.
COUNTED_MAP_BUILDERS: Final[Mapping[str, Any]] = {
    "asset_assignment_basis": lambda source, dest: asset_assignment_basis(source),
    claims.STATUS_MAP: lambda source, dest: claims.claim_status_basis(source),
    journal_kinds.MAP_NAME: lambda source, dest: journal_kinds.basis(source),
    "asset_register_basis": lambda source, dest: asset_register_basis(source),
    "pay_component_kind": lambda source, dest: pay_component_kind_basis(source),
    "payslip_line": lambda source, dest: payslip_line_basis(source),
    "project_task_basis": lambda source, dest: project_task_basis(source),
    "stock_movement_basis": lambda source, dest: stock_movement_basis(source),
}


# Destination rows that must land before the first cached read of a map.
# Parents without an import spec are pre-existing/enrolment-owned, not blockers.
CHART_TABLES: Final = frozenset({"mod_accounting.accounts", "mod_accounting.account_categories"})
MAP_DESTINATION_DEPENDENCIES: Final[Mapping[str, frozenset[str]]] = {
    "inventory_item": frozenset({"mod_inventory.items"}),
    # The vehicle link reads the landed asset register (VIN = serial) and the vehicle_assets mint adds to it.
    "vehicle_asset": frozenset({"mod_assets.assets"}),
    # The B-3 transforms judge the fallback expense account against the chart the lines land on: chart first.
    "supplier_line_transforms": CHART_TABLES,
    "supplier_invoice_transforms": CHART_TABLES,
}


def required_maps(specs: Sequence[TransformSpec]) -> frozenset[str]:
    """Every map name the given specs declare (rewrites + lookups)."""

    names: set[str] = set()
    for spec in specs:
        if spec.source_row_refusal is not None:
            continue
        names.update(spec.fk_rewrites.values())
        names.update(map_name for map_name, _key, _field in spec.lookups.values())
    return frozenset(names)


def destination_dependencies(specs: Sequence[TransformSpec]) -> frozenset[str]:
    """Destination tables read by declared maps or soft-parent guards; source refusals consume none."""

    maps = frozenset(table for name in required_maps(specs) for table in MAP_DESTINATION_DEPENDENCIES.get(name, ()))
    # A soft parent (opaque reference with no foreign key) must land before its child is guarded against it.
    soft = frozenset(table for spec in specs if spec.source_row_refusal is None for table in spec.soft_parents.values())
    return maps | soft


def unbuilt_maps(specs: Sequence[TransformSpec]) -> frozenset[str]:
    """Declared maps with no builder - must stay empty (coverage test)."""

    return required_maps(specs) - MAP_BUILDERS.keys()


class EnrolmentMaps:
    """Lazy, cached access to enrolment maps over caller-owned connections.

    A destination-built map is read at first need, so spec order in
    the run (parents before consumers) is what makes it complete.
    The cache is per-instance: one instance per import run.

    With a `mint_context`, the GENERATED rows a map reads are
    minted (once, in the caller's destination transaction) just
    before that map first builds - see minting.py. Without one,
    maps read whatever enrolment already placed in the destination.
    """

    def __init__(
        self,
        source_connection: sa.Connection,
        destination_connection: sa.Connection,
        *,
        mint_context: MintContext | None = None,
        transform_params: TransformParams | None = None,
        transform_binding: Mapping[str, str] | None = None,
        project_legacy_chart: bool = False,
        dry_run: bool = False,
    ) -> None:
        self._project_legacy_chart = project_legacy_chart
        self._dry_run = dry_run
        self._trial: dict[str, Any] | None = None
        self._post_chart_validated = False
        self._transform_params = transform_params
        self._transform_binding = dict(transform_binding or {})
        self._transforms: TransformBuild | None = None
        self._source = source_connection
        self._dest = destination_connection
        self._mint_context = mint_context
        self._cache: dict[str, dict[Any, Any]] = {}
        self._mints: dict[str, MintResult] = {}
        self._assumptions: dict[str, dict[str, int]] = {}  # map name -> counted assumptions (receipt, census, gate)
        self._stock_plan: stock_history.StockPlan | None = None
        self._tax_account_classes: dict[str, Any] | None = None

    def tax_account_classes(self) -> dict[str, Any] | None:
        """Per-class counts (lines, invoices) of the tax-account map, once it has been built."""

        return self._tax_account_classes

    def transforms(self) -> TransformBuild:
        """The supplier-invoice transforms (B-3), built once from the legacy snapshot. Refuses, before any row is
        read, when the Finance-named fallback expense account was not declared (``TransformParamsError``)."""

        if self._transforms is None:
            if self._transform_params is None:
                raise TransformParamsError("fallback_expense_account_missing")
            self._transforms = read_and_build(
                self._source,
                self._transform_params,
                self._dest,
                self._transform_binding,
                project_legacy_chart=self._project_legacy_chart,
            )
        return self._transforms

    @property
    def projects_legacy_chart(self) -> bool:
        return self._project_legacy_chart

    def record_trial(self, trial: Mapping[str, Any]) -> None:
        """Dry run only: the trial landing of the chart judged the fallback on the real (rolled back) chart."""

        self._trial = dict(trial)

    def fallback_validation(self) -> dict[str, Any]:
        """Receipt evidence: what the fallback expense account was judged against, before any write and (when the
        pre-write judgement used the legacy chart projection) again on the real destination chart."""

        return {
            "pre_write": "legacy_projection" if self._project_legacy_chart else "destination",
            "post_chart": "destination"
            if self._post_chart_validated
            else ("trial_landing" if self._trial is not None else None),
            "trial": None if self._trial is None else dict(self._trial),
        }

    def _revalidate_fallback_on_landed_chart(self) -> None:
        """Once the chart specs have landed (same transaction), judge the fallback again, with the identical rules,
        on the REAL destination chart. Refuses (``TransformParamsError``) when it is not there or not usable."""

        # A dry run lands nothing: the chart is judged by the trial landing (cli), never here.
        if self._dry_run or self._post_chart_validated or not self._project_legacy_chart:
            return
        if self._transform_params is None:
            return
        self._transform_params.validate(destination_chart(read_destination_chart(self._dest)))
        self._post_chart_validated = True

    def transform_ledger(self):
        """The itemised ledger once built, else None (receipt evidence)."""

        return self._transforms.ledger if self._transforms is not None else None

    def mint(self, step: str) -> MintResult:
        """Run a mint step once (recorded even when refused)."""

        if step not in self._mints:
            if self._mint_context is None:
                raise KeyError(f"mint step {step!r} requires a MintContext")
            self._mints[step] = run_mint_step(step, self._source, self._dest, self._mint_context)
        return self._mints[step]

    def get(self, name: str) -> dict[Any, Any]:
        if name not in self._cache:
            builder = MAP_BUILDERS.get(name)
            if builder is None:
                raise KeyError(f"no enrolment builder for map {name!r}")
            if self._mint_context is not None and name in MAP_MINTS:
                self.mint(MAP_MINTS[name])
            if name in TRANSFORM_MAPS:
                build = self.transforms()
                self._revalidate_fallback_on_landed_chart()
                self._cache["supplier_line_transforms"] = build.line_map
                self._cache["supplier_invoice_transforms"] = build.header_map
                self._tax_account_classes = build.classes
            elif name == "supplier_line_tax_accounts":
                self._cache[name], self._tax_account_classes = _build_supplier_line_tax_accounts(self._source)
            elif name == "asset_condition":
                # Ruling M2: the condition is assumed where v1 has no evidence; the counts are the receipt's record.
                self._cache[name], self._assumptions[name] = asset_condition_basis(self._source)
            elif name == stock_history.MAP_NAME:
                # The plan is kept for the receipt (the affected histories) and the census (negative on-hand blocks).
                self._cache[name], self._assumptions[name], self._stock_plan = stock_history.basis(self._source)
            elif name in COUNTED_MAP_BUILDERS:
                self._cache[name], self._assumptions[name] = COUNTED_MAP_BUILDERS[name](self._source, self._dest)
            else:
                self._cache[name] = builder(self._source, self._dest)
                if name == "supplier_payment_schedule" and self._transform_params is not None:
                    self._align_schedule_with_transforms(self._cache[name])
        return self._cache[name]

    def _align_schedule_with_transforms(self, schedule: dict[Any, dict[str, Any]]) -> None:
        """The single-instalment schedule must sum to the LANDED total: where a transform changed the header total
        (T-ROUND-2DP, T-UNPOSTED-CORRECT WHT removal) the instalment is the transformed total, never the legacy one."""

        for key, total in self.transforms().header_map.items():
            entry = schedule.get(key)
            new_total = total.get("total_amount") if isinstance(total, dict) else None
            if entry is None or not isinstance(new_total, Decimal):
                continue
            rows = json.loads(entry["payment_schedule"])
            if rows and Decimal(rows[0]["amount"]) != new_total:
                rows[0]["amount"] = format(new_total, "f")
                entry["payment_schedule"] = json.dumps(rows)

    def for_spec(self, spec: TransformSpec) -> dict[str, dict[Any, Any]]:
        return {name: self.get(name) for name in sorted(required_maps((spec,)))}

    def summary(self) -> dict[str, int]:
        """Built map sizes, for the import receipt."""

        return {name: len(mapping) for name, mapping in sorted(self._cache.items())}

    def stock_plan(self) -> stock_history.StockPlan | None:
        """The stock histories' plan once the movement map has been built (receipt and census evidence), else None."""

        return self._stock_plan

    def assumptions(self) -> dict[str, dict[str, int]]:
        """Counted assumptions of the maps built so far (never values); the census and the gate list each one."""

        return {name: dict(counts) for name, counts in sorted(self._assumptions.items())}

    def mint_results(self) -> tuple[MintResult, ...]:
        return tuple(self._mints[name] for name in sorted(self._mints))


__all__ = [
    "CHART_TABLES",
    "COUNTED_MAP_BUILDERS",
    "MAP_BUILDERS",
    "MAP_DESTINATION_DEPENDENCIES",
    "AccountPostingReading",
    "EnrolmentMaps",
    "MapConflict",
    "account_posting_receipt",
    "asset_assignment_basis",
    "asset_register_basis",
    "destination_dependencies",
    "pay_component_kind_basis",
    "payslip_line_basis",
    "project_task_basis",
    "read_account_posting",
    "required_maps",
    "stock_movement_basis",
    "unbuilt_maps",
]
