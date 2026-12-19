"""Importer fix 7 (asset register WITHOUT values) on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the
shared fixture).

Lands v1 assets and their assignments through the REAL pairings against the migrated destination, so every value is
judged by the real constraints and the real foreign keys:

* every NOT NULL column and every foreign key of the two landed tables is accounted for by the pairings (walked against
  the real schema, not a copy of it), and the register has no column that could hold a value;
* assets land with state, kind, condition, serial, tag and site; a shared serial is withheld from both assets (the
  destination's own unique key would have refused the second); a blank or unknown word is a named refusal;
* assignments land through closed maps; two active assignments for one asset are refused by name (the destination's
  one-active index would have refused the second); the transfer link is set after all assignments landed;
* NO book, depreciation line, accounting event, consequence or journal row exists for the tenant afterwards, and the
  v1 value columns are counted as waiting for Finance's signed list;
* the reconciliation balances, and the landed-value check finds every word readable.

Source setup follows test_importer_fix6_pg.py: a throwaway schema per run, the pairings' sources rewritten to it, a
unique tenant per run, a source connection whose search_path carries the schema."""

from dataclasses import replace
from datetime import date
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyPerson, PartyType, Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import asset_register as ar
from erp_v2.importer import census, cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.landed_vocabulary import check_landed_values
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

ASSETS = "mod_assets.assets"
ASSIGNMENTS = "mod_assets.asset_assignments"

SOURCES = {
    "public.asset": (
        "asset_id",
        "organization_id",
        "asset_number",
        "asset_name",
        "description",
        "category_id",
        "location_id",
        "custodian_employee_id",
        "acquisition_date",
        "acquisition_cost",
        "functional_currency_cost",
        "depreciation_start_date",
        "accumulated_depreciation",
        "net_book_value",
        "status",
        "serial_number",
        "barcode",
        "manufacturer",
        "model",
        "parent_asset_id",
        "created_at",
        "updated_at",
    ),
    "public.asset_assignment": (
        "assignment_id",
        "organization_id",
        "asset_id",
        "employee_id",
        "issued_on",
        "expected_return_date",
        "returned_on",
        "status",
        "condition_on_issue",
        "condition_on_return",
        "notes",
        "transfer_from_assignment_id",
        "created_at",
        "updated_at",
    ),
    "public.depreciation_run": (
        "run_id",
        "organization_id",
        "fiscal_period_id",
        "run_number",
        "status",
        "assets_processed",
        "total_depreciation",
    ),
}
SOURCE_DDL = {
    "asset": (
        "asset_id uuid, organization_id uuid, asset_number text, asset_name text, description text, category_id uuid, "
        "location_id uuid, custodian_employee_id uuid, acquisition_date date, acquisition_cost numeric(20,6), "
        "functional_currency_cost numeric(20,6), depreciation_start_date date, accumulated_depreciation numeric(20,6), "
        "net_book_value numeric(20,6), status text, serial_number text, barcode text, manufacturer text, model text, "
        "parent_asset_id uuid, created_at timestamptz, updated_at timestamptz"
    ),
    "asset_assignment": (
        "assignment_id uuid, organization_id uuid, asset_id uuid, employee_id uuid, issued_on date, "
        "expected_return_date date, returned_on date, status text, condition_on_issue text, condition_on_return text, "
        "notes text, transfer_from_assignment_id uuid, created_at timestamptz, updated_at timestamptz"
    ),
    "depreciation_run": (
        "run_id uuid, organization_id uuid, fiscal_period_id uuid, run_number text, status text, "
        "assets_processed int, total_depreciation numeric(20,6)"
    ),
    "asset_category": "category_id uuid, category_code text",
    "employee": "employee_id uuid, person_id uuid",
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_tenant(engine, tenant: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix7"))
        db.commit()


def _specs(schema: str):
    """The real pairings of assets and assignments, in landing order, over the throwaway schema."""

    order = (
        ("mod_assets.assets", "public.asset"),
        (ASSIGNMENTS, "public.asset_assignment"),
        ("mod_finance.depreciation_runs", "public.depreciation_run"),
    )
    pairings = [
        replace(p, source=f"{schema}.{p.source.partition('.')[2]}")
        for destination, source in order
        for p in ALL_WAVE_PAIRINGS
        if (p.destination, p.source) == (destination, source)
    ]
    assert len(pairings) == 3
    columns = {f"{schema}.{name.partition('.')[2]}": cols for name, cols in SOURCES.items()}
    specs, _generated = build_specs(pairings, columns, cli._destination_tables())
    assert all(s.executable or s.source_row_refusal is not None for s in specs), {
        s.destination_table: s.missing_required for s in specs
    }
    return specs


def test_every_not_null_column_and_foreign_key_of_the_register_tables_is_accounted_for(engine) -> None:
    """Walk the REAL schema: nothing NOT NULL, and no foreign key, is left to a default the importer does not write."""

    specs = _specs("fix7_walk")
    with engine.connect() as c:
        inspector = sa.inspect(c)
        for table in ("assets", "asset_assignments"):
            full = f"mod_assets.{table}"
            columns = {col["name"]: col for col in inspector.get_columns(table, schema="mod_assets")}
            not_null = {name for name, col in columns.items() if not col["nullable"]}
            assert not_null, full
            for spec in (s for s in specs if s.destination_table == full):
                supplied = set(spec.column_map)
                for written in (spec.constants, spec.defaults, spec.run_supplied, spec.computed, spec.lookups):
                    supplied |= set(written)
                assert spec.missing_required == ()
                assert not_null <= supplied, (spec.source_table, full, sorted(not_null - supplied))
                for fk in inspector.get_foreign_keys(table, schema="mod_assets"):
                    local = fk["constrained_columns"]
                    assert all(col in supplied or col in spec.deferred or columns[col]["nullable"] for col in local), (
                        spec.source_table,
                        fk["name"],
                        local,
                    )
        # the register holds no value: not one column of the real table could carry a cost, depreciation or amount
        asset_columns = {col["name"] for col in inspector.get_columns("assets", schema="mod_assets")}
        assert not [c for c in asset_columns if any(w in c for w in ("cost", "deprec", "value", "amount", "price"))]
        spec = next(s for s in specs if s.destination_table == ASSETS)
        assert set(ar.VALUE_COLUMNS) & set(SOURCES["public.asset"]) <= set(spec.residue)
        assert not set(ar.VALUE_COLUMNS) & set(spec.column_map.values())
        assignments = next(s for s in specs if s.destination_table == ASSIGNMENTS)
        assert assignments.deferred == ("preceding_assignment_id",) and "preceding_assignment_id" not in (
            assignments.run_supplied
        )


def test_the_register_lands_without_a_value_and_nothing_can_depreciate_or_post(engine) -> None:
    tenant, schema = uuid4(), f"fix7_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    cat, site = uuid4(), uuid4()
    e1, e2, p1, p2 = (uuid4() for _ in range(4))
    a = {name: uuid4() for name in ("use", "dup1", "dup2", "store", "bad", "chain")}
    n = {i: uuid4() for i in range(1, 9)}
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for name, ddl in SOURCE_DDL.items():
            c.exec_driver_sql(f"CREATE TABLE {name} ({ddl})")
        c.execute(sa.text("INSERT INTO asset_category VALUES (:c, 'LAPTOP')"), {"c": cat})
        for status in ("CALCULATED", "POSTED"):  # v1 depreciation runs: refused by name whatever their status
            c.execute(
                sa.text("INSERT INTO depreciation_run VALUES (:i, :o, :p, :n, :s, 3, 100)"),
                {"i": uuid4(), "o": tenant, "p": uuid4(), "n": f"R-{status}", "s": status},
            )
        for employee, person in ((e1, p1), (e2, p2)):
            c.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})
        # key, status, serial, tag, cost, start date, custodian, location
        for key, status, serial, tag, cost, start, custodian, location in (
            ("use", "IN_USE", "SN-A", "T-A", "1000.00", "2024-02-01", e1, site),
            ("dup1", "IN_USE", "SN-D", None, None, None, e1, None),
            ("dup2", "IN_USE", "SN-D", None, None, None, None, None),
            ("store", "IN_STORE", None, "  ", None, None, e2, None),
            ("bad", "BOGUS", None, None, "5", None, None, None),
            ("chain", "IN_USE", None, None, None, None, None, None),
        ):
            c.execute(
                sa.text(
                    "INSERT INTO asset VALUES (:i, :o, :code, :name, 'd', :cat, :loc, :cust, DATE '2024-01-02', "
                    "CAST(:cost AS numeric), NULL, CAST(:start AS date), 0, NULL, :s, :sn, :tag, 'Make', 'Model', "
                    "NULL, '2024-01-02 09:00+00', NULL)"
                ),
                {
                    "i": a[key],
                    "o": tenant,
                    "code": f"A-{key.upper()}",
                    "name": f"Asset {key}",
                    "cat": cat,
                    "loc": location,
                    "cust": custodian,
                    "cost": cost,
                    "start": start,
                    "s": status,
                    "sn": serial,
                    "tag": tag,
                },
            )
        # assignment, asset, employee, status, returned on, issue condition, return condition, transfer from
        for number, asset, employee, status, returned, issue, ret, transfer in (
            (1, "use", e1, "ISSUED", None, "GOOD", None, None),
            (2, "dup1", e1, "ISSUED", None, None, None, None),
            (3, "dup1", e2, "ISSUED", None, None, None, None),
            (4, "dup2", e1, "RETURNED", "2024-05-01", None, "FAIR", None),
            (5, "store", e1, "TRANSFERRED", None, None, None, None),
            (6, "store", e2, "ISSUED", None, None, None, 5),
            # a transfer whose earlier assignment is refused (a condition word no map knows): the later one lands and
            # its link is lost (PostgreSQL has the foreign key; the SQLite stand-in has none, so the case lives here)
            (7, "chain", e1, "TRANSFERRED", None, "mint", None, None),
            (8, "chain", e2, "ISSUED", None, None, None, 7),
        ):
            c.execute(
                sa.text(
                    "INSERT INTO asset_assignment VALUES (:i, :o, :a, :e, DATE '2024-01-05', NULL, "
                    "CAST(:ret AS date), :s, :ci, :cr, NULL, :t, '2024-01-05 09:00+00', NULL)"
                ),
                {
                    "i": n[number],
                    "o": tenant,
                    "a": a[asset],
                    "e": employee,
                    "ret": returned,
                    "s": status,
                    "ci": issue,
                    "cr": ret,
                    "t": n[transfer] if transfer else None,
                },
            )
    with Session(engine) as db:  # the people who landed as parties
        for person in (p1, p2):
            db.add(Party(id=person, tenant_id=tenant, party_type=PartyType.person, display_name=f"p{person.hex[:6]}"))
            db.flush()
            db.add(PartyPerson(party_id=person, first_name="First", last_name="Last"))
        db.commit()
    specs = _specs(schema)
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                s.destination_table: execute_transform(
                    src, dest, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
            by_name = {v: k for k, v in a.items()}
            by_number = {v: k for k, v in n.items()}
            # --- assets: six in v1, five land, the unknown state is named (and the word never reaches the receipt)
            report = reports[ASSETS]
            assert (report.source_total, report.written, report.refused) == (6, 5, 1)
            assert {by_name[UUID(k)]: e.reason for e in report.exceptions for k in [e.source_key]} == {
                "bad": "transform_queue:asset_state_unmapped"
            }
            landed = {
                r["code"]: r
                for r in dest.execute(
                    sa.text(
                        "SELECT code, state, condition, kind, serial_number, tag, location_id, acquired_on, source_ref "
                        "FROM mod_assets.assets WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings()
            }
            assert set(landed) == {"A-USE", "A-DUP1", "A-DUP2", "A-STORE", "A-CHAIN"}
            use = landed["A-USE"]
            assert (use["state"], use["condition"], use["kind"]) == ("in_service", "good", "LAPTOP")
            assert (use["serial_number"], use["tag"], use["location_id"]) == ("SN-A", "T-A", site)
            assert use["acquired_on"] == date(2024, 1, 2) and use["source_ref"] == f"legacy:{schema}.asset:{a['use']}"
            assert landed["A-STORE"]["state"] == "registered" and landed["A-STORE"]["tag"] is None  # blank: absent
            assert landed["A-DUP1"]["serial_number"] is None and landed["A-DUP2"]["serial_number"] is None
            # --- the destination would have refused the second shared serial; the rule is why both assets landed
            with pytest.raises(sa.exc.IntegrityError), dest.begin_nested():
                dest.execute(
                    sa.text(
                        "UPDATE mod_assets.assets SET serial_number = 'SN-A' WHERE code = 'A-DUP1' AND tenant_id = :t"
                    ),
                    {"t": tenant},
                )
            # --- assignments: eight in v1, five land; two active for one asset and an unknown condition are refused
            report = reports[ASSIGNMENTS]
            assert (report.source_total, report.written, report.refused) == (8, 5, 3)
            assert {by_number[UUID(e.source_key)]: e.reason for e in report.exceptions if not e.landed} == {
                2: "transform_queue:asset_assignment_two_active_for_one_asset",
                3: "transform_queue:asset_assignment_two_active_for_one_asset",
                7: "transform_queue:asset_assignment_condition_unmapped",
            }
            # row 8 lands, but its earlier assignment was refused: the lost link is named, so the gate shows it
            defects = [e for e in report.exceptions if e.landed]
            assert [by_number[UUID(e.source_key)] for e in defects] == [8]
            assert "fk_asset_assignments_preceding" in defects[0].reason
            assert report.landed_with_defect == 1
            rows = {
                by_number[r["id"]]: r
                for r in dest.execute(
                    sa.text(
                        "SELECT id, status, custodian_id, ended_on, condition_on_issue, condition_on_return, "
                        "preceding_assignment_id FROM mod_assets.asset_assignments WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings()
            }
            assert {k: r["status"] for k, r in rows.items()} == {
                1: "active",
                4: "returned",
                5: "transferred",
                6: "active",
                8: "active",
            }
            assert (rows[1]["custodian_id"], rows[1]["condition_on_issue"]) == (p1, "good")
            assert (rows[4]["ended_on"], rows[4]["condition_on_return"]) == (date(2024, 5, 1), "fair")
            assert rows[5]["ended_on"] is None and rows[6]["preceding_assignment_id"] == n[5]  # set after all landed
            assert rows[8]["preceding_assignment_id"] is None  # its earlier assignment was refused: the link is lost
            # --- the destination's one-active index is real: a second active holder for the same asset is refused
            with pytest.raises(sa.exc.IntegrityError), dest.begin_nested():
                dest.execute(
                    sa.text(
                        "INSERT INTO mod_assets.asset_assignments (id, tenant_id, asset_id, custodian_id, starts_on, "
                        "status) VALUES (:i, :t, :a, :c, DATE '2024-06-01', 'active')"
                    ),
                    {"i": uuid4(), "t": tenant, "a": a["use"], "c": p2},
                )
            # --- v1 depreciation runs: every one refused by name, none lands (review R-1)
            runs = reports["mod_finance.depreciation_runs"]
            assert (runs.source_total, runs.written, runs.refused) == (2, 0, 2)
            assert {e.reason for e in runs.exceptions} == {"depreciation_run_not_migrated"}
            # --- NO book, depreciation line, accounting event, consequence or journal row exists for this tenant
            tables = dest.execute(
                sa.text(
                    "SELECT table_schema, table_name FROM information_schema.columns WHERE column_name = 'tenant_id' "
                    "AND table_schema IN ('mod_finance', 'mod_accounting') ORDER BY 1, 2"
                )
            ).all()
            names = {name for _schema, name in tables}
            assert {"asset_books", "depreciation_runs", "depreciation_lines", "accounting_events"} <= names
            assert "accounting_consequences" in names
            assert {"journal_entries", "journal_lines", "posted_ledger_lines"} <= names  # the ledger side too
            for table_schema, table_name in tables:
                counted = dest.execute(
                    sa.text(f"SELECT count(*) FROM {table_schema}.{table_name} WHERE tenant_id = :t"),  # noqa: S608
                    {"t": tenant},
                ).scalar_one()
                assert counted == 0, f"{table_schema}.{table_name}"
            # --- the v1 value columns are counted, never landed and never refused
            counts = maps.assumptions()["asset_register_basis"]
            assert counts == {
                ar.COUNT_VALUES_WAITING: 2,  # use (cost, start date) and bad (cost): the signed list covers every asset
                ar.COUNT_COST_MISSING: 4,  # dup1, dup2, store, chain
                ar.COUNT_SERIAL_WITHHELD: 2,
                ar.COUNT_TAG_WITHHELD: 0,
                ar.COUNT_LOCATION_NO_SITE: 1,
                ar.COUNT_PARENT_LINK: 0,
                ar.COUNT_HOLDER_NO_ASSIGNMENT: 1,  # dup1: both its assignments are refused, so v2 shows no holder
                ar.COUNT_HOLDER_DIFFERS: 0,
                ar.COUNT_FULLY_DEPRECIATED: 0,
                ar.COUNT_IN_STORE: 1,  # store
                ar.COUNT_UNDER_REPAIR: 0,
            }
            assert maps.assumptions()["asset_assignment_basis"] == {ar.COUNT_CLOSED_WITHOUT_END: 1}  # the transfer
            # --- the reconciliation balances over the landed data; every landed word is readable by the module
            rec = ar.reconcile(src, dest, tenant_id=tenant, receipt=ar.receipt_totals(list(reports.values())))
            assert (rec.source_assets, rec.landed, rec.refused) == (6, 5, 1)
            assert rec.by_reason == (("asset_state_unmapped", 1),)
            assert (rec.source_assignments, rec.landed_assignments, rec.refused_assignments) == (8, 5, 3)
            assert rec.assignments_by_reason == (
                ("asset_assignment_status_or_condition_unmapped", 1),
                ("asset_assignment_two_active_for_one_asset", 2),
            )
            assert all(count == 0 for _table, count in rec.value_rows) and len(rec.value_rows) == 6
            assert rec.findings == () and rec.balanced, rec.findings
            checked = check_landed_values(dest, cli._destination_tables(), tenant.hex)
            assert checked["unavailable"] == [] and checked["unreadable"] == [], checked
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_an_issued_assignment_whose_holder_never_became_a_person_is_refused_by_name_and_the_asset_lands(engine) -> None:
    """The custodian has no foreign key in v2 (and is NOT NULL): the soft parent names the refusal, the asset lands."""

    tenant, schema = uuid4(), f"fix7_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    cat, asset, assignment, employee, person = (uuid4() for _ in range(5))
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for name, ddl in SOURCE_DDL.items():
            c.exec_driver_sql(f"CREATE TABLE {name} ({ddl})")
        c.execute(sa.text("INSERT INTO asset_category VALUES (:c, 'LAPTOP')"), {"c": cat})
        c.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})  # no party for p
        c.execute(
            sa.text(
                "INSERT INTO asset VALUES (:i, :o, 'A-ONE', 'Asset one', 'd', :cat, NULL, NULL, DATE '2024-01-02', "
                "NULL, NULL, NULL, 0, NULL, 'IN_USE', NULL, NULL, 'Make', 'Model', NULL, '2024-01-02 09:00+00', NULL)"
            ),
            {"i": asset, "o": tenant, "cat": cat},
        )
        c.execute(
            sa.text(
                "INSERT INTO asset_assignment VALUES (:i, :o, :a, :e, DATE '2024-01-05', NULL, NULL, 'ISSUED', NULL, "
                "NULL, NULL, NULL, '2024-01-05 09:00+00', NULL)"
            ),
            {"i": assignment, "o": tenant, "a": asset, "e": employee},
        )
    specs = _specs(schema)
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                s.destination_table: execute_transform(
                    src, dest, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
            assert (reports[ASSETS].source_total, reports[ASSETS].written, reports[ASSETS].refused) == (1, 1, 0)
            report = reports[ASSIGNMENTS]
            assert (report.source_total, report.written, report.refused) == (1, 0, 1)
            (refusal,) = report.exceptions
            assert refusal.reason == "foreign key parent absent in destination parties (soft_parent:custodian_id)"
            assert census.reason_code(refusal.reason) == "fk_parent_absent:soft_parent:custodian_id"
            held = dest.execute(
                sa.text("SELECT count(*) FROM mod_assets.asset_assignments WHERE tenant_id = :t"), {"t": tenant}
            ).scalar_one()
            assert held == 0
            rec = ar.reconcile(src, dest, tenant_id=tenant, receipt=ar.receipt_totals(list(reports.values())))
            assert (rec.source_assets, rec.landed, rec.refused) == (1, 1, 0)
            assert (rec.source_assignments, rec.landed_assignments, rec.refused_assignments) == (1, 0, 1)
            assert rec.assignments_by_reason == (("asset_custodian_not_landed", 1),)
            assert rec.findings == () and rec.balanced, rec.findings
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
