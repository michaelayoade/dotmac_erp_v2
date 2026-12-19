"""Per-table census of an importer run (importer-fix design section 5.1).

The receipt used to carry one run total. A run total cannot show that a table lost rows, so every snapshot table now
gets a disposition and every table the run touched gets two independent proofs:

* CHECK 1, per (source table, destination table) pair::

      source_rows = imported + sum(excluded) + distinct refused rows

  ``source_rows`` is a separate ``count(*)`` taken on the snapshot before the first row is read. ``imported`` is the
  insert's own confirmation; ``excluded`` is {sub_origin, history_cutoff, straddle, unbalanced_unit}; a row refused for
  two reasons is one refused row (undated rows are counted once).

* CHECK 2, per destination table::

      rows after = rows before + imported (every spec that lands the table) + minted (every mint step)

  The destination is counted by its own queries, so a wrong ``written`` cannot prove itself.

``proven`` is true only on an apply where every check holds, no count was unreadable, no non-empty table is
ambiguous and no landed value is one the owning module's code cannot read (``landed_vocabulary``).
A non-empty table that no spec reads is not "dispositioned" by its name: it is listed and becomes a gate
family that needs a ruling (see ``build_table_census``), so ``accepted`` is stricter than ``proven``.
A dry run reports the same numbers but is never proven: its ``written`` is derived, not measured.

Counts, table names and stable reason codes only; never a row value. Row keys are digested by the rejection gate, never
listed here.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer.executor import RowException, TransformReport
from erp_v2.importer.waves import SOURCE_TABLES

CENSUS_VERSION: Final = 1
EXCLUDED_KINDS: Final = ("sub_origin", "history_cutoff", "straddle", "unbalanced_unit")
SKIPPED_NON_EXECUTABLE: Final = "non_executable"
SKIPPED_UNSUPPLIED: Final = "unsupplied_run_constants"
SKIPPED_PARENT_NOT_IMPORTED: Final = "parent_not_imported"
SKIPPED_CODE_PREFIX: Final = "spec_skipped:"

# Technical bookkeeping tables of the legacy application: no business data, so an explicit disposition (never a gate
# family). Anything else that is non-empty and unpaired must be ruled through the allowed-rejections list.
TECHNICAL_TABLES: Final[Mapping[str, str]] = {
    "alembic_version": "migration bookkeeping of the legacy application (no business data)",
}
NOT_IMPORTED_CODE_PREFIX: Final = "table_not_imported:"
# Source tables a pairing now replaces with the authoritative table: still in the snapshot, deliberately not read, and
# said so in the census (design M4: the kernel party projection is rebuilt from `public.people`, which v1 owns). The
# name is the exact snapshot name, never a bare table name, so another schema's table of the same name is not covered.
SUPERSEDED_TABLES: Final[Mapping[str, str]] = {
    "public.parties": "projection of public.people, rebuilt from public.people (design M4)",
    "public.party_persons": "projection of public.people, rebuilt from public.people (design M4)",
}
SUPERSEDED_DISPOSITION: Final = "superseded"
# Gate family codes of a superseded table (review M-1): the table is rebuilt from `public.people`, so the claim "nothing
# was lost" is checked and ruled, not assumed. `table_superseded` is the row count (ruled by M4, register v3250);
# `superseded_orphan_rows` counts party rows that have NO person behind them (0 expected; v1 itself refuses these).
SUPERSEDED_FAMILY_CODE: Final = "table_superseded"
SUPERSEDED_ORPHAN_CODE: Final = "superseded_orphan_rows"
SUPERSEDED_ORPHAN_UNREADABLE_CODE: Final = "superseded_orphan_count_unreadable"
# superseded table -> (its person-id column, extra filter): orphan = a row whose id is not in `people`. No party-type
# filter (review of #117, Addendum 1 N-1): an organisation party has no person behind it either, so it is named.
_SUPERSEDED_KEYS: Final[Mapping[str, tuple[str, str]]] = {
    "parties": ("id", "1 = 1"),
    "party_persons": ("party_id", "1 = 1"),
}

# A run's counted ASSUMPTIONS (a value the importer chose where v1 holds none). Each is a census entry and a count-only
# gate family `assumption:<code>`, so a new assumption cannot pass silently: it needs a ruling in the approved list.
# Map assumptions come from `EnrolmentMaps.assumptions()` (map name -> counts); mint assumptions from a mint step's
# `details`. Value: (source table, destination table) the counts are about.
MAP_ASSUMPTION_TABLES: Final[Mapping[str, tuple[str, str]]] = {
    "asset_condition": ("public.asset", "mod_assets.assets"),
    # Asset register without values (design c0-asset-stock-design 3.5): assets whose v1 value columns wait for Finance's
    # signed list, serials and tags withheld as shared, sites that land as an id with no name yet, component links and
    # holders the register cannot show; assignments that v1 closed without an end date.
    "asset_register_basis": ("public.asset", "mod_assets.assets"),
    "asset_assignment_basis": ("public.asset_assignment", "mod_assets.asset_assignments"),
    # Payslip lines (design c0-payslip-lines): components the importer re-typed as employer cost; payslips whose v1
    # net was rounded, whose totals land without lines, or that have no line at all.
    "pay_component_kind": ("public.salary_component", "mod_payroll.pay_components"),
    "payslip_line": ("public.salary_slip", "mod_payroll.payroll_calculation_lines"),
    # Project tasks (plan 3.2): tasks whose fractional hours land as whole hours (the fraction is residue), end dates
    # that are not a completion time, completed tasks that have no end date.
    "project_task_basis": ("public.task", "mod_projects.project_tasks"),
    # Stock history (design c0-asset-stock-design 2.2): counts landing as a computed change, supplier returns that lower
    # stock, costs estimated or capped, value released at zero quantity, receipts v1 never costed.
    "stock_movement_basis": ("public.inventory_transaction", "mod_inventory.stock_movements"),
    # Claims (design c0-status-words 3.3): expired claims landing cancelled; approved claims with nothing left to pay
    # (refused with the paid ones).
    "claim_status_basis": ("public.expense_claim", "mod_expenses.expense_claims"),
    # Journal types (design c0-status-words 7.2): recurring journals landing as standard, revaluations as adjustment.
    "journal_kind_by_legacy": ("public.journal_entry", "mod_accounting.journal_entries"),
}
MINT_ASSUMPTION_TABLES: Final[Mapping[str, tuple[str, str]]] = {
    "vehicle_assets": ("public.vehicle", "mod_assets.assets"),
    # Ruling P2: closed, historical pay assignments made for payslips v1 never assigned (count of entries and people).
    "pay_assignment_history": ("public.salary_slip", "mod_payroll.employee_pay_assignments"),
    # Stock history: the named opening and cutover lines (counts of lines made, never values).
    "stock_history_lines": ("public.inventory_transaction", "mod_inventory.stock_movements"),
}
# Mint steps whose `details` are plain counts, not assumptions (explicit, so a new step with `details` that is on
# neither list is listed at the gate instead of being skipped: review L-1).
MINT_NOT_ASSUMPTION: Final[Mapping[str, str]] = {
    "payee_bank_instructions": "counts of migrated bank instructions and refusals; no value is chosen",
}
ASSUMPTION_CODE_PREFIX: Final = "assumption:"
# Counts that are evidence, not assumption: reported for context, never a gate family.
_EVIDENCE_COUNTS: Final = frozenset({"asset_condition_from_evidence"})

_SYSTEM_SCHEMAS: Final = ("information_schema", "pg_catalog", "pg_toast")
_IDENTIFIER: Final = re.compile(r"^[a-z_][a-z0-9_$]{0,62}$")


# --- stable reason codes -------------------------------------------------------------------------------------------

_DEST_REJECTED = re.compile(r"^(destination rejected row|deferred update rejected) \((\w+)\): (.*)$")
_TRANSITION_REJECTED = re.compile(r"^transition to (\S+) rejected \((\w+)\): (.*)$")
_FK_ABSENT = re.compile(r"^foreign key parent absent in destination (\S+) \((.+)\)$")
_LOOKUP_MISSING = re.compile(r"^no (\S+) lookup entry field ")
_ID_MAP_MISSING = re.compile(r"^no (\S+) id-map entry for source value$")
_LEGACY_STATUS = re.compile(r"^legacy status '([^']*)' has no (module status|ruled module lifecycle mapping)")
_CONSTRAINT = re.compile(r'^violates constraint "([^"]+)"$')
_COLUMN = re.compile(r'^violates column "([^"]+)"$')
_DATA_EXCEPTION = re.compile(r'^data exception \(SQLSTATE class 22\)(?: column "([^"]+)")?$')
_SQLSTATE_CLASS = re.compile(r"^SQLSTATE class (\w\w)$")
_CODE = re.compile(r"^code ([A-Za-z0-9_.:-]{1,80})$")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:$-]{1,120}$")


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _slug(text: str, limit: int = 80) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:limit] or "unnamed"


def _detail_token(detail: str) -> str:
    """The structure `receipt_detail.safe_detail` kept, as one stable token."""

    if (m := _CONSTRAINT.match(detail)) is not None:
        return m.group(1)
    if (m := _COLUMN.match(detail)) is not None:
        return f"column:{m.group(1)}"
    if (m := _DATA_EXCEPTION.match(detail)) is not None:
        return f"data_exception:{m.group(1)}" if m.group(1) else "data_exception"
    if detail == "integrity violation (SQLSTATE class 23)":
        return "integrity_violation"
    if (m := _SQLSTATE_CLASS.match(detail)) is not None:
        return f"sqlstate_{m.group(1)}"
    if detail == "no SQLSTATE; message withheld":
        return "no_sqlstate"
    if (m := _CODE.match(detail)) is not None:
        return f"code:{m.group(1)}"
    return _slug(detail)


def reason_code(reason: str) -> str:
    """A stable code for a receipt exception reason: no row value, and the same row fault gives the same code.

    ``duplicate_key_superseded:<constraint>`` and ``transform_queue:<code>`` are already stable and pass through. A
    database rejection becomes ``<exception type>:<constraint or column>`` (for example
    ``check_violation:ck_supplier_invoices_total``). An unrecognised reason becomes ``other:<slug>``."""

    if reason.startswith(("duplicate_key_superseded:", "transform_queue:")) and _TOKEN.match(reason):
        return reason
    if (m := _DEST_REJECTED.match(reason)) is not None:
        prefix = "deferred_update:" if m.group(1) == "deferred update rejected" else ""
        return f"{prefix}{_snake(m.group(2))}:{_detail_token(m.group(3))}"
    if (m := _TRANSITION_REJECTED.match(reason)) is not None:
        return f"transition_rejected:{_slug(m.group(1))}:{_snake(m.group(2))}:{_detail_token(m.group(3))}"
    if (m := _FK_ABSENT.match(reason)) is not None:
        return f"fk_parent_absent:{m.group(2)}"
    if (m := _LOOKUP_MISSING.match(reason)) is not None:
        return f"lookup_missing:{m.group(1)}"
    if (m := _ID_MAP_MISSING.match(reason)) is not None:
        return f"id_map_missing:{m.group(1)}"
    if (m := _LEGACY_STATUS.match(reason)) is not None:
        kind = "no_module_status" if m.group(2) == "module status" else "no_lifecycle_mapping"
        return f"transition_{kind}:{_slug(m.group(1))}"
    if _TOKEN.match(reason):
        return reason  # a bare machine token (history_cutoff_undated and the like)
    return f"other:{_slug(reason)}"


# --- attributing exceptions to a destination -----------------------------------------------------------------------


@dataclass(frozen=True)
class AttributedException:
    """A receipt exception with its destination table and whether the row itself landed."""

    source_table: str
    destination_table: str
    source_key: str
    column: str
    reason: str
    landed: bool
    origin: str  # "spec" or "transition"

    @property
    def code(self) -> str:
        return reason_code(self.reason)


def attribute_exceptions(
    reports: Sequence[TransformReport],
    transitions: Sequence[Any],
) -> tuple[AttributedException, ...]:
    """Spec exceptions first, then transition exceptions, in the order the receipt lists them.

    A spec exception carries its own ``landed``. A transition acts on rows read from the source, so a transition
    exception is on a LANDED row unless the same (source table, destination, key) was refused by its spec."""

    out: list[AttributedException] = []
    refused: dict[tuple[str, str], set[str]] = {}
    for report in reports:
        for e in report.exceptions:
            out.append(_attributed(e, report.destination_table, e.landed, "spec"))
            if not e.landed:
                refused.setdefault((report.source_table, report.destination_table), set()).add(e.source_key)
    for outcome in transitions:
        for e in outcome.exceptions:
            was_refused = e.source_key in refused.get((e.source_table, outcome.destination_table), set())
            out.append(_attributed(e, outcome.destination_table, not was_refused, "transition"))
    return tuple(out)


def _attributed(e: RowException, destination: str, landed: bool, origin: str) -> AttributedException:
    return AttributedException(e.source_table, destination, e.source_key, e.column, e.reason, landed, origin)


# --- the snapshot ---------------------------------------------------------------------------------------------------


def snapshot_counts(connection: sa.Connection) -> dict[str, int | None]:
    """``schema.table`` -> ``count(*)`` for every base table of every non-system schema; None when unreadable.

    Each count runs in its own savepoint, so one unreadable table cannot poison the snapshot transaction."""

    inspector = sa.inspect(connection)
    preparer = connection.dialect.identifier_preparer
    counts: dict[str, int | None] = {}
    for schema in sorted(inspector.get_schema_names()):
        if schema in _SYSTEM_SCHEMAS or schema.startswith("pg_"):
            continue
        for table in sorted(inspector.get_table_names(schema=schema)):
            key = f"{schema}.{table}"
            if _IDENTIFIER.match(schema) is None or _IDENTIFIER.match(table) is None:
                counts[key] = None  # an identifier outside the importer's own alphabet is never interpolated
                continue
            try:
                with connection.begin_nested():
                    counts[key] = int(
                        connection.execute(
                            sa.text(f"SELECT count(*) FROM {preparer.quote_schema(schema)}.{preparer.quote(table)}")  # noqa: S608
                        ).scalar()
                        or 0
                    )
            except sa.exc.SQLAlchemyError:
                counts[key] = None
    return counts


def named_table_dispositions() -> dict[str, str]:
    """Bare legacy table name -> its named destination (``waves.SOURCE_TABLES``)."""

    reverse: dict[str, set[str]] = {}
    for destination, names in SOURCE_TABLES.items():
        for name in names:
            reverse.setdefault(name, set()).add(destination)
    return {name: "+".join(sorted(dests)) for name, dests in reverse.items()}


# --- the destination ------------------------------------------------------------------------------------------------


def resolve_destination_name(name: str, known: Iterable[str]) -> str | None:
    """A mint step names its table as ``schema.table`` or bare; find the single metadata key it means.

    A qualified name must be a key exactly. A bare name matches the one key whose last part it is (kernel tables live
    in the default schema, so their metadata key is bare already); two candidates, or none, is None."""

    keys = set(known)
    if name in keys:
        return name
    if "." in name:
        return None
    matches = sorted(k for k in keys if k.rpartition(".")[2] == name)
    return matches[0] if len(matches) == 1 else None


def _tenant_value(column: sa.Column, tenant_hex: str) -> Any:
    return uuid.UUID(tenant_hex) if isinstance(column.type, sa.Uuid) else tenant_hex


def destination_counts(
    connection: sa.Connection,
    tables: Mapping[str, sa.Table],
    names: Iterable[str],
    tenant_hex: str | None,
) -> dict[str, int | None]:
    """Row counts of ``names`` (tenant rows when the table has ``tenant_id``, else the whole table).

    A table absent from the database counts 0 (not yet created, so no row can exist); a name that no metadata table
    answers to, or a failed count, is None, and the census then cannot prove."""

    inspector = sa.inspect(connection)
    counts: dict[str, int | None] = {}
    for name in sorted(set(names)):
        table = tables.get(name)
        if table is None:
            counts[name] = None
            continue
        try:
            if not inspector.has_table(table.name, schema=table.schema):
                counts[name] = 0
                continue
            query = sa.select(sa.func.count()).select_from(table)
            if "tenant_id" in table.c and tenant_hex is not None:
                query = query.where(table.c.tenant_id == _tenant_value(table.c.tenant_id, tenant_hex))
            with connection.begin_nested():
                counts[name] = int(connection.execute(query).scalar() or 0)
        except sa.exc.SQLAlchemyError:
            counts[name] = None
    return counts


# --- the census ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SkippedSpec:
    source_table: str
    destination_table: str
    reason: str  # one of the SKIPPED_* tokens


def _entry_for_report(report: TransformReport, *, apply: bool, snapshot: Mapping[str, int | None]) -> dict[str, Any]:
    refused_rows = {e.source_key for e in report.exceptions if not e.landed}
    by_code: dict[str, set[str]] = {}
    for e in report.exceptions:
        if not e.landed:
            by_code.setdefault(reason_code(e.reason), set()).add(e.source_key)
    excluded = {
        "sub_origin": report.sub_origin_excluded,
        "history_cutoff": report.history_cutoff_excluded,
        "straddle": report.history_cutoff_straddle_excluded,
        "unbalanced_unit": report.history_cutoff_unit_refused,
    }
    imported = report.written
    accounted = imported + sum(excluded.values()) + len(refused_rows) + report.not_applicable
    source_rows = report.source_total
    snapshot_rows = snapshot.get(report.source_table)
    check1 = report.source_error is None and source_rows is not None and source_rows == accounted
    return {
        "source_table": report.source_table,
        "destination_table": report.destination_table,
        "disposition": "executed",
        "source_rows": source_rows,
        "excluded": excluded,
        # Rows with no value in a required source column (an unassigned task has no assignee row): counted, not refused.
        "not_applicable": report.not_applicable,
        "refused_rows": len(refused_rows),
        "refused": {code: len(keys) for code, keys in sorted(by_code.items())},
        "imported": imported,
        "imported_is_measured": apply,
        "landed_with_defect": len({e.source_key for e in report.exceptions if e.landed}),
        "snapshot_rows": snapshot_rows,
        "snapshot_count_agrees": snapshot_rows is not None and snapshot_rows == source_rows,
        "source_error": report.source_error,
        "check1_balanced": check1,
    }


def _entry_for_skipped(skipped: SkippedSpec, *, snapshot: Mapping[str, int | None]) -> dict[str, Any]:
    rows = snapshot.get(skipped.source_table)
    return {
        "source_table": skipped.source_table,
        "destination_table": skipped.destination_table,
        "disposition": "skipped",
        "reason": skipped.reason,
        "reason_code": f"{SKIPPED_CODE_PREFIX}{skipped.reason}",
        "source_rows": rows,
        "excluded": dict.fromkeys(EXCLUDED_KINDS, 0),
        "not_applicable": 0,
        "refused_rows": 0,
        "refused": {},
        "imported": 0,
        "imported_is_measured": True,
        "landed_with_defect": 0,
        "snapshot_rows": rows,
        "snapshot_count_agrees": rows is not None,
        "source_error": None,
        # A skipped spec reads nothing; it is balanced when its rows are all, by name, not imported.
        "check1_balanced": rows is not None,
    }


def build_table_census(
    *,
    apply: bool,
    snapshot: Mapping[str, int | None],
    reports: Sequence[TransformReport],
    skipped: Sequence[SkippedSpec],
    generated_destinations: Sequence[str],
    ambiguous_sources: Iterable[str] = (),
    destination_before: Mapping[str, int | None] | None = None,
    destination_after: Mapping[str, int | None] | None = None,
    minted: Mapping[str, int] | None = None,
    unresolved_mint_tables: Sequence[str] = (),
    named_tables: Mapping[str, str] | None = None,
    missing_sources: Iterable[str] = (),
    mint_steps: Sequence[Mapping[str, Any]] = (),
    assumptions: Sequence[Mapping[str, Any]] = (),
    superseded_orphans: Mapping[str, int | None] | None = None,
    landed_values: Mapping[str, Any] | None = None,
    stock_history_blocks: int = 0,
    stock_history_unsettled: int = 0,
    stock_balances_not_rebuilt: int = 0,
    paid_claims_payable: int | None = None,
    walk_incomplete: int | None = None,
) -> dict[str, Any]:
    """The receipt's ``table_census`` section.

    A non-empty snapshot table that no spec reads is NOT silently dispositioned: it is listed with the code
    ``table_not_imported:named`` (the legacy name points at a module, which has no pairing yet) or
    ``table_not_imported:unnamed``, and the gate turns each into a count-only family that needs a ruling. Only the
    explicit technical tables (``TECHNICAL_TABLES``) and empty tables need none. ``proven`` therefore says the
    arithmetic holds and every table is accounted for; ``accepted`` additionally needs those rulings."""

    named = dict(named_tables) if named_tables is not None else named_table_dispositions()
    ambiguous = set(ambiguous_sources)
    entries = [_entry_for_report(r, apply=apply, snapshot=snapshot) for r in reports]
    entries += [_entry_for_skipped(s, snapshot=snapshot) for s in skipped]
    entries.sort(key=lambda e: (e["source_table"], e["destination_table"]))
    specced = {e["source_table"] for e in entries}

    unpaired: list[dict[str, Any]] = []
    ambiguous_tables: list[str] = []
    unreadable: list[str] = []
    for table, rows in sorted(snapshot.items()):
        if rows is None:
            unreadable.append(table)
            continue
        if table in specced:
            continue
        bare = table.rpartition(".")[2]
        if table in SUPERSEDED_TABLES:
            disposition = SUPERSEDED_DISPOSITION
        elif bare in TECHNICAL_TABLES:
            disposition = "technical"
        elif bare in ambiguous:
            disposition = "source_ambiguous"
            if rows:
                ambiguous_tables.append(table)
        elif rows == 0:
            disposition = "empty"
        elif bare in named:
            disposition = f"{NOT_IMPORTED_CODE_PREFIX}named"
        else:
            disposition = f"{NOT_IMPORTED_CODE_PREFIX}unnamed"
        unpaired.append(
            {
                "source_table": table,
                "rows": rows,
                "disposition": disposition,
                "module": SUPERSEDED_TABLES[table] if table in SUPERSEDED_TABLES else named.get(bare),
                **(
                    {"orphans": (superseded_orphans or {}).get(table)}
                    if disposition == SUPERSEDED_DISPOSITION and rows
                    else {}
                ),
            }
        )
        if disposition == SUPERSEDED_DISPOSITION and rows and (superseded_orphans or {}).get(table) is None:
            unreadable.append(table)  # the orphan check could not run: the census cannot prove
    for entry in entries:
        if entry["source_rows"] is None and entry["source_table"] not in unreadable:
            unreadable.append(entry["source_table"])

    imported_by_destination: dict[str, int] = {}
    for report in reports:
        imported_by_destination[report.destination_table] = (
            imported_by_destination.get(report.destination_table, 0) + report.written
        )
    destination_rows: list[dict[str, Any]] = []
    destination_failures: list[str] = []
    before, after = dict(destination_before or {}), dict(destination_after or {})
    for name in sorted(set(before) | set(after)):
        b, a = before.get(name), after.get(name)
        landed = imported_by_destination.get(name, 0)
        made = int((minted or {}).get(name, 0))
        balanced = b is not None and a is not None and a == b + landed + made
        if not balanced:
            destination_failures.append(name)
        destination_rows.append(
            {
                "destination_table": name,
                "before": b,
                "after": a,
                "imported": landed,
                "minted": made,
                "balanced": balanced,
            }
        )
    # The landed-value check (plan F-1): a landed word the owning module cannot read is never `proven`, and it cannot
    # be ruled away. A run that did not take the check at all cannot prove either.
    landed_unreadable = sorted((landed_values or {}).get("unreadable", ()))
    landed_unavailable = sorted((landed_values or {}).get("unavailable", ()))
    landed_not_run = landed_values is None
    check1_failures = [f"{e['source_table']} -> {e['destination_table']}" for e in entries if not e["check1_balanced"]]
    disagree = [f"{e['source_table']} -> {e['destination_table']}" for e in entries if not e["snapshot_count_agrees"]]
    proven = (
        apply
        and bool(entries)
        and not check1_failures
        and not disagree
        and not destination_failures
        and not ambiguous_tables
        and not unreadable
        and not unresolved_mint_tables
        and not landed_unreadable
        and not landed_unavailable
        and not landed_not_run
        and not stock_history_blocks
        and not stock_history_unsettled
        and not stock_balances_not_rebuilt
        and paid_claims_payable == 0
        and walk_incomplete == 0
        and destination_before is not None
        and destination_after is not None
    )
    return {
        "version": CENSUS_VERSION,
        "mode": "apply" if apply else "dry_run",
        "proven": proven,
        "snapshot_tables": len(snapshot),
        "snapshot_rows": sum(v for v in snapshot.values() if v is not None),
        "entries": entries,
        "generated_destinations": sorted(generated_destinations),
        "unpaired_tables": unpaired,
        "unpaired_rows_named_not_imported": sum(
            u["rows"] for u in unpaired if u["disposition"] == f"{NOT_IMPORTED_CODE_PREFIX}named"
        ),
        "unpaired_rows_unnamed_not_imported": sum(
            u["rows"] for u in unpaired if u["disposition"] == f"{NOT_IMPORTED_CODE_PREFIX}unnamed"
        ),
        # Declared pairing sources that the extract does not hold (each needs a ruling at the gate), and the mint
        # steps' refusals, blockers and deliberate Sub-origin exclusions (each needs a ruling too).
        "missing_sources": sorted(set(missing_sources)),
        "mint_steps": [dict(m) for m in mint_steps],
        # Values the importer chose where v1 holds none (counts only). Each is a gate family that needs a ruling.
        "assumptions": [dict(a) for a in sorted(assumptions, key=lambda a: (a["source_table"], a["code"]))],
        "destination_tables": destination_rows,
        # Per vocabulary column: rows and distinct words the owning module cannot read (counts only, never the word).
        "landed_values": [dict(c) for c in (landed_values or {}).get("checked", ())],
        "failures": {
            "check1_unbalanced": check1_failures,
            "snapshot_count_disagrees": disagree,
            "check2_unbalanced": destination_failures,
            "ambiguous_non_empty_tables": ambiguous_tables,
            "unreadable_counts": sorted(unreadable),
            "unresolved_mint_tables": sorted(unresolved_mint_tables),
            "landed_values_unreadable": landed_unreadable,
            "landed_values_check_unavailable": landed_unavailable,
            "landed_values_check_not_run": landed_not_run,
            # Stock histories whose v1 on-hand is itself negative (design 2.2 rule 6): listed by name, and never
            # provable while any exists. Like the landed-value check it is not a gate family: no ruling accepts it.
            "stock_history_negative_on_hand": int(stock_history_blocks),
            # Histories whose v1 figure is a known error with no store count in v1 after it: counted for the gate in
            # every run (a rehearsal can rule them); passed here only for a PRODUCTION run, which they hold.
            "stock_history_needs_store_count": int(stock_history_unsettled),
            "stock_balances_not_rebuilt": int(stock_balances_not_rebuilt),
            # Design c0-status-words 3.5: v1 paid claims (and approved claims with nothing left to pay) standing in a
            # payable v2 state. Must be 0; None means the check could not be taken (the census then cannot prove).
            # Like the landed-value check it is not a gate family: no ruling accepts it.
            "paid_claims_in_payable_state": paid_claims_payable,
            # Review M1: claims and procurement documents left short of the word the walk planned (named per row as
            # walk_incomplete). Must be 0; None means not checked. Like the paid check, no ruling accepts it.
            "walk_incomplete": walk_incomplete,
            "dry_run_never_proven": not apply,
        },
    }


def classify_skipped(
    specs: Sequence[Any],
    executable: Sequence[Any],
    parent_blocked: Sequence[Any],
) -> tuple[SkippedSpec, ...]:
    """Every spec that did not run, with the reason (by identity: two specs may share a destination)."""

    ran = {id(s) for s in executable}
    blocked = {id(s) for s in parent_blocked}
    out: list[SkippedSpec] = []
    for spec in specs:
        if id(spec) in ran:
            continue
        if id(spec) in blocked:
            reason = SKIPPED_PARENT_NOT_IMPORTED
        elif spec.source_row_refusal is None and not spec.executable:
            reason = SKIPPED_NON_EXECUTABLE
        else:
            reason = SKIPPED_UNSUPPLIED
        out.append(SkippedSpec(spec.source_table, spec.destination_table, reason))
    return tuple(out)


def mint_step_summary(results: Sequence[Any]) -> list[dict[str, Any]]:
    """Per mint step: refused, number of blockers, Sub-origin rows deliberately not minted. Never the texts."""

    return [
        {
            "step": r.step,
            "refused": r.refused is not None,
            "blockers": len(r.blockers),
            "excluded_sub_origin": int(r.excluded_sub_origin),
        }
        for r in results
    ]


def _resolved(table: str, snapshot: Mapping[str, Any] | None) -> str:
    """The snapshot's own name for a declared ``public.<table>`` (review L-2): the one snapshot table with that bare
    name, else the declared name."""

    if not snapshot:
        return table
    bare = table.rpartition(".")[2]
    found = [name for name in snapshot if name.rpartition(".")[2] == bare]
    return found[0] if len(found) == 1 else table


def collect_assumptions(
    map_assumptions: Mapping[str, Mapping[str, int]],
    mint_results: Sequence[Any],
    snapshot: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Every counted assumption of the run as ``{code, source_table, destination_table, count}`` (non-zero only).

    Nothing that reports counts is dropped. A map or mint step without a registered table is listed against a
    placeholder source (``map:<name>`` / ``mint:<step>``, destination ``-``), so an assumption nobody wired still
    reaches the gate; only the steps in ``MINT_NOT_ASSUMPTION`` are skipped, by name. Source tables are the
    snapshot's own names when ``snapshot`` is given."""

    out: list[dict[str, Any]] = []
    for name, counts in map_assumptions.items():
        source, destination = MAP_ASSUMPTION_TABLES.get(name, (f"map:{name}", "-"))
        out += [
            {
                "code": code,
                "source_table": _resolved(source, snapshot),
                "destination_table": destination,
                "count": int(n),
            }
            for code, n in sorted(counts.items())
            if n and code not in _EVIDENCE_COUNTS
        ]
    for result in mint_results:
        if result.step in MINT_NOT_ASSUMPTION:
            continue
        source, destination = MINT_ASSUMPTION_TABLES.get(result.step, (f"mint:{result.step}", "-"))
        out += [
            {
                "code": code,
                "source_table": _resolved(source, snapshot),
                "destination_table": destination,
                "count": int(n),
            }
            for code, n in sorted(result.details.items())
            if n
        ]
    return out


def landed_assumptions(
    landed_values: Mapping[str, Any] | None, snapshot: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Assumptions found by the landed-value check (non-zero only): stock items costed `standard_cost` with no cost.
    They land as v1 holds them, and each becomes a gate family `assumption:<code>` that needs a ruling."""

    count = int((landed_values or {}).get("item_standard_cost_missing") or 0)
    if not count:
        return []
    return [
        {
            "code": "item_standard_cost_missing",
            "source_table": _resolved("public.item", snapshot),
            "destination_table": "mod_inventory.items",
            "count": count,
        }
    ]


def superseded_orphans(connection: sa.Connection, snapshot: Mapping[str, int | None]) -> dict[str, int | None]:
    """For each non-empty superseded table: party rows with no person in the same schema's ``people`` (read-only).

    None when it cannot be counted (no ``people`` table, an identifier outside the alphabet, a database error): the
    census then cannot prove. Each count runs in a savepoint, so a failure cannot poison the source transaction."""

    out: dict[str, int | None] = {}
    preparer = connection.dialect.identifier_preparer
    for table in SUPERSEDED_TABLES:
        if not snapshot.get(table):
            continue
        schema, _, bare = table.partition(".")
        people = f"{schema}.people"
        if people not in snapshot or _IDENTIFIER.match(schema) is None or bare not in _SUPERSEDED_KEYS:
            out[table] = None
            continue
        key, where = _SUPERSEDED_KEYS[bare]
        q_schema = preparer.quote_schema(schema)
        sql = (
            f"SELECT count(*) FROM {q_schema}.{preparer.quote(bare)} x WHERE {where} AND NOT EXISTS "  # noqa: S608
            f"(SELECT 1 FROM {q_schema}.{preparer.quote('people')} p "
            f"WHERE CAST(p.id AS TEXT) = CAST(x.{key} AS TEXT))"
        )
        try:
            with connection.begin_nested():
                out[table] = int(connection.execute(sa.text(sql)).scalar() or 0)
        except sa.exc.SQLAlchemyError:
            out[table] = None
    return out


def mint_tables(results: Sequence[Any], known: Iterable[str]) -> tuple[dict[str, int], list[str]]:
    """Rows minted per destination key, and the mint table names no destination table answers to."""

    known_keys = list(known)
    minted: dict[str, int] = {}
    unresolved: list[str] = []
    for result in results:
        for name, count in result.tables.items():
            key = resolve_destination_name(name, known_keys)
            if key is None:
                unresolved.append(name)
                continue
            minted[key] = minted.get(key, 0) + count
    return minted, sorted(set(unresolved))


__all__ = [
    "CENSUS_VERSION",
    "EXCLUDED_KINDS",
    "NOT_IMPORTED_CODE_PREFIX",
    "SKIPPED_CODE_PREFIX",
    "TECHNICAL_TABLES",
    "AttributedException",
    "SkippedSpec",
    "attribute_exceptions",
    "build_table_census",
    "classify_skipped",
    "collect_assumptions",
    "destination_counts",
    "landed_assumptions",
    "mint_step_summary",
    "mint_tables",
    "named_table_dispositions",
    "reason_code",
    "resolve_destination_name",
    "snapshot_counts",
    "superseded_orphans",
]
