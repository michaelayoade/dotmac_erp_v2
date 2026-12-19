"""Soft parents (importer-fix design section 3): opaque references with no database foreign key.

Payroll calculations and pay assignments carry ``employee_ref`` as a plain string, so nothing stopped 54 calculations
landing for 16 employees who never landed. The guard refuses them by name, fails closed, and orders employees first."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from erp_v2.importer.enrolment import destination_dependencies
from erp_v2.importer.executor import SoftParentUnavailable, execute_transform
from erp_v2.importer.pipeline import order_specs, partition_parent_blocked
from erp_v2.importer.spec import DestinationColumn, build_spec

EMPLOYEES = "mod_people.employees"
HEX_A = "0123456789abcdef0123456789abcdef"
DASHED_A = "01234567-89ab-cdef-0123-456789abcdef"
HEX_B = "fedcba9876543210fedcba9876543210"
DASHED_B = "fedcba98-7654-3210-fedc-ba9876543210"
HEX_GHOST = "00000000000000000000000000000001"


def _conn(employee_ids):
    engine = sa.create_engine("sqlite://")
    conn = engine.connect()
    conn.execute(sa.text("ATTACH DATABASE ':memory:' AS mod_people"))
    conn.execute(sa.text("CREATE TABLE mod_people.employees (id TEXT)"))
    for value in employee_ids:
        conn.execute(sa.text("INSERT INTO mod_people.employees VALUES (:v)"), {"v": value})
    conn.execute(sa.text("CREATE TABLE assign_out (id TEXT, employee_ref TEXT)"))
    conn.execute(sa.text("CREATE TABLE calc_out (id TEXT, employee_ref TEXT)"))
    return conn


def _source(rows_by_table):
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        for table, rows in rows_by_table.items():
            c.execute(sa.text(f"CREATE TABLE {table} ({table}_id TEXT, employee_id TEXT)"))
            for key, employee in rows:
                c.execute(sa.text(f"INSERT INTO {table} VALUES (:k, :e)"), {"k": key, "e": employee})  # noqa: S608
    return src


def _spec(source: str, destination: str, **overrides):
    kwargs = {
        "source_table": source,
        "destination_table": destination,
        "source_columns": (f"{source}_id", "employee_id"),
        "destination_columns": (
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("employee_ref", nullable=True, has_default=False),
        ),
        "renames": {"id": f"{source}_id", "employee_ref": "employee_id"},
        "soft_parents": {"employee_ref": EMPLOYEES},
    }
    kwargs.update(overrides)
    return build_spec(**kwargs)


def _table(name: str) -> sa.Table:
    schema, _dot, table = name.partition(".")
    return sa.Table(table, sa.MetaData(), sa.Column("id", sa.String), schema=schema)


def _landed(conn, table):
    rows = conn.execute(sa.text(f"SELECT id FROM {table}"))  # noqa: S608
    return sorted(r[0] for r in rows)


def test_orphan_assignment_and_its_calculation_are_both_refused_by_name() -> None:
    conn = _conn([HEX_A])
    src = _source(
        {
            "assign": [("a1", HEX_A), ("a2", HEX_GHOST)],
            "calc": [("c1", HEX_A), ("c2", HEX_GHOST)],
        }
    )
    with src.connect() as s_:
        assign = execute_transform(s_, conn, _spec("assign", "assign_out"))
        calc = execute_transform(s_, conn, _spec("calc", "calc_out"))
    assert _landed(conn, "assign_out") == ["a1"] and _landed(conn, "calc_out") == ["c1"]
    for report, key in ((assign, "a2"), (calc, "c2")):
        (exc,) = report.exceptions
        assert exc.source_key == key and exc.column == "employee_ref"
        assert exc.reason == f"foreign key parent absent in destination {EMPLOYEES} (soft_parent:employee_ref)"
        assert report.written == 1 and report.refused == 1


@pytest.mark.parametrize(
    ("stored", "referenced"),
    [(HEX_A, HEX_A), (HEX_A, DASHED_A), (DASHED_A, HEX_A), (DASHED_A, DASHED_A)],
)
def test_present_employee_passes_with_dashed_and_undashed_ids(stored, referenced) -> None:
    conn = _conn([stored])
    src = _source({"assign": [("a1", referenced)]})
    with src.connect() as s_:
        report = execute_transform(s_, conn, _spec("assign", "assign_out"))
    assert report.complete and _landed(conn, "assign_out") == ["a1"]


def test_null_reference_passes_like_a_foreign_key() -> None:
    conn = _conn([HEX_A])
    src = _source({"assign": [("a1", None)]})
    with src.connect() as s_:
        report = execute_transform(s_, conn, _spec("assign", "assign_out"))
    assert report.complete and _landed(conn, "assign_out") == ["a1"]


def test_an_unreadable_guard_table_stops_the_run() -> None:
    engine = sa.create_engine("sqlite://")
    conn = engine.connect()
    conn.execute(sa.text("CREATE TABLE assign_out (id TEXT, employee_ref TEXT)"))  # no mod_people at all
    src = _source({"assign": [("a1", HEX_A)]})
    with src.connect() as s_, pytest.raises(SoftParentUnavailable) as err:
        execute_transform(s_, conn, _spec("assign", "assign_out"))
    assert "OperationalError" in str(err.value)  # type only: database text could carry values
    assert _landed(conn, "assign_out") == []


def test_dry_run_lands_no_parents_so_it_does_not_guard() -> None:
    conn = _conn([])
    src = _source({"assign": [("a1", HEX_A)]})
    with src.connect() as s_:
        report = execute_transform(s_, conn, _spec("assign", "assign_out"), dry_run=True)
    assert report.complete and report.written == 1


def test_employees_are_ordered_before_the_payroll_specs_that_reference_them() -> None:
    employees = build_spec(
        source_table="employee",
        destination_table=EMPLOYEES,
        source_columns=("employee_id",),
        destination_columns=(DestinationColumn("id", nullable=False, has_default=False),),
    )
    assign = _spec("assign", "mod_payroll.employee_pay_assignments")
    calc = _spec("calc", "mod_payroll.payroll_calculations")
    tables = {
        name: sa.Table(
            name.rpartition(".")[2], sa.MetaData(), sa.Column("id", sa.String), schema=name.partition(".")[0]
        )
        for name in (EMPLOYEES, "mod_payroll.employee_pay_assignments", "mod_payroll.payroll_calculations")
    }
    assert destination_dependencies((assign,)) == {EMPLOYEES}
    assert destination_dependencies((employees,)) == frozenset()
    ordered = order_specs([calc, assign, employees], tables)
    assert ordered[0].destination_table == EMPLOYEES
    assert {s.destination_table for s in ordered[1:]} == {
        "mod_payroll.employee_pay_assignments",
        "mod_payroll.payroll_calculations",
    }


def test_a_child_is_skipped_by_name_when_the_employee_spec_is_not_running() -> None:
    employees = build_spec(
        source_table="employee",
        destination_table=EMPLOYEES,
        source_columns=("employee_id",),
        destination_columns=(DestinationColumn("id", nullable=False, has_default=False),),
    )
    assign = _spec("assign", "mod_payroll.employee_pay_assignments")
    tables = {
        name: sa.Table(
            name.rpartition(".")[2], sa.MetaData(), sa.Column("id", sa.String), schema=name.partition(".")[0]
        )
        for name in (EMPLOYEES, "mod_payroll.employee_pay_assignments")
    }
    kept, skipped = partition_parent_blocked([employees, assign], [assign], tables)
    assert kept == () and skipped == (assign,)
    kept, skipped = partition_parent_blocked([employees, assign], [employees, assign], tables)
    assert [s.destination_table for s in kept] == [employees.destination_table, assign.destination_table]
    assert skipped == ()


def test_build_spec_validates_soft_parents() -> None:
    with pytest.raises(ValueError, match="absent from destination"):
        _spec("assign", "assign_out", soft_parents={"no_such_column": EMPLOYEES})
    with pytest.raises(ValueError, match="unsafe SQL identifier"):
        _spec("assign", "assign_out", soft_parents={"employee_ref": "mod_people.employees; DROP"})
    # a rewritten column may be a soft parent (importer fix 6): the guard reads the value after the id-map
    rewritten = _spec("assign", "assign_out", fk_rewrites={"employee_ref": "some_map"})
    assert dict(rewritten.soft_parents) == {"employee_ref": EMPLOYEES}
    with pytest.raises(ValueError, match="mapped, inserted column"):
        _spec(
            "assign",
            "assign_out",
            renames={"id": "assign_id"},
            source_columns=("assign_id",),
            soft_parents={"employee_ref": EMPLOYEES},
        )


def test_the_payroll_pairings_declare_the_soft_parent() -> None:
    from erp_v2.importer.wave2 import WAVE2_PAIRINGS

    for destination in ("mod_payroll.employee_pay_assignments", "mod_payroll.payroll_calculations"):
        pairing = next(p for p in WAVE2_PAIRINGS if p.destination == destination)
        assert dict(pairing.soft_parents) == {"employee_ref": EMPLOYEES}


def test_a_missing_parent_is_named_before_the_lookup_that_follows_from_it() -> None:
    # Calculations of a refused assignment have no lookup entry either; they must still be named for the parent.
    conn = _conn([HEX_A])
    conn.execute(sa.text("ALTER TABLE calc_out ADD COLUMN assignment_id TEXT"))
    src = _source({"calc": [("c1", HEX_A), ("c2", HEX_GHOST), ("c3", HEX_A)]})
    spec = _spec(
        "calc",
        "calc_out",
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("employee_ref", nullable=True, has_default=False),
            DestinationColumn("assignment_id", nullable=True, has_default=False),
        ),
        lookups={"assignment_id": ("payroll_calculation", "id", "assignment_id")},
    )
    maps = {"payroll_calculation": {"c1": {"assignment_id": "as1"}}}  # c2 and c3 have no entry
    with src.connect() as s_:
        report = execute_transform(s_, conn, spec, id_maps=maps)
    reasons = {e.source_key: e.reason for e in report.exceptions}
    assert reasons["c2"] == f"foreign key parent absent in destination {EMPLOYEES} (soft_parent:employee_ref)"
    assert reasons["c3"].startswith("no payroll_calculation lookup entry")  # parent present: the lookup is the cause
    assert _landed(conn, "calc_out") == ["c1"]


def test_every_real_pairing_builds_a_spec_that_carries_its_declarations() -> None:
    """Regression for the TransformSpec / build_spec field mismatch: build EVERY real pairing through build_spec."""

    from erp_v2.importer.cli import _ALL_PAIRINGS, _destination_tables
    from erp_v2.importer.spec import TransformSpec
    from erp_v2.importer.waves36 import build_specs

    tables = _destination_tables()
    built = 0
    for pairing in _ALL_PAIRINGS:
        if pairing.source is None or pairing.destination not in tables:
            continue
        columns = {c.name for c in tables[pairing.destination].columns}
        columns |= set(pairing.renames.values())
        columns |= {entry.partition(":")[0] for entry in pairing.source_order}
        columns |= set(pairing.require_columns)
        if pairing.unique_winner is not None:
            columns |= set(pairing.unique_winner.keys) | {"created_at", "is_active"}
            columns |= {entry.partition(":")[0] for entry in pairing.unique_winner.order}
            if pairing.unique_winner.rank is not None:
                columns.add(pairing.unique_winner.rank[0])
        specs, _generated = build_specs((pairing,), {pairing.source: tuple(sorted(columns))}, tables)
        (spec,) = specs
        assert isinstance(spec, TransformSpec)
        assert spec.unique_winner == pairing.unique_winner, pairing.destination
        assert dict(spec.soft_parents) == dict(pairing.soft_parents), pairing.destination
        assert spec.require_columns == pairing.require_columns, pairing.destination
        built += 1
    assert built > 50
