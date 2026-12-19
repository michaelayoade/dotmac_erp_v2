"""Importer fix 5 on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

* M-2: the execute step pins the destination session to UTC, so a v1 project date lands as 00:00 UTC whatever the
  session time zone was (Africa/Lagos here: without the pin, midnight there is 23:00 UTC the day before);
* projects, tickets and stock items land through the real pairings and the closed maps, and the landed-value check
  runs once clean and once with a word the owning module cannot read, and counts a STANDARD_COST item with no cost.

Source setup follows test_importer_fix3_pg.py: a throwaway schema per run, pairings' sources rewritten to it, a unique
tenant per run, a source connection whose search_path carries the schema."""

from dataclasses import replace
from datetime import datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.landed_vocabulary import check_landed_values
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

SOURCES = {
    "public.project": (
        "project_id",
        "organization_id",
        "project_code",
        "project_name",
        "description",
        "start_date",
        "end_date",
        "status",
        "project_priority",
    ),
    "public.ticket": (
        "ticket_id",
        "organization_id",
        "ticket_number",
        "subject",
        "description",
        "status",
        "priority",
    ),
    "public.item": (
        "item_id",
        "organization_id",
        "item_code",
        "item_name",
        "description",
        "base_uom",
        "costing_method",
        "standard_cost",
        "currency_code",
        "track_lots",
        "track_serial_numbers",
        "is_active",
    ),
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_tenant(engine, tenant: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix5"))
        db.commit()


def test_projects_tickets_items_land_in_utc_and_the_landed_check_sees_a_bad_word(engine) -> None:
    tenant, schema = uuid4(), f"fix5_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    # The tenant column of every destination row comes from the source row's organisation id, so the source rows must
    # carry the tenant's own id (a random one has no tenants row and fails the tenant foreign key).
    org = tenant
    proj, tkt_open, tkt_replied, item_ok, item_std = (uuid4() for _ in range(5))
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        c.exec_driver_sql(
            "CREATE TABLE project (project_id uuid, organization_id uuid, project_code text, project_name text, "
            "description text, start_date date, end_date date, status text, project_priority text)"
        )
        c.exec_driver_sql(
            "CREATE TABLE ticket (ticket_id uuid, organization_id uuid, ticket_number text, subject text, "
            "description text, status text, priority text)"
        )
        c.exec_driver_sql(
            "CREATE TABLE item (item_id uuid, organization_id uuid, item_code text, item_name text, "
            "description text, base_uom text, costing_method text, standard_cost numeric, currency_code text, "
            "track_lots boolean, track_serial_numbers boolean, is_active boolean)"
        )
        c.execute(
            sa.text(
                "INSERT INTO project VALUES "
                "(:i, :o, 'P-1', 'Fibre', 'd', '2026-03-05', '2026-06-30', 'PLANNING', 'HIGH')"
            ),
            {"i": proj, "o": org},
        )
        for key, number, status, priority in (
            (tkt_open, "T-1", "OPEN", "LOW"),
            (tkt_replied, "T-2", "REPLIED", "URGENT"),
        ):
            c.execute(
                sa.text("INSERT INTO ticket VALUES (:i, :o, :n, 'Subject', 'd', :s, :p)"),
                {"i": key, "o": org, "n": number, "s": status, "p": priority},
            )
        for key, code, method, cost in ((item_ok, "I-1", "FIFO", None), (item_std, "I-2", "STANDARD_COST", None)):
            c.execute(
                sa.text("INSERT INTO item VALUES (:i, :o, :c, 'Cable', 'd', 'm', :m, :s, 'NGN', false, false, true)"),
                {"i": key, "o": org, "c": code, "m": method, "s": cost},
            )
    tables = cli._destination_tables()
    pairings = [
        replace(p, source=f"{schema}.{p.source.partition('.')[2]}") for p in ALL_WAVE_PAIRINGS if p.source in SOURCES
    ]
    columns = {f"{schema}.{name.partition('.')[2]}": cols for name, cols in SOURCES.items()}
    specs, _generated = build_specs(pairings, columns, tables)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    dest = engine.connect()
    try:
        # A session that is NOT in UTC: the control shows the hazard the pin removes.
        dest.execute(sa.text("SET TIME ZONE 'Africa/Lagos'"))
        dest.commit()
        control = dest.execute(sa.text("SELECT ('2026-03-05'::date)::timestamptz AT TIME ZONE 'UTC'")).scalar_one()
        assert control == datetime(2026, 3, 4, 23, 0)  # midnight in Lagos is the previous evening in UTC
        cli._set_destination_utc(dest)
        assert dest.execute(sa.text("SHOW TIME ZONE")).scalar_one() == "UTC"
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                s.destination_table: execute_transform(
                    src, dest, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
        for report in reports.values():
            assert not report.exceptions, [(e.source_key, e.reason) for e in report.exceptions]
        landed = {
            r[0]: r[1:]
            for r in dest.execute(
                sa.text(
                    "SELECT code, status, priority, starts_at AT TIME ZONE 'UTC', due_at AT TIME ZONE 'UTC' "
                    "FROM mod_projects.projects WHERE tenant_id = :t"
                ),
                {"t": tenant},
            )
        }
        assert landed == {"P-1": ("planned", "high", datetime(2026, 3, 5), datetime(2026, 6, 30))}
        statuses = dict(
            dest.execute(
                sa.text("SELECT number, status FROM mod_tkt.tickets WHERE tenant_id = :t"), {"t": tenant}
            ).all()
        )
        assert statuses == {"T-1": "open", "T-2": "open"}  # ruling: REPLIED lands as open
        methods = dict(
            dest.execute(
                sa.text("SELECT sku, costing_method FROM mod_inventory.items WHERE tenant_id = :t"), {"t": tenant}
            ).all()
        )
        assert methods == {"I-1": "fifo", "I-2": "standard_cost"}

        # The landed check: every vocabulary table exists in the real metadata, nothing is unreadable, and the one
        # standard-cost item without a cost is counted (not refused).
        clean = check_landed_values(dest, tables, tenant.hex)
        assert clean["unavailable"] == [] and clean["unreadable"] == []
        assert clean["item_standard_cost_missing"] == 1

        # A word the module cannot read (a raw v1 word) is found, counted, and never named.
        dest.execute(sa.text("UPDATE mod_projects.projects SET status = 'ACTIVE' WHERE tenant_id = :t"), {"t": tenant})
        dirty = check_landed_values(dest, tables, tenant.hex)
        assert dirty["unreadable"] == ["mod_projects.projects.status"]
        entry = next(
            e for e in dirty["checked"] if (e["destination_table"], e["column"]) == ("mod_projects.projects", "status")
        )
        assert entry["unreadable_rows"] == 1 and entry["unreadable_words"] == 1
        assert "ACTIVE" not in repr(dirty)
    finally:
        dest.rollback()
        dest.execute(sa.text("RESET TIME ZONE"))
        dest.commit()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
