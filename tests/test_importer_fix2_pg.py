"""Importer-fix PR 2 on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Closes the PR 1 review's L-4: the landing tests that were missing against the real tables and constraints.

* requisition, maintenance record and attendance request land through their real pairings, so each mapped value is
  judged by the real check constraint or enum; unmapped labels are named refusals;
* the soft-parent guard on a uuid parent (mod_people.employees) with a TEXT reference column, in every spelling;
* the lines of a losing invoice are refused (foreign-key guard) while the winner's lines land. This one uses
  throwaway destination tables with a real foreign key: the real supplier-invoice tables need the whole enrolment
  chain, and what is proven here is the executor mechanism (winner decided in the source, parent absent for its lines).

It also feeds real reports into the census, so the per-table check is proven on PostgreSQL types.

Source setup follows test_importer_fix1_pg.py: a throwaway schema per run, pairings' sources rewritten to it, a unique
tenant per run."""

from dataclasses import replace
from uuid import UUID, uuid4

import dotmac_assets.models as asset_models
import pytest
import sqlalchemy as sa
from dotmac_procurement.models import PurchaseRequisition
from sqlalchemy.orm import Session
from test_importer_fix1_pg import _seed_employee
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2 import fleet as fl
from erp_v2.hr.attendance import AttendanceRequest
from erp_v2.importer import census
from erp_v2.importer.e2 import E2_PAIRINGS, FLEET_PAIRINGS
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.spec import DestinationColumn, UniqueWinner, build_spec
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

ASSETS = asset_models.Base.metadata.tables["mod_assets.assets"]
REQUISITIONS = "mod_procurement.purchase_requisitions"

DEST_TABLES = {
    "hr_attendance_requests": AttendanceRequest.__table__,
    "fleet_maintenance_records": fl.MaintenanceRecord.__table__,
    REQUISITIONS: PurchaseRequisition.__table__,
}

LEGACY_COLUMNS = {
    "public.attendance_request": (
        "request_id",
        "organization_id",
        "employee_id",
        "from_date",
        "to_date",
        "half_day",
        "reason",
        "explanation",
        "status",
        "created_at",
        "updated_at",
    ),
    "public.maintenance_record": (
        "maintenance_id",
        "organization_id",
        "vehicle_id",
        "maintenance_type",
        "description",
        "scheduled_date",
        "completed_date",
        "status",
        "created_at",
        "updated_at",
    ),
    "public.purchase_requisition": (
        "requisition_id",
        "requisition_number",
        "requisition_date",
        "requester_id",
        "created_by_user_id",
        "urgency",
        "justification",
        "currency_code",
        "total_estimated_amount",
        "status",
        "created_at",
        "updated_at",
    ),
}

# (v1 status, landed v2 status or None when refused)
ATTENDANCE_REQUESTS = [
    ("DRAFT", "draft"),
    ("PENDING", "submitted"),
    ("APPROVED", "approved"),
    ("REJECTED", "rejected"),
    ("BOGUS", None),
    (None, None),
]
MAINTENANCE = [
    ("SCHEDULED", "scheduled"),
    ("IN_PROGRESS", "in_progress"),
    ("COMPLETED", "completed"),
    ("CANCELLED", "cancelled"),
    ("OVERDUE", None),
]
# (v1 status, v1 urgency, landed status, landed urgency); None = refused
REQUISITIONS_ROWS = [
    ("DRAFT", "NORMAL", "draft", "normal"),
    ("SUBMITTED", "URGENT", None, None),  # waiting for approval needs Starter's submit step: a named refusal
    ("BUDGET_VERIFIED", "NORMAL", None, None),
    ("APPROVED", "EMERGENCY", "approved", "emergency"),
    ("REJECTED", "NORMAL", "rejected", "normal"),
    ("CANCELLED", "NORMAL", "cancelled", "normal"),
    ("CONVERTED", "NORMAL", None, None),  # v2 `sourced` is not the same fact: a named refusal
    ("DRAFT", "ASAP", None, None),  # an urgency outside the closed map
]


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _uid(base: int, i: int) -> UUID:
    return UUID(int=base + i)


def _seed(engine) -> dict:
    tenant = uuid4()
    employee = _seed_employee(engine, tenant)
    asset = uuid4()
    with engine.begin() as c:
        c.execute(
            ASSETS.insert().values(
                id=asset,
                tenant_id=tenant,
                code=f"VEH-{tenant.hex[:8]}",
                name="Vehicle",
                kind="vehicle",
                state="in_service",
                condition="good",
            )
        )
    with Session(engine) as db:
        profile = fl.VehicleProfile(
            tenant_id=tenant, asset_id=asset, code="V1", registration_number=f"REG-{tenant.hex[:10]}"
        )
        db.add(profile)
        db.commit()
        return {"tenant": tenant, "employee": employee, "profile": profile.id}


def _create_source(c, schema: str, seeded: dict) -> None:
    tenant = seeded["tenant"]
    c.exec_driver_sql(f"CREATE SCHEMA {schema}")
    c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
    c.exec_driver_sql(
        "CREATE TABLE attendance_request (request_id uuid, organization_id uuid, employee_id uuid, from_date date, "
        "to_date date, half_day boolean, reason text, explanation text, status text, created_at timestamptz, "
        "updated_at timestamptz)"
    )
    c.exec_driver_sql(
        "CREATE TABLE maintenance_record (maintenance_id uuid, organization_id uuid, vehicle_id uuid, "
        "maintenance_type text, description text, scheduled_date date, completed_date date, status text, "
        "created_at timestamptz, updated_at timestamptz)"
    )
    c.exec_driver_sql(
        "CREATE TABLE purchase_requisition (requisition_id uuid, requisition_number text, requisition_date date, "
        "requester_id text, created_by_user_id text, urgency text, justification text, currency_code text, "
        "total_estimated_amount numeric, status text, created_at timestamptz, updated_at timestamptz)"
    )
    for i, (status, _landed) in enumerate(ATTENDANCE_REQUESTS):
        c.execute(
            sa.text(
                "INSERT INTO attendance_request VALUES (:i, :t, :e, '2026-03-02', '2026-03-03', false, 'reason', NULL, "
                ":s, now(), now())"
            ),
            dict(i=_uid(100, i), t=tenant, e=seeded["employee"], s=status),
        )
    for i, (status, _landed) in enumerate(MAINTENANCE):
        c.execute(
            sa.text(
                "INSERT INTO maintenance_record VALUES (:i, :t, :v, 'PREVENTIVE', 'Service', '2026-04-01', NULL, :s, "
                "now(), now())"
            ),
            dict(i=_uid(200, i), t=tenant, v=seeded["profile"], s=status),
        )
    for i, (status, urgency, _s, _u) in enumerate(REQUISITIONS_ROWS):
        c.execute(
            sa.text(
                "INSERT INTO purchase_requisition VALUES (:i, :n, '2026-05-01', 'requester', 'creator', :u, "
                "'justification', 'NGN', 1000, :s, now(), now())"
            ),
            dict(i=_uid(300, i), n=f"PR-{i}", u=urgency, s=status),
        )


def _land(engine) -> dict:
    seeded = _seed(engine)
    tenant = seeded["tenant"]
    schema = f"fix2_{uuid4().hex[:12]}"
    wanted = ("hr_attendance_requests", "fleet_maintenance_records", REQUISITIONS)
    pairings = [
        replace(p, source=f"{schema}.{p.source.rpartition('.')[2]}")
        for p in (*E2_PAIRINGS, *FLEET_PAIRINGS, *ALL_WAVE_PAIRINGS)
        if p.destination in wanted
    ]
    columns = {f"{schema}.{name.rpartition('.')[2]}": cols for name, cols in LEGACY_COLUMNS.items()}
    specs, _generated = build_specs(pairings, columns, DEST_TABLES)
    assert len(specs) == 3
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    with engine.begin() as c:
        _create_source(c, schema, seeded)
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, c)
            reports = {}
            # CHECK 2 must not depend on the code under test: plain SQL counts of the real destination tables, taken
            # here (not via census.destination_counts), before and after the landing.
            counted = {spec.destination_table: spec.destination_table for spec in specs}

            def raw_counts() -> dict[str, int]:
                return {
                    name: c.execute(
                        sa.text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),  # noqa: S608
                        dict(t=tenant),
                    ).scalar_one()
                    for name, table in counted.items()
                }

            before = raw_counts()
            snapshot = {k: v for k, v in census.snapshot_counts(src).items() if k.startswith(f"{schema}.")}
            for spec in specs:
                reports[spec.destination_table] = execute_transform(
                    src, c, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": tenant}
                )
            # the real run walks draft-first documents to their final word right after the landing (transitions.py)
            run_transitions(src, c, tuple(specs))
            after = raw_counts()
            tid = dict(t=tenant)

            def rows(sql):
                return c.execute(sa.text(sql), tid).all()

            landed = {
                "attendance": dict(rows("SELECT id, status FROM hr_attendance_requests WHERE tenant_id = :t")),
                "maintenance": dict(rows("SELECT id, status FROM fleet_maintenance_records WHERE tenant_id = :t")),
                "requisitions": {
                    r[0]: (r[1], r[2])
                    for r in rows(
                        "SELECT id, CAST(status AS text), urgency FROM mod_procurement.purchase_requisitions "
                        "WHERE tenant_id = :t"
                    )
                },
            }
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    return {
        "reports": reports,
        "landed": landed,
        "schema": schema,
        "before": before,
        "after": after,
        "snapshot": snapshot,
    }


@pytest.fixture(scope="module")
def landed_world(engine):
    return _land(engine)


def _reasons(report) -> dict[str, str]:
    return {e.source_key: e.reason for e in report.exceptions}


def test_attendance_requests_land_through_the_real_status_check(landed_world) -> None:
    expected = {_uid(100, i): landed for i, (_status, landed) in enumerate(ATTENDANCE_REQUESTS) if landed}
    assert landed_world["landed"]["attendance"] == expected
    report = landed_world["reports"]["hr_attendance_requests"]
    assert report.read == len(ATTENDANCE_REQUESTS) and report.written == len(expected)
    reasons = _reasons(report)
    assert set(reasons) == {str(_uid(100, i)) for i, (_s, landed) in enumerate(ATTENDANCE_REQUESTS) if landed is None}
    assert set(reasons.values()) == {"transform_queue:attendance_request_status_unmapped"}


def test_maintenance_records_land_through_the_real_status_check(landed_world) -> None:
    expected = {_uid(200, i): landed for i, (_status, landed) in enumerate(MAINTENANCE) if landed}
    assert landed_world["landed"]["maintenance"] == expected
    reasons = _reasons(landed_world["reports"]["fleet_maintenance_records"])
    assert reasons == {str(_uid(200, 4)): "transform_queue:maintenance_record_status_unmapped"}


def test_requisitions_land_with_mapped_status_and_urgency(landed_world) -> None:
    expected = {
        _uid(300, i): (status, urgency)
        for i, (_a, _b, status, urgency) in enumerate(REQUISITIONS_ROWS)
        if status is not None
    }
    assert landed_world["landed"]["requisitions"] == expected
    reasons = _reasons(landed_world["reports"][REQUISITIONS])
    assert reasons == {
        str(_uid(300, 1)): "transform_queue:requisition_submit_step_unavailable",
        str(_uid(300, 2)): "transform_queue:requisition_submit_step_unavailable",
        str(_uid(300, 6)): "transform_queue:purchase_requisition_status_unmapped",
        str(_uid(300, 7)): "transform_queue:purchase_requisition_urgency_unmapped",
    }


def test_the_census_balances_the_real_landings_against_independent_counts(landed_world) -> None:
    schema = landed_world["schema"]
    reports = list(landed_world["reports"].values())
    # snapshot_counts ran on PostgreSQL types; the spec's own pre-read count must agree with it
    assert landed_world["snapshot"] == {
        f"{schema}.attendance_request": len(ATTENDANCE_REQUESTS),
        f"{schema}.maintenance_record": len(MAINTENANCE),
        f"{schema}.purchase_requisition": len(REQUISITIONS_ROWS),
    }
    assert {r.source_table: r.source_total for r in reports} == landed_world["snapshot"]
    # the destination moved by exactly what plain SQL says, and by exactly what the reports claim
    assert landed_world["before"] == dict.fromkeys(landed_world["before"], 0)
    assert landed_world["after"] == {r.destination_table: r.written for r in reports}
    section = census.build_table_census(
        paid_claims_payable=0,
        walk_incomplete=0,
        apply=True,
        snapshot=landed_world["snapshot"],
        reports=reports,
        skipped=(),
        generated_destinations=(),
        destination_before=landed_world["before"],
        destination_after=landed_world["after"],
        named_tables={},
        landed_values={"checked": [], "unreadable": [], "unavailable": []},
    )
    assert section["failures"]["check1_unbalanced"] == [] and section["proven"] is True
    by_destination = {e["destination_table"]: e for e in section["entries"]}
    assert by_destination[REQUISITIONS]["refused"] == {
        "transform_queue:requisition_submit_step_unavailable": 2,
        "transform_queue:purchase_requisition_status_unmapped": 1,
        "transform_queue:purchase_requisition_urgency_unmapped": 1,
    }
    # a destination that does not match the plain counts is caught (the check is not self-proving)
    tampered = dict(landed_world["after"], hr_attendance_requests=landed_world["after"]["hr_attendance_requests"] + 1)
    broken = census.build_table_census(
        paid_claims_payable=0,
        walk_incomplete=0,
        apply=True,
        snapshot=landed_world["snapshot"],
        reports=reports,
        skipped=(),
        generated_destinations=(),
        destination_before=landed_world["before"],
        destination_after=tampered,
        named_tables={},
    )
    assert broken["failures"]["check2_unbalanced"] == ["hr_attendance_requests"] and broken["proven"] is False


# --- the soft-parent guard, uuid parent with a text reference -------------------------------------------------------


def test_soft_parent_guard_on_a_uuid_parent_with_a_text_reference(engine) -> None:
    schema = f"fix2s_{uuid4().hex[:12]}"
    tenant = uuid4()
    employee = _seed_employee(engine, tenant)  # mod_people.employees.id is a uuid column
    ghost = uuid4()
    refs = {
        "dashed": str(employee),
        "hex": employee.hex,
        "ghost": str(ghost),
        "none": None,
    }
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"CREATE TABLE {schema}.assign (assign_id text, employee_id text)")
        c.exec_driver_sql(f"CREATE TABLE {schema}.assign_out (id text, employee_ref text)")
        for key, ref in refs.items():
            c.execute(sa.text(f"INSERT INTO {schema}.assign VALUES (:k, :e)"), dict(k=key, e=ref))  # noqa: S608
    spec = build_spec(
        source_table=f"{schema}.assign",
        destination_table=f"{schema}.assign_out",
        source_columns=("assign_id", "employee_id"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("employee_ref", nullable=True, has_default=False),
        ),
        renames={"id": "assign_id", "employee_ref": "employee_id"},
        soft_parents={"employee_ref": "mod_people.employees"},
    )
    try:
        with engine.connect() as src, engine.begin() as c:
            report = execute_transform(src, c, spec)
            landed = {r[0] for r in c.execute(sa.text(f"SELECT id FROM {schema}.assign_out"))}  # noqa: S608
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    assert landed == {"dashed", "hex", "none"}  # either spelling of a present parent passes, and NULL passes
    (exc,) = report.exceptions
    assert exc.source_key == "ghost" and exc.column == "employee_ref"
    assert exc.reason == ("foreign key parent absent in destination mod_people.employees (soft_parent:employee_ref)")
    assert report.written == 3 and report.refused == 1 and report.source_total == 4


# --- the lines of a losing invoice -----------------------------------------------------------------------------------


def test_the_lines_of_a_losing_invoice_are_refused_and_the_winners_lines_land(engine) -> None:
    schema = f"fix2w_{uuid4().hex[:12]}"
    supplier = uuid4()
    paid, draft, lone = uuid4(), uuid4(), uuid4()
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(
            f"CREATE TABLE {schema}.src_inv (invoice_id uuid, supplier_id uuid, supplier_invoice_number text, "
            "status text, created_at timestamptz)"
        )
        c.exec_driver_sql(f"CREATE TABLE {schema}.src_line (line_id uuid, invoice_id uuid, amount numeric)")
        c.exec_driver_sql(
            f"CREATE TABLE {schema}.dst_inv (id uuid PRIMARY KEY, supplier_id uuid, supplier_invoice_number text, "
            "status text)"
        )
        c.exec_driver_sql(
            f"CREATE TABLE {schema}.dst_line (id uuid PRIMARY KEY, invoice_id uuid REFERENCES {schema}.dst_inv (id), "
            "amount numeric)"
        )
        invoices = [
            (paid, "N1", "PAID", "2026-02-01"),
            (draft, "N1", "DRAFT", "2025-12-01"),  # older, but the paid copy wins by rank
            (lone, "N2", "DRAFT", "2026-01-01"),
        ]
        for inv, number, status, created in invoices:
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.src_inv VALUES (:i, :s, :n, :st, CAST(:c AS timestamptz))"  # noqa: S608
                ),
                dict(i=inv, s=supplier, n=number, st=status, c=created),
            )
        lines = [(1, paid), (2, draft), (3, draft), (4, lone)]
        for n, inv in lines:
            c.execute(
                sa.text(f"INSERT INTO {schema}.src_line VALUES (:l, :i, 10)"),  # noqa: S608
                dict(l=_uid(900, n), i=inv),
            )
    invoice_spec = build_spec(
        source_table=f"{schema}.src_inv",
        destination_table=f"{schema}.dst_inv",
        source_columns=("invoice_id", "supplier_id", "supplier_invoice_number", "status", "created_at"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("supplier_id", nullable=True, has_default=False),
            DestinationColumn("supplier_invoice_number", nullable=True, has_default=False),
            DestinationColumn("status", nullable=True, has_default=False),
        ),
        renames={"id": "invoice_id"},
        unique_winner=UniqueWinner(
            constraint="uq_test_supplier_document",
            keys=("supplier_id", "supplier_invoice_number"),
            rank=("status", ("PAID", "DRAFT")),
            order=("created_at:asc", "invoice_id:asc"),
        ),
    )
    line_spec = build_spec(
        source_table=f"{schema}.src_line",
        destination_table=f"{schema}.dst_line",
        source_columns=("line_id", "invoice_id", "amount"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("invoice_id", nullable=True, has_default=False),
            DestinationColumn("amount", nullable=True, has_default=False),
        ),
        renames={"id": "line_id"},
    )
    try:
        with engine.connect() as src, engine.begin() as c:
            invoice_report = execute_transform(src, c, invoice_spec)
            line_report = execute_transform(src, c, line_spec)
            counts_after = {
                "inv": c.execute(sa.text(f"SELECT count(*) FROM {schema}.dst_inv")).scalar_one(),  # noqa: S608
                "line": c.execute(sa.text(f"SELECT count(*) FROM {schema}.dst_line")).scalar_one(),  # noqa: S608
            }
            invoices_landed = {r[0] for r in c.execute(sa.text(f"SELECT id FROM {schema}.dst_inv"))}  # noqa: S608
            lines_landed = {r[0] for r in c.execute(sa.text(f"SELECT id FROM {schema}.dst_line"))}  # noqa: S608
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    assert invoices_landed == {paid, lone}
    assert _reasons(invoice_report) == {str(draft): "duplicate_key_superseded:uq_test_supplier_document"}
    assert lines_landed == {_uid(900, 1), _uid(900, 4)}
    line_reasons = _reasons(line_report)
    assert set(line_reasons) == {str(_uid(900, 2)), str(_uid(900, 3))}
    for reason in line_reasons.values():
        assert reason.startswith(f"foreign key parent absent in destination {schema}.dst_inv (")
    assert line_report.written == 2 and line_report.refused == 2

    section = census.build_table_census(
        paid_claims_payable=0,
        walk_incomplete=0,
        apply=True,
        snapshot={f"{schema}.src_inv": 3, f"{schema}.src_line": 4},
        reports=[invoice_report, line_report],
        skipped=(),
        generated_destinations=(),
        destination_before={f"{schema}.dst_inv": 0, f"{schema}.dst_line": 0},
        destination_after={f"{schema}.dst_inv": counts_after["inv"], f"{schema}.dst_line": counts_after["line"]},
        named_tables={},
        landed_values={"checked": [], "unreadable": [], "unavailable": []},
    )
    assert section["proven"] is True
    by_source = {e["source_table"]: e for e in section["entries"]}
    assert by_source[f"{schema}.src_inv"]["refused"] == {"duplicate_key_superseded:uq_test_supplier_document": 1}
    assert by_source[f"{schema}.src_line"]["refused_rows"] == 2
