"""Import pipeline: ordered transform execution + private receipt.

One run executes an ordered spec sequence (identity/kernel first,
then module waves — ordering is the caller's plan, see plan.py) and
aggregates every table report into a single receipt. The receipt is
the rehearsal/flip evidence unit: candidate heads, per-table
read/written counts, and the full exception queue. A run whose
receipt is not `complete` must never be flipped to.

The caller owns connections and the destination transaction. In
dry-run the destination connection is still required (specs are
validated against it by the caller's harness) but nothing is
written; the receipt then carries expectation counts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import sqlalchemy as sa

from erp_v2.importer.enrolment import EnrolmentMaps, destination_dependencies
from erp_v2.importer.executor import RowException, TransformReport, execute_transform
from erp_v2.importer.minting import MintResult
from erp_v2.importer.spec import TransformSpec
from erp_v2.importer.unique_winner import check_rank_labels
from erp_v2.migrate import EXPECTED_HEADS


def filled_columns(specs: Sequence[TransformSpec]) -> set[str]:
    """Destination columns the given specs write (source map, constants, defaults, computed, lookups, rewrites)."""

    filled: set[str] = set()
    for spec in specs:
        for part in (spec.column_map, spec.constants, spec.defaults, spec.computed, spec.lookups, spec.fk_rewrites):
            filled.update(part)
    return filled


def _fk_parents(
    dest: str,
    destination_tables: Mapping[str, Any],
    known_dests: set[str],
    filled: set[str] | None = None,
) -> set[str]:
    """Parent tables of ``dest`` that its specs must wait for.

    ``filled`` (B-1): when given, a foreign key none of whose local columns the importer fills never makes the child
    wait for its parent (claims -> expense_requests, orders -> bid_evaluations: the link column stays empty). A link
    that IS filled still waits, so a missing parent keeps refusing the child by name.
    """

    table = destination_tables.get(dest)
    if table is None:
        return set()
    parents: set[str] = set()
    for fk in table.foreign_keys:
        if filled is not None:
            # tenant_id is part of every composite key and is supplied by the run: judge the link by its other columns
            link = [col.name for col in fk.constraint.columns if col.name != "tenant_id"]
            if link and not any(name in filled for name in link):
                continue
        parent = fk.column.table
        key = f"{parent.schema}.{parent.name}" if parent.schema else parent.name
        if key in known_dests and key != dest:
            parents.add(key)
    return parents


def partition_parent_blocked(
    all_specs: Sequence[TransformSpec],
    runnable: Sequence[TransformSpec],
    destination_tables: Mapping[str, Any],
) -> tuple[tuple[TransformSpec, ...], tuple[TransformSpec, ...]]:
    """Split off specs whose FK or map parent has a spec that is not running.

    Gate 4 live finding: bank_statements was skipped for an
    unsupplied run constant, and its 59k statement lines then
    FK-failed one batch-split at a time for ~15 minutes - receipt
    noise and rehearsal time burned on a foregone conclusion. A
    child whose parent spec exists but is not running (blocked or
    unsupplied) is skipped by name instead; the skip is recursive
    (grandchildren follow). Parents with NO spec at all (kernel
    tenants minted separately, genesis-seeded config) never block.
    """

    all_dests = {s.destination_table for s in all_specs}
    runnable_dests = {s.destination_table for s in runnable if s.source_row_refusal is None}
    map_parents: dict[str, set[str]] = {}
    filled_by_dest: dict[str, set[str]] = {}
    for spec in runnable:
        map_parents.setdefault(spec.destination_table, set()).update(destination_dependencies((spec,)) & all_dests)
        filled_by_dest.setdefault(spec.destination_table, set()).update(filled_columns((spec,)))
    changed = True
    while changed:
        changed = False
        for dest in sorted(runnable_dests):
            parents = _fk_parents(dest, destination_tables, all_dests, filled_by_dest[dest]) | map_parents[dest]
            if parents - runnable_dests:
                runnable_dests.discard(dest)
                changed = True
    kept = tuple(s for s in runnable if s.source_row_refusal is not None or s.destination_table in runnable_dests)
    skipped = tuple(s for s in runnable if s.source_row_refusal is None and s.destination_table not in runnable_dests)
    return kept, skipped


def order_specs(
    specs: Sequence[TransformSpec],
    destination_tables: Mapping[str, Any],
) -> tuple[TransformSpec, ...]:
    """Order physical FK parents and declared destination-map producers first.

    Declaration order breaks ties; specs sharing a destination stay together.
    FK-only cycles retain the existing declaration-order fallback. A stalled
    graph with unmet map dependencies fails before a lazy map can cache rows
    from a producer that has not run. Source-refusal specs consume no maps.
    """

    groups: dict[str, list[TransformSpec]] = {}
    for spec in specs:
        groups.setdefault(spec.destination_table, []).append(spec)
    known_dests = set(groups)
    map_parents = {dest: set(destination_dependencies(group)) & known_dests for dest, group in groups.items()}
    parents = {dest: _fk_parents(dest, destination_tables, known_dests) | map_parents[dest] for dest in groups}
    ordered_dests: list[str] = []
    emitted: set[str] = set()
    remaining = list(groups)
    while remaining:
        ready = [d for d in remaining if parents[d] <= emitted]
        if not ready:
            unmet_maps = {
                dest: sorted(map_parents[dest] - emitted) for dest in remaining if map_parents[dest] - emitted
            }
            if unmet_maps:
                raise ValueError(f"cannot order import destination-map dependencies: {unmet_maps}")
            # FK-only cycle: preserve the existing declaration-order fallback.
            ordered_dests.extend(remaining)
            break
        for dest in ready:
            ordered_dests.append(dest)
            emitted.add(dest)
            remaining.remove(dest)
    return tuple(spec for dest in ordered_dests for spec in groups[dest])


@dataclass(frozen=True)
class ImportReceipt:
    destination_heads: tuple[str, ...]
    dry_run: bool
    reports: tuple[TransformReport, ...] = field(default_factory=tuple)
    enrolment_maps: Mapping[str, int] = field(default_factory=dict)
    # map name -> entry count actually built during the run (evidence
    # that rewrites/lookups ran against real enrolment data)
    mints: tuple[MintResult, ...] = field(default_factory=tuple)
    # GENERATED-row minting outcomes (created/existing/blockers/refused)

    @property
    def read(self) -> int:
        return sum(r.read for r in self.reports)

    @property
    def written(self) -> int:
        return sum(r.written for r in self.reports)

    @property
    def exceptions(self) -> tuple[RowException, ...]:
        return tuple(e for r in self.reports for e in r.exceptions)

    @property
    def complete(self) -> bool:
        return all(r.complete for r in self.reports)


def run_import(
    source_connection: sa.Connection,
    destination_connection: sa.Connection,
    specs: Sequence[TransformSpec],
    *,
    id_maps: Mapping[str, dict[Any, Any]] | None = None,
    enrolment: EnrolmentMaps | None = None,
    run_constants: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    commit_per_spec: bool = False,
    history_cutoff: date | None = None,
) -> ImportReceipt:
    """Execute specs in the given order; never skip a named failure.

    A non-executable spec raises before its table runs (earlier
    tables' writes remain the caller's transaction to roll back) —
    building a partial import behind a green receipt is the failure
    mode this pipeline exists to prevent.

    Per spec, enrolment builds (lazily, cached) exactly the maps
    that spec declares; explicitly passed `id_maps` override the
    enrolment-built map of the same name.

    `commit_per_spec` (apply runs): commit the destination after
    each spec so landed tables stay landed and lock growth stays
    bounded - one mega-transaction across ~780k rows exhausted
    the lock table and made all progress disposable (Gate 4).

    `history_cutoff` (B-13) is required by any spec that declares one; the executor refuses without it.
    """

    explicit = dict(id_maps or {})
    reports: list[TransformReport] = []
    # Fail closed before ANY write: a unique-winner rank that cannot decide every row stops the whole run, not just
    # the spec that declares it (earlier specs would already be committed under commit_per_spec).
    for spec in specs:
        if spec.unique_winner is not None and spec.source_row_refusal is None:
            check_rank_labels(source_connection, spec)
    for spec in specs:
        spec_maps = enrolment.for_spec(spec) if enrolment is not None and spec.source_row_refusal is None else {}
        reports.append(
            execute_transform(
                source_connection,
                destination_connection,
                spec,
                id_maps={**spec_maps, **explicit},
                run_constants=dict(run_constants or {}),
                dry_run=dry_run,
                history_cutoff=history_cutoff,
            )
        )
        if commit_per_spec and not dry_run and spec.source_row_refusal is None:
            destination_connection.commit()
    return ImportReceipt(
        destination_heads=tuple(sorted(EXPECTED_HEADS)),
        dry_run=dry_run,
        reports=tuple(reports),
        enrolment_maps=enrolment.summary() if enrolment is not None else {},
        mints=enrolment.mint_results() if enrolment is not None else (),
    )


__all__ = ["ImportReceipt", "run_import"]
