"""The landed-value check (plan c0-remaining-migration-plan, section 2 F-1 "Control").

A Starter column with a closed vocabulary and no database check lets an unreadable word land as a success: the row
counts, the census balances, and the first project status change or stock receipt then fails. This check reads the
DESTINATION after the specs and mints, and names every column that holds a word the module's own code cannot read.

Vocabularies come from the installed (locked) module enums, never from a copy, so a pin move that changes a word is
seen here and in the tests. Only counts are reported: the number of rows holding an unreadable word and the number of
distinct such words, never the word itself. A column that cannot be checked (table not in the metadata, query error)
is named as unavailable; the census then cannot prove. NULL is judged by the column's own NOT NULL, not here.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa


@dataclass(frozen=True)
class VocabularyColumn:
    destination_table: str  # schema-qualified, as the destination metadata keys it
    column: str
    owner: str  # the locked module version whose code reads the column
    allowed: frozenset[str]


def landed_vocabulary() -> tuple[VocabularyColumn, ...]:
    """Every destination column whose value the owning Starter module reads as a closed vocabulary (and that the
    importer lands)."""

    from dotmac_inventory.contracts import CostingMethod
    from dotmac_projects.contracts import Priority as ProjectPriority
    from dotmac_projects.contracts import ProjectStatus, TaskStatus
    from dotmac_ticketing.lifecycle import Priority as TicketPriority
    from dotmac_ticketing.lifecycle import Status as TicketStatus

    def values(enum: Any) -> frozenset[str]:
        return frozenset(str(member.value) for member in enum)

    return (
        VocabularyColumn("mod_projects.projects", "status", "dotmac-projects", values(ProjectStatus)),
        VocabularyColumn("mod_projects.projects", "priority", "dotmac-projects", values(ProjectPriority)),
        # Milestones land here today (constants priority); the project-task import adds its own map (PR 6).
        VocabularyColumn("mod_projects.project_tasks", "status", "dotmac-projects", values(TaskStatus)),
        VocabularyColumn("mod_projects.project_tasks", "priority", "dotmac-projects", values(ProjectPriority)),
        VocabularyColumn("mod_tkt.tickets", "status", "dotmac-ticketing", values(TicketStatus)),
        VocabularyColumn("mod_tkt.tickets", "priority", "dotmac-ticketing", values(TicketPriority)),
        VocabularyColumn("mod_inventory.items", "costing_method", "dotmac-inventory", values(CostingMethod)),
    )


def _tenant_value(column: sa.Column, tenant_hex: str) -> Any:
    return uuid.UUID(tenant_hex) if isinstance(column.type, sa.Uuid) else tenant_hex


def check_landed_values(
    connection: sa.Connection,
    tables: Mapping[str, sa.Table],
    tenant_hex: str | None,
    columns: tuple[VocabularyColumn, ...] | None = None,
) -> dict[str, Any]:
    """Count, per vocabulary column, the rows whose value is not a word the module reads.

    A table absent from the database holds no row, so it passes; so does one the destination metadata lacks (listed as
    ``not_in_metadata``). A column the table lacks, or a failed query, is ``unavailable`` (fail closed).
    Each query runs in a savepoint."""

    checked: list[dict[str, Any]] = []
    unreadable: list[str] = []
    unavailable: list[str] = []
    not_in_metadata: list[str] = []
    inspector = sa.inspect(connection)
    for spec in columns if columns is not None else landed_vocabulary():
        name = f"{spec.destination_table}.{spec.column}"
        table = tables.get(spec.destination_table)
        if table is None:
            # The destination metadata does not carry the table, so no spec of this run could have built it: nothing
            # can have landed there. Named in the receipt so the reader can see it was not checked.
            not_in_metadata.append(spec.destination_table)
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
    return {
        "checked": checked,
        "unreadable": sorted(unreadable),
        "unavailable": sorted(unavailable),
        "not_in_metadata": sorted(set(not_in_metadata)),
    }


__all__ = ["VocabularyColumn", "check_landed_values", "landed_vocabulary"]
