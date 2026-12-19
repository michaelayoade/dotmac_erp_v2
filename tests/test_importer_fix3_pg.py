"""Importer fix 3 on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

* M1: the migrated `ck_hr_cases_severity` takes `moderate` and still refuses an unknown severity;
* M2 + M3: assets land through the real pairing (state map, assumed condition) and the vehicle register entries are
  minted and linked, so a vehicle profile lands against the real asset foreign key and its unique asset;
* M4: parties and their person rows land from `public.people` with a NULL email, including a person the old
  projection never held and a stale active flag.

Source setup follows test_importer_fix1_pg.py: a throwaway schema per run, pairings' sources rewritten to it, a unique
tenant per run, a source connection whose search_path carries the schema."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_assets.models import Base as AssetsBase
from dotmac_kernel.models import Party, PartyPerson, Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2 import fleet as fl
from erp_v2.hr.discipline import DisciplinaryCase
from erp_v2.importer.e2 import FLEET_PAIRINGS
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.minting import MintContext
from erp_v2.importer.wave2 import WAVE2_PAIRINGS
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

ASSETS = AssetsBase.metadata.tables["mod_assets.assets"]

ASSET_COLUMNS = (
    "asset_id",
    "organization_id",
    "asset_number",
    "asset_name",
    "category_id",
    "status",
    "serial_number",
    "barcode",
    "acquisition_date",  # the pairing renames acquired_on <- acquisition_date; a declared rename needs its source
)
VEHICLE_COLUMNS = (
    "vehicle_id",
    "organization_id",
    "vehicle_code",
    "registration_number",
    "vin",
    "make",
    "model",
    "status",
    "gps_device_id",
)
PEOPLE_COLUMNS = (
    "id",
    "organization_id",
    "first_name",
    "last_name",
    "display_name",
    "email",
    "is_active",
    "created_at",
    "updated_at",
)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_tenant(engine, tenant: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix3"))
        db.commit()


def _with_source(engine, schema: str, ddl: tuple[str, ...]):
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for statement in ddl:
            c.exec_driver_sql(statement)


# --- M1 --------------------------------------------------------------------------------------------------------------


def test_the_migrated_severity_check_takes_moderate_and_refuses_the_unknown(engine) -> None:
    with engine.connect() as c:
        definition = c.execute(
            sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_hr_cases_severity'")
        ).scalar_one()
        versions = {r[0] for r in c.execute(sa.text("SELECT version_num FROM alembic_version"))}
    assert "moderate" in definition and "gross" in definition
    assert "e2_0042_case_severity_moderate" in versions
    check = next(
        c for c in DisciplinaryCase.__table__.constraints if getattr(c, "name", None) == "ck_hr_cases_severity"
    )
    assert "moderate" in str(check.sqltext)  # the model and the migrated database agree


# --- M2 + M3 ---------------------------------------------------------------------------------------------------------


def test_assets_land_with_state_and_condition_and_vehicles_get_register_entries(engine) -> None:
    tenant, schema = uuid4(), f"fix3a_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    ids = {n: uuid4() for n in ("a_use", "a_faulty", "a_bogus", "v_match", "v_nomatch", "cat")}
    _with_source(
        engine,
        schema,
        (
            "CREATE TABLE asset_category (category_id uuid, category_code text)",
            "CREATE TABLE asset (asset_id uuid, organization_id uuid, asset_number text, asset_name text, "
            "category_id uuid, status text, serial_number text, barcode text, acquisition_date date)",
            "CREATE TABLE asset_assignment (asset_id uuid, issued_on date, returned_on date, "
            "condition_on_issue text, condition_on_return text)",
            "CREATE TABLE vehicle (vehicle_id uuid, organization_id uuid, vehicle_code text, "
            "registration_number text, vin text, make text, model text, status text, gps_device_id text, "
            "ownership_type text)",
        ),
    )
    with engine.begin() as c:
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        c.execute(sa.text("INSERT INTO asset_category VALUES (:c, 'LAPTOP')"), {"c": ids["cat"]})
        for key, status, serial in (
            ("a_use", "IN_USE", "VIN-A1"),
            ("a_faulty", "FAULTY", None),
            ("a_bogus", "BOGUS", None),
        ):
            c.execute(
                sa.text("INSERT INTO asset VALUES (:i, :t, :n, :n, :c, :s, :v, NULL, DATE '2026-01-05')"),
                {"i": ids[key], "t": tenant, "n": key.upper(), "c": ids["cat"], "s": status, "v": serial},
            )
        for key, vin, ownership in (("v_match", "vin-a1", "OWNED"), ("v_nomatch", None, "LEASED")):
            c.execute(
                sa.text("INSERT INTO vehicle VALUES (:i, :t, :n, :r, :v, 'Make', 'Model', 'ACTIVE', NULL, :o)"),
                {
                    "i": ids[key],
                    "t": tenant,
                    "n": key.upper(),
                    "r": f"REG-{key}-{tenant.hex[:6]}",
                    "v": vin,
                    "o": ownership,
                },
            )
    wanted = {"mod_assets.assets", "fleet_vehicle_profiles"}
    pairings = [
        replace(p, source=f"{schema}.{p.source.rpartition('.')[2]}")
        for p in (*ALL_WAVE_PAIRINGS, *FLEET_PAIRINGS)
        if p.destination in wanted
    ]
    columns = {f"{schema}.asset": ASSET_COLUMNS, f"{schema}.vehicle": VEHICLE_COLUMNS}
    dest = {"mod_assets.assets": ASSETS, "fleet_vehicle_profiles": fl.VehicleProfile.__table__}
    specs, _generated = build_specs(pairings, columns, dest)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    by_dest = {s.destination_table: s for s in specs}
    ctx = MintContext(tenant_id=tenant, occurred_at=datetime(2026, 12, 19, tzinfo=timezone.utc))
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, c, mint_context=ctx)
            reports = {}
            for name in ("mod_assets.assets", "fleet_vehicle_profiles"):  # assets first: the VIN link reads them
                spec = by_dest[name]
                reports[name] = execute_transform(
                    src, c, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": tenant}
                )
            landed_assets = {
                r[0]: tuple(r[1:])
                for r in c.execute(
                    sa.text(
                        "SELECT code, state, condition, kind, serial_number FROM mod_assets.assets WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                )
            }
            profiles = {
                r[0]: r[1]
                for r in c.execute(
                    sa.text("SELECT code, asset_id FROM fleet_vehicle_profiles WHERE tenant_id = :t"), {"t": tenant}
                )
            }
            asset_ids = {r[0]: r[1] for r in c.execute(sa.text("SELECT code, id FROM mod_assets.assets"))}
            mint = maps.mint("vehicle_assets")
            assumptions = maps.assumptions()
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")

    assert reports["mod_assets.assets"].written == 2
    assert {e.source_key: e.reason for e in reports["mod_assets.assets"].exceptions} == {
        str(ids["a_bogus"]): "transform_queue:asset_state_unmapped"
    }
    # state through the closed map; condition assumed (M2): good, and damaged for the faulty one
    assert landed_assets["A_USE"][:2] == ("in_service", "good")
    assert landed_assets["A_FAULTY"][:2] == ("out_of_service", "damaged")
    assert "A_BOGUS" not in landed_assets
    assert assumptions["asset_condition"] == {
        "asset_condition_from_evidence": 0,
        "asset_condition_assumed_good": 2,  # counted over the source assets: the refused one included
        "asset_condition_assumed_damaged": 1,
    }
    # M3: the vehicle with an exact VIN match links to that asset; the other got a register entry
    assert mint.refused is None and mint.created == 1 and mint.tables == {"mod_assets.assets": 1}
    assert landed_assets["V_NOMATCH"] == ("in_service", "good", "VEHICLE", None)
    assert mint.details["vehicle_asset_not_owned"] == 1  # LEASED: minted, but counted (review M-2)
    with engine.connect() as check:  # the exclusion marker is on the real row
        marked = check.execute(
            sa.text("SELECT source_ref, description FROM mod_assets.assets WHERE code = 'V_NOMATCH'")
        ).one()
    assert marked[0].startswith("legacy-vehicle:") and "not a v1 fixed asset" in marked[1]
    assert reports["fleet_vehicle_profiles"].written == 2 and reports["fleet_vehicle_profiles"].exceptions == []
    assert profiles["V_MATCH"] == asset_ids["A_USE"] and profiles["V_NOMATCH"] == asset_ids["V_NOMATCH"]


# --- M4 --------------------------------------------------------------------------------------------------------------


def test_parties_land_from_people_with_a_null_email_and_v1_active_flags(engine) -> None:
    tenant, schema = uuid4(), f"fix3p_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    people = {n: uuid4() for n in ("active", "resigned", "nameless")}
    _with_source(
        engine,
        schema,
        (
            "CREATE TABLE people (id uuid, organization_id uuid, first_name text, last_name text, "
            "display_name text, email text, is_active boolean, created_at timestamptz, updated_at timestamptz)",
        ),
    )
    with engine.begin() as c:
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for key, first, last, display, active in (
            ("active", " Ada ", "Test", "Ada T", True),
            ("resigned", "Bo", "Test", "", False),  # blank display name: first + last; inactive in v1
            ("nameless", "", "", "", True),  # nothing to project: a named refusal
        ):
            c.execute(
                sa.text("INSERT INTO people VALUES (:i, :t, :f, :l, :d, :e, :a, now(), now())"),
                {
                    "i": people[key],
                    "t": tenant,
                    "f": first,
                    "l": last,
                    "d": display,
                    "e": f"{key}@example.test",
                    "a": active,
                },
            )
    pairings = [
        replace(p, source=f"{schema}.people") for p in WAVE2_PAIRINGS if p.destination in {"parties", "party_persons"}
    ]
    dest = {"parties": Party.__table__, "party_persons": PartyPerson.__table__}
    specs, _generated = build_specs(pairings, {f"{schema}.people": PEOPLE_COLUMNS}, dest)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, c)
            reports = {
                s.destination_table: execute_transform(
                    src, c, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
            parties = {
                r[0]: tuple(r[1:])
                for r in c.execute(
                    sa.text("SELECT id, display_name, email, is_active, party_type FROM parties WHERE tenant_id = :t"),
                    {"t": tenant},
                )
            }
            persons = {
                r[0]: tuple(r[1:])
                for r in c.execute(
                    sa.text(
                        "SELECT party_id, first_name, last_name FROM party_persons "
                        "WHERE party_id IN (SELECT id FROM parties WHERE tenant_id = :t)"
                    ),
                    {"t": tenant},
                )
            }
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    assert parties == {
        people["active"]: ("Ada T", None, True, "person"),
        people["resigned"]: ("Bo Test", None, False, "person"),
    }
    assert persons == {people["active"]: ("Ada", "Test"), people["resigned"]: ("Bo", "Test")}
    for report in reports.values():
        assert {e.source_key: e.reason for e in report.exceptions} == {
            str(people["nameless"]): "transform_queue:person_party_projection_refused"
        }


def test_the_downgrade_refuses_while_a_moderate_case_exists_and_the_database_refuses_unknown_severity(engine) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from test_importer_fix1_pg import _seed_employee

    from erp_v2.migrations.versions import e2_0042_case_severity_moderate as migration

    tenant = uuid4()
    employee = _seed_employee(engine, tenant)

    def case(severity: str) -> dict:
        return {"i": uuid4(), "t": tenant, "n": f"C-{uuid4().hex[:10]}", "e": employee, "s": severity}

    insert = sa.text(
        "INSERT INTO hr_disciplinary_cases (id, tenant_id, number, employee_id, violation_type, severity, subject, "
        "reported_date, status) VALUES (:i, :t, :n, :e, 'Lateness', :s, 'subject', DATE '2026-02-01', 'reported')"
    )
    with engine.connect() as c:
        outer = c.begin()
        try:
            c.execute(insert, case("moderate"))  # the widened check takes it
            with pytest.raises(sa.exc.IntegrityError), c.begin_nested():
                c.execute(insert, case("bogus"))  # and still refuses an unknown severity
            with Operations.context(MigrationContext.configure(c)):
                with pytest.raises(RuntimeError, match="refusing to downgrade"), c.begin_nested():
                    migration.downgrade()
        finally:
            outer.rollback()
