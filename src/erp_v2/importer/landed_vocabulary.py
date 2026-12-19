"""The landed-value check (plan c0-remaining-migration-plan, section 2 F-1 "Control").

A Starter column with a closed vocabulary and no database check lets an unreadable word land as a success: the row
counts, the census balances, and the first project status change or stock receipt then fails. This check reads the
DESTINATION after the specs and mints, and names every column that holds a word the module's own code cannot read.

Vocabularies come from the installed (locked) module enums, never from a copy, so a pin move that changes a word is
seen here and in the tests. Only counts are reported: the number of rows holding an unreadable word and the number of
distinct such words, never the word itself. A column that cannot be checked (table not in the metadata, a column the
table lacks, query error) is named as unavailable; the census then cannot prove. A table the destination metadata does
not carry is therefore NOT skipped: if a module renames a table and only a pairing follows, the check must not silently
vanish. NULL is judged by the column's own NOT NULL, not here.

Also counted here: stock items costed ``standard_cost`` with no standard cost (``item_standard_cost_missing``). Starter
refuses to receive or issue such an item. It is a v1 data fault, so the items still land; the count becomes a gate
assumption that needs a ruling.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa

_PAYROLL_KINDS: Final = frozenset({"earning", "deduction", "employer_liability", "information"})
_PAYROLL_METHODS: Final = frozenset({"input", "fixed", "percentage"})


@dataclass(frozen=True)
class VocabularyColumn:
    destination_table: str  # schema-qualified, as the destination metadata keys it
    column: str
    owner: str  # the locked module version whose code reads the column
    allowed: frozenset[str]


def landed_vocabulary() -> tuple[VocabularyColumn, ...]:
    """Every destination column whose value the owning Starter module reads as a closed vocabulary (and that the
    importer lands, or may land once v1 holds rows)."""

    from dotmac_approvals.contracts import ApprovalState, DecisionAction
    from dotmac_assets.contracts import AssetCondition, AssetState, AssignmentStatus
    from dotmac_commercial_agreements.models import AgreementStatus
    from dotmac_forms.contracts import FieldType
    from dotmac_inventory.contracts import CostingMethod, LotStatus, MovementKind, ReservationStatus, SerialStatus
    from dotmac_projects.contracts import DependencyType, ProjectStatus, TaskStatus
    from dotmac_projects.contracts import Priority as ProjectPriority
    from dotmac_ticketing.lifecycle import Priority as TicketPriority
    from dotmac_ticketing.lifecycle import Status as TicketStatus

    def values(enum: Any) -> frozenset[str]:
        return frozenset(str(member.value) for member in enum)

    projects, tickets, inventory, forms = "dotmac-projects", "dotmac-ticketing", "dotmac-inventory", "dotmac-forms"
    approvals, agreements = "dotmac-approvals", "dotmac-commercial-agreements"
    assets = "dotmac-assets"
    payroll = "dotmac-payroll"
    return (
        # The asset register (importer fix 7): the state and condition of an asset and the status and conditions of an
        # assignment each land through a closed map; the module also has a database check on each, so this names an
        # unreadable word after a pin move, never instead of the check.
        VocabularyColumn("mod_assets.assets", "state", assets, values(AssetState)),
        VocabularyColumn("mod_assets.assets", "condition", assets, values(AssetCondition)),
        VocabularyColumn("mod_assets.asset_assignments", "status", assets, values(AssignmentStatus)),
        VocabularyColumn("mod_assets.asset_assignments", "condition_on_issue", assets, values(AssetCondition)),
        VocabularyColumn("mod_assets.asset_assignments", "condition_on_return", assets, values(AssetCondition)),
        VocabularyColumn("mod_projects.projects", "status", projects, values(ProjectStatus)),
        VocabularyColumn("mod_projects.projects", "priority", projects, values(ProjectPriority)),
        # Milestones (milestone_status_by_legacy, constant priority) and v1 tasks (task_status_by_legacy,
        # task_priority_by_legacy) land here, each through a closed map (importer fix 6).
        VocabularyColumn("mod_projects.project_tasks", "status", projects, values(TaskStatus)),
        VocabularyColumn("mod_projects.project_tasks", "priority", projects, values(ProjectPriority)),
        VocabularyColumn("mod_projects.project_template_tasks", "status", projects, values(TaskStatus)),
        VocabularyColumn("mod_projects.project_template_tasks", "priority", projects, values(ProjectPriority)),
        VocabularyColumn(
            "mod_projects.project_template_task_dependencies", "dependency_type", projects, values(DependencyType)
        ),
        VocabularyColumn("mod_tkt.tickets", "status", tickets, values(TicketStatus)),
        VocabularyColumn("mod_tkt.tickets", "priority", tickets, values(TicketPriority)),
        VocabularyColumn("mod_inventory.items", "costing_method", inventory, values(CostingMethod)),
        VocabularyColumn("mod_inventory.valuation_snapshots", "costing_method", inventory, values(CostingMethod)),
        VocabularyColumn("mod_inventory.serials", "status", inventory, values(SerialStatus)),
        VocabularyColumn("mod_inventory.lots", "status", inventory, values(LotStatus)),
        VocabularyColumn("mod_inventory.stock_reservations", "status", inventory, values(ReservationStatus)),
        # The movement kind has no database check: the module's balance and valuation code reads it (importer fix 7).
        VocabularyColumn("mod_inventory.stock_movements", "kind", inventory, values(MovementKind)),
        VocabularyColumn("mod_forms.form_fields", "field_type", forms, values(FieldType)),
        VocabularyColumn("mod_forms.form_answers", "field_type_snapshot", forms, values(FieldType)),
        # dotmac-forms declares no enum for a submission's status: its service writes the literal `submitted` only.
        VocabularyColumn("mod_forms.form_submissions", "status", forms, frozenset({"submitted"})),
        VocabularyColumn("mod_approvals.approval_requests", "state", approvals, values(ApprovalState)),
        VocabularyColumn("mod_approvals.approval_decisions", "action", approvals, values(DecisionAction)),
        VocabularyColumn("mod_agreements.agreements", "status", agreements, values(AgreementStatus)),
        # dotmac-payroll 0.1.0a7 has no enum and no database check on these lines/rules columns, yet its service reads
        # them as closed words (service.py: the kind sums at 583-598, 778-788; the method at 240-261, 552-560). The
        # words equal the module's own checks on `pay_components.kind` and `pay_structure_rules.calculation_method`
        # (a test compares them), so a word the importer lands that those checks would refuse is caught here.
        VocabularyColumn("mod_payroll.payroll_calculation_lines", "component_kind", payroll, _PAYROLL_KINDS),
        VocabularyColumn("mod_payroll.payroll_calculation_lines", "calculation_method", payroll, _PAYROLL_METHODS),
        VocabularyColumn("mod_payroll.pay_structure_rules", "component_kind", payroll, _PAYROLL_KINDS),
    )


STANDARD_COST_ASSUMPTION: Final = "item_standard_cost_missing"
STANDARD_COST_TABLE: Final = "mod_inventory.items"


def count_standard_cost_missing(
    connection: sa.Connection, tables: Mapping[str, sa.Table], tenant_hex: str | None
) -> int | None:
    """Landed stock items costed ``standard_cost`` with no ``standard_cost`` (counts only). None when it cannot be
    counted (table or column unknown, query error): the caller then reports the check as unavailable."""

    table = tables.get(STANDARD_COST_TABLE)
    if table is None or "costing_method" not in table.c or "standard_cost" not in table.c:
        return None
    try:
        if not sa.inspect(connection).has_table(table.name, schema=table.schema):
            return 0
        scope = []
        if "tenant_id" in table.c and tenant_hex is not None:
            scope.append(table.c.tenant_id == _tenant_value(table.c.tenant_id, tenant_hex))
        query = (
            sa.select(sa.func.count())
            .select_from(table)
            .where(table.c.costing_method == "standard_cost", table.c.standard_cost.is_(None), *scope)
        )
        with connection.begin_nested():
            return int(connection.execute(query).scalar() or 0)
    except sa.exc.SQLAlchemyError:
        return None


def _tenant_value(column: sa.Column, tenant_hex: str) -> Any:
    return uuid.UUID(tenant_hex) if isinstance(column.type, sa.Uuid) else tenant_hex


def check_landed_values(
    connection: sa.Connection,
    tables: Mapping[str, sa.Table],
    tenant_hex: str | None,
    columns: tuple[VocabularyColumn, ...] | None = None,
) -> dict[str, Any]:
    """Count, per vocabulary column, the rows whose value is not a word the module reads.

    A table absent from the database holds no row, so it passes. A table the destination metadata lacks, a column the
    table lacks, or a failed query is ``unavailable`` (fail closed).
    Each query runs in a savepoint."""

    checked: list[dict[str, Any]] = []
    unreadable: list[str] = []
    unavailable: list[str] = []
    inspector = sa.inspect(connection)
    vocabulary = columns if columns is not None else landed_vocabulary()
    for spec in vocabulary:
        name = f"{spec.destination_table}.{spec.column}"
        table = tables.get(spec.destination_table)
        if table is None:
            unavailable.append(name)  # not in the metadata: the check cannot be taken, so it is never skipped (M-4)
            continue
        if spec.column not in table.c:
            unavailable.append(name)  # the module no longer has the column: the check cannot be taken
            continue
        try:
            if not inspector.has_table(table.name, schema=table.schema):
                checked.append(
                    {
                        "destination_table": spec.destination_table,
                        "column": spec.column,
                        "rows": 0,
                        "unreadable_rows": 0,
                        "unreadable_words": 0,
                    }
                )
                continue
            col = table.c[spec.column]
            scope = []
            if "tenant_id" in table.c and tenant_hex is not None:
                scope.append(table.c.tenant_id == _tenant_value(table.c.tenant_id, tenant_hex))
            bad = sa.and_(col.is_not(None), col.not_in(sorted(spec.allowed)), *scope)
            with connection.begin_nested():
                rows = int(
                    connection.execute(sa.select(sa.func.count()).select_from(table).where(*scope)).scalar() or 0
                )
                bad_rows, bad_words = connection.execute(
                    sa.select(sa.func.count(), sa.func.count(sa.distinct(col))).select_from(table).where(bad)
                ).one()
        except sa.exc.SQLAlchemyError:
            unavailable.append(name)
            continue
        entry = {
            "destination_table": spec.destination_table,
            "column": spec.column,
            "rows": rows,
            "unreadable_rows": int(bad_rows),
            "unreadable_words": int(bad_words),
        }
        checked.append(entry)
        if entry["unreadable_rows"]:
            unreadable.append(name)
    standard_cost_missing = 0
    # The standard-cost count rides on the item costing column: it is taken whenever that column is on the list.
    if any(v.destination_table == STANDARD_COST_TABLE and v.column == "costing_method" for v in vocabulary):
        counted = count_standard_cost_missing(connection, tables, tenant_hex)
        if counted is None:
            unavailable.append(f"{STANDARD_COST_TABLE}.standard_cost")
        else:
            standard_cost_missing = counted
    return {
        "checked": checked,
        "unreadable": sorted(unreadable),
        "unavailable": sorted(unavailable),
        STANDARD_COST_ASSUMPTION: standard_cost_missing,
    }


__all__ = [
    "STANDARD_COST_ASSUMPTION",
    "VocabularyColumn",
    "check_landed_values",
    "count_standard_cost_missing",
    "landed_vocabulary",
]
