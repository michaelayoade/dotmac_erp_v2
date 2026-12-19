"""Importer small fixes 7: SQLite units for the ticket-comment and asset-custodian rules.

* a ticket comment deleted in v1 (``is_active`` false) is a named refusal, ``comment_deleted_in_v1``, counted through
  the census like every other refusal, and its text never reaches a reason;
* an asset assignment whose custodian never landed as a party is refused by name (soft parent), and the asset itself
  is a different row of a different pairing, so it is not touched.

The fixes to the task reconciliation and the statutory component without an abbreviation sit next to the tests of the
code they change (test_importer_fix6_units.py, test_importer_payslip_lines.py). The real destination is not judged
here: these stand-ins hold only the columns the pairings write."""

from __future__ import annotations

from dataclasses import replace

import sqlalchemy as sa
from dotmac_assets.models import Asset, AssetAssignment
from dotmac_banking.models import BankInstitution
from dotmac_customers.contracts import AccountStatus
from dotmac_customers.models import CustomerAccount
from dotmac_inventory.models import Warehouse
from dotmac_payroll.models import PayComponent, PayStructure
from dotmac_tax.models import TaxCode, TaxJurisdiction
from dotmac_ticketing.models import TenantTicketComment

from erp_v2.fleet import VehicleIncident
from erp_v2.hr.training import Qualification
from erp_v2.importer import census
from erp_v2.importer import status_maps as sm
from erp_v2.importer.e2 import E2_PAIRINGS, FLEET_PAIRINGS
from erp_v2.importer.enrolment import MAP_BUILDERS, EnrolmentMaps, required_maps, unbuilt_maps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.wave2 import WAVE2_PAIRINGS
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

COMMENTS_DEST = "mod_tkt.ticket_comments"
ASSIGNMENTS_DEST = "mod_assets.asset_assignments"
TENANT = "t0000000000000000000000000000001"
COMMENT_TEXT = "text-that-must-never-be-printed"

COMMENT_COLUMNS = (
    "comment_id",
    "ticket_id",
    "comment_type",
    "content",
    "action",
    "old_value",
    "new_value",
    "author_id",
    "is_internal",
    "is_active",
    "created_at",
    "updated_at",
)
ASSIGNMENT_COLUMNS = (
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
)


def _id(n: int) -> str:
    return f"{n:032x}"


def _insert(conn, table: str, rows) -> None:
    for row in rows:
        names = ", ".join(row)
        marks = ", ".join(f":{c}" for c in row)
        conn.execute(sa.text(f"INSERT INTO {table} ({names}) VALUES ({marks})"), row)  # noqa: S608


def _specs(source: str, destination: str, table, columns):
    pairings = [
        replace(p, source=source.removeprefix("public."))
        for p in (*WAVE2_PAIRINGS, *ALL_WAVE_PAIRINGS, *E2_PAIRINGS, *FLEET_PAIRINGS)
        if p.destination == destination and p.source == source
    ]
    specs, _generated = build_specs(pairings, {source.removeprefix("public."): columns}, {destination: table})
    (spec,) = specs
    assert spec.executable, spec.missing_required
    return spec


def _comment(n: int, **overrides):
    row = dict.fromkeys(COMMENT_COLUMNS)
    row.update(
        comment_id=_id(n),
        ticket_id=_id(0xF0),
        comment_type="COMMENT",
        content=COMMENT_TEXT,
        is_internal=0,
        is_active=1,
        created_at="2026-01-02 09:00:00",
        updated_at="2026-01-02 09:00:00",
    )
    row.update(overrides)
    return row


def _comments_world(comments):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE ticket_comment ({', '.join(COMMENT_COLUMNS)})"))
    _insert(src, "ticket_comment", comments)
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text("ATTACH DATABASE ':memory:' AS mod_tkt"))
    dst.execute(
        sa.text(
            "CREATE TABLE mod_tkt.ticket_comments (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, ticket_id TEXT, "
            "body TEXT NOT NULL, is_internal INTEGER NOT NULL, author_id TEXT, created_at TEXT, updated_at TEXT)"
        )
    )
    return src, dst


def _run_comments(src, dst):
    spec = _specs("public.ticket_comment", COMMENTS_DEST, TenantTicketComment.__table__, COMMENT_COLUMNS)
    maps = EnrolmentMaps(src, dst)
    return execute_transform(src, dst, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": TENANT}), maps


def test_a_comment_deleted_in_v1_is_a_named_refusal_and_never_lands() -> None:
    src, dst = _comments_world(
        [_comment(1), _comment(2, is_active=0), _comment(3, is_active=1, is_internal=1), _comment(4, is_active=False)]
    )
    report, _maps = _run_comments(src, dst)
    assert {e.source_key: e.reason for e in report.exceptions} == {
        _id(2): "transform_queue:comment_deleted_in_v1",
        _id(4): "transform_queue:comment_deleted_in_v1",
    }
    landed = dst.execute(sa.text("SELECT id, is_internal FROM mod_tkt.ticket_comments ORDER BY id")).all()
    assert [(row[0], row[1]) for row in landed] == [(_id(1), 0), (_id(3), 1)]  # the v1 visibility flag is kept
    # no comment text is carried by any refusal
    assert all(COMMENT_TEXT not in e.reason and COMMENT_TEXT not in repr(e) for e in report.exceptions)


def test_the_deleted_comment_refusal_is_a_stable_code_for_the_census_and_the_gate() -> None:
    assert census.reason_code("transform_queue:comment_deleted_in_v1") == "transform_queue:comment_deleted_in_v1"


def test_the_comment_pairing_reads_the_new_map_and_the_map_has_a_builder() -> None:
    pairing = next(p for p in ALL_WAVE_PAIRINGS if p.destination == COMMENTS_DEST)
    assert pairing.lookups == {"is_internal": ("ticket_comment_basis", "id", "is_internal")}
    spec = _specs("public.ticket_comment", COMMENTS_DEST, TenantTicketComment.__table__, COMMENT_COLUMNS)
    assert "ticket_comment_basis" in required_maps([spec])
    assert "ticket_comment_basis" in MAP_BUILDERS and not unbuilt_maps([spec])


def _assignments_world(assignments, *, employees, parties):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE asset_assignment ({', '.join(ASSIGNMENT_COLUMNS)})"))
    src.execute(sa.text("CREATE TABLE employee (employee_id TEXT, person_id TEXT)"))
    for employee, person in employees:
        src.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})
    _insert(src, "asset_assignment", assignments)
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text("ATTACH DATABASE ':memory:' AS mod_assets"))
    dst.execute(
        sa.text(
            "CREATE TABLE mod_assets.asset_assignments (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, asset_id TEXT, "
            "custodian_id TEXT NOT NULL, preceding_assignment_id TEXT, starts_on TEXT, expected_return_on TEXT, "
            "ended_on TEXT, status TEXT, condition_on_issue TEXT, condition_on_return TEXT, location_id TEXT, "
            "notes TEXT, created_by_id TEXT, ended_by_id TEXT, created_at TEXT, updated_at TEXT)"
        )
    )
    dst.execute(sa.text("CREATE TABLE parties (id TEXT PRIMARY KEY)"))
    for party in parties:
        dst.execute(sa.text("INSERT INTO parties VALUES (:i)"), {"i": party})
    return src, dst


def _assignment(n: int, employee: str, **overrides):
    row = dict.fromkeys(ASSIGNMENT_COLUMNS)
    row.update(
        assignment_id=_id(n),
        organization_id=TENANT,
        asset_id=_id(0xA0 + n),
        employee_id=employee,
        issued_on="2026-01-01",
        status="ISSUED",
        created_at="2026-01-02 09:00:00",
        updated_at="2026-01-02 09:00:00",
    )
    row.update(overrides)
    return row


def test_a_custodian_who_never_landed_as_a_party_is_named_and_the_other_assignments_land() -> None:
    src, dst = _assignments_world(
        [_assignment(1, "e1"), _assignment(2, "e2")],
        employees=(("e1", "p1"), ("e2", "p9")),  # p9 was refused as a person: no party
        parties=("p1",),
    )
    spec = _specs("public.asset_assignment", ASSIGNMENTS_DEST, AssetAssignment.__table__, ASSIGNMENT_COLUMNS)
    maps = EnrolmentMaps(src, dst)
    report = execute_transform(src, dst, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": TENANT})
    assert {e.source_key: e.reason for e in report.exceptions} == {
        _id(2): "foreign key parent absent in destination parties (soft_parent:custodian_id)",
    }
    assert [r[0] for r in dst.execute(sa.text("SELECT custodian_id FROM mod_assets.asset_assignments")).all()] == ["p1"]
    assert dict(spec.soft_parents) == {"custodian_id": "parties"}
    # the named reason reaches the census as the foreign-key family, like the task assignee
    assert census.reason_code(report.exceptions[0].reason) == "fk_parent_absent:soft_parent:custodian_id"


def test_the_asset_pairing_itself_has_no_custodian_column_to_refuse() -> None:
    # the locked asset table holds no custodian: the holding is the assignment row, so refusing it leaves the asset
    assert not [c.name for c in Asset.__table__.columns if "custodian" in c.name]
    asset_pairing = next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_assets.assets")
    assert not asset_pairing.soft_parents


# --- customers: status from v1's active flag (review H-1) -------------------------------------------------------

CUSTOMERS_DEST = "mod_customers.customer_accounts"
CUSTOMER_COLUMNS = (
    "dotmac_sub_id",
    "customer_id",
    "organization_id",
    "customer_code",
    "legal_name",
    "is_active",
    "created_at",
    "updated_at",
)


def _simple_world(source_ddl: str, rows, dest_schema: str, dest_ddl: str):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(source_ddl))
    for table, row in rows:
        _insert(src, table, [row])
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text(f"ATTACH DATABASE ':memory:' AS {dest_schema}"))
    dst.execute(sa.text(dest_ddl))
    return src, dst


def _run(src, dst, spec):
    maps = EnrolmentMaps(src, dst)
    return execute_transform(src, dst, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": TENANT})


def test_a_customer_lands_active_or_suspended_from_the_v1_flag_and_never_as_a_prospect() -> None:
    rows = [
        (
            "customer",
            dict(
                dotmac_sub_id=None,
                customer_id=_id(n),
                organization_id=TENANT,
                customer_code=f"C{n}",
                legal_name=f"Customer {n}",
                is_active=flag,
                created_at="2026-01-02",
                updated_at="2026-01-02",
            ),
        )
        for n, flag in ((1, 1), (2, 0), (3, None))
    ]
    src, dst = _simple_world(
        f"CREATE TABLE customer ({', '.join(CUSTOMER_COLUMNS)})",
        rows,
        "mod_customers",
        "CREATE TABLE mod_customers.customer_accounts (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, "
        "account_number TEXT, display_name TEXT, status TEXT NOT NULL, created_at TEXT, updated_at TEXT)",
    )
    spec = _specs("public.customer", CUSTOMERS_DEST, CustomerAccount.__table__, CUSTOMER_COLUMNS)
    report = _run(src, dst, spec)
    landed = dict(dst.execute(sa.text("SELECT id, status FROM mod_customers.customer_accounts")).all())
    assert landed == {
        _id(1): "ACTIVE",
        _id(2): "SUSPENDED",
    }  # an inactive customer still lands: the AR opening needs it
    assert "PROSPECT" not in landed.values()
    # a NULL flag (impossible in v1: NOT NULL) is a named refusal, never a guessed status
    assert {e.source_key: e.reason for e in report.exceptions} == {
        _id(3): "transform_queue:customer_active_flag_unmapped"
    }


def test_the_customer_words_are_locked_account_statuses_and_the_map_is_closed() -> None:
    assert set(sm.CUSTOMER_ACTIVE_MAPPED.values()) <= {m.value for m in AccountStatus}
    assert sm.CUSTOMER_ACTIVE_MAPPED == {True: "ACTIVE", False: "SUSPENDED"}  # never CLOSED (final) or PROSPECT
    built = sm.status_map("customer_status_by_active_flag")
    refusal = {sm.REFUSAL_KEY: "customer_active_flag_unmapped"}
    assert built[True] == "ACTIVE" and built[False] == "SUSPENDED"
    assert built[None] == refusal and built[sm.UNMAPPED_KEY] == refusal
    assert MAP_BUILDERS["customer_status_by_active_flag"](None, None) == built


# --- five reference tables: active or retired (review M-3) ------------------------------------------------------


def _check_values(table: sa.Table, column: str) -> set[str]:
    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if text.startswith(f"{column} IN"):
            return {w.strip().strip("'") for w in text[text.index("(") + 1 : text.index(")")].split(",")}
    raise AssertionError(f"no {column} IN (...) check on {table.name}")


def test_the_active_retired_words_are_locked_and_unknown_values_are_named_refusals() -> None:
    for table in (
        PayComponent.__table__,
        PayStructure.__table__,
        TaxJurisdiction.__table__,
        TaxCode.__table__,
        BankInstitution.__table__,
    ):
        assert set(sm.ACTIVE_RETIRED_MAPPED.values()) <= _check_values(table, "status"), table.name
    assert sm.ACTIVE_RETIRED_MAPPED == {True: "active", False: "retired"}
    built = sm.status_map("active_retired_status_by_active_flag")
    refusal = {sm.REFUSAL_KEY: "active_flag_unmapped"}
    assert built[None] == refusal and built[sm.UNMAPPED_KEY] == refusal and built[True] == "active"
    assert MAP_BUILDERS["active_retired_status_by_active_flag"](None, None) == built


def test_the_five_pairings_read_the_flag_and_no_longer_fix_the_status_to_active() -> None:
    payroll = ("mod_payroll.pay_components", "mod_payroll.pay_structures")
    for destination in (
        *payroll,
        "mod_tax.tax_jurisdictions",
        "mod_tax.tax_codes",
        "mod_banking.bank_institutions",
    ):
        (pairing,) = [p for p in (*WAVE2_PAIRINGS, *ALL_WAVE_PAIRINGS) if p.destination == destination]
        assert pairing.renames["status"] == "is_active", destination
        # NULL is off in v1 for the two nullable payroll columns (retired); the other three refuse it by name
        expected = (
            "pay_catalogue_status_by_active_flag" if destination in payroll else "active_retired_status_by_active_flag"
        )
        assert pairing.fk_rewrites["status"] == expected, destination
        assert "status" not in pairing.constants, destination  # a constant would win over the mapped column


def test_an_inactive_bank_lands_retired_and_a_null_flag_is_refused_by_name() -> None:
    columns = ("bank_code", "bank_name", "nibss_code", "is_active")
    rows = [
        ("bank_directory", dict(bank_code=code, bank_name=f"Bank {code}", nibss_code=None, is_active=flag))
        for code, flag in (("B1", 1), ("B2", 0), ("B3", None))
    ]
    src, dst = _simple_world(
        f"CREATE TABLE bank_directory ({', '.join(columns)})",
        rows,
        "mod_banking",
        "CREATE TABLE mod_banking.bank_institutions (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, code TEXT, "
        "name TEXT, country_code TEXT, clearing_code TEXT, status TEXT NOT NULL, created_at TEXT, updated_at TEXT)",
    )
    spec = _specs("public.bank_directory", "mod_banking.bank_institutions", BankInstitution.__table__, columns)
    report = _run(src, dst, spec)
    assert dict(dst.execute(sa.text("SELECT code, status FROM mod_banking.bank_institutions")).all()) == {
        "B1": "active",
        "B2": "retired",
    }
    assert {e.source_key: e.reason for e in report.exceptions} == {"B3": "transform_queue:active_flag_unmapped"}


# --- warehouses: the receiving and shipping switches (review M-2) ----------------------------------------------


def test_a_warehouse_closed_to_receipts_or_issues_stays_closed() -> None:
    columns = (
        "warehouse_id",
        "organization_id",
        "warehouse_code",
        "warehouse_name",
        "description",
        "is_receiving",
        "is_shipping",
        "is_active",
        "created_at",
        "updated_at",
    )
    rows = [
        (
            "warehouse",
            dict(
                warehouse_id=_id(n),
                organization_id=TENANT,
                warehouse_code=f"W{n}",
                warehouse_name=f"W {n}",
                description=None,
                is_receiving=rec,
                is_shipping=ship,
                is_active=1,
                created_at="2026-01-02",
                updated_at="2026-01-02",
            ),
        )
        for n, rec, ship in ((1, 1, 1), (2, 0, 1), (3, 1, 0))
    ]
    src, dst = _simple_world(
        f"CREATE TABLE warehouse ({', '.join(columns)})",
        rows,
        "mod_inventory",
        "CREATE TABLE mod_inventory.warehouses (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, code TEXT, name TEXT, "
        "description TEXT, allows_receipts INTEGER NOT NULL, allows_issues INTEGER NOT NULL, is_active INTEGER, "
        "created_at TEXT, updated_at TEXT)",
    )
    spec = _specs("public.warehouse", "mod_inventory.warehouses", Warehouse.__table__, columns)
    report = _run(src, dst, spec)
    assert report.exceptions == []
    flags = {
        r[0]: (r[1], r[2])
        for r in dst.execute(sa.text("SELECT code, allows_receipts, allows_issues FROM mod_inventory.warehouses"))
    }
    assert flags == {"W1": (1, 1), "W2": (0, 1), "W3": (1, 0)}


# --- deleted qualifications and incidents (review M-1) ----------------------------------------------------------

QUALIFICATION_COLUMNS = (
    "qualification_id",
    "organization_id",
    "employee_id",
    "qualification_type",
    "qualification_name",
    "field_of_study",
    "institution_name",
    "end_date",
    "grade",
    "is_verified",
    "document_id",
    "is_active",
    "created_at",
    "updated_at",
)
INCIDENT_COLUMNS = (
    "incident_id",
    "organization_id",
    "vehicle_id",
    "reported_by_id",
    "driver_id",
    "incident_type",
    "severity",
    "incident_date",
    "location",
    "description",
    "status",
    "police_report_number",
    "insurance_claim_number",
    "estimated_repair_cost",
    "actual_repair_cost",
    "resolution_date",
    "is_active",
    "created_at",
    "updated_at",
)


def _qualification(n: int, *, active: int, verified: int) -> dict:
    return {
        "qualification_id": _id(n),
        "organization_id": TENANT,
        "employee_id": _id(0xE0),
        "qualification_type": "BACHELORS",
        "qualification_name": COMMENT_TEXT,
        "field_of_study": None,
        "institution_name": COMMENT_TEXT,
        "end_date": None,
        "grade": None,
        "is_verified": verified,
        "document_id": None,
        "is_active": active,
        "created_at": "2026-01-02",
        "updated_at": "2026-01-02",
    }


def test_a_qualification_deleted_in_v1_is_a_named_refusal_and_the_verified_flag_is_kept() -> None:
    src, dst = _qualification_world(
        [
            _qualification(1, active=1, verified=1),
            _qualification(2, active=0, verified=1),
            _qualification(3, active=1, verified=0),
        ]
    )
    spec = _specs("public.employee_qualification", "hr_qualifications", Qualification.__table__, QUALIFICATION_COLUMNS)
    report = _run(src, dst, spec)
    assert {e.source_key: e.reason for e in report.exceptions} == {
        _id(2): "transform_queue:qualification_deleted_in_v1"
    }
    assert dict(dst.execute(sa.text("SELECT id, is_verified FROM hr_qualifications")).all()) == {_id(1): 1, _id(3): 0}
    assert all(COMMENT_TEXT not in repr(e) for e in report.exceptions)


def _qualification_world(rows):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE employee_qualification ({', '.join(QUALIFICATION_COLUMNS)})"))
    _insert(src, "employee_qualification", rows)
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(
        sa.text(
            "CREATE TABLE hr_qualifications (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, employee_id TEXT, "
            "qualification_type TEXT, name TEXT, field_of_study TEXT, institution_name TEXT, end_date TEXT, "
            "grade TEXT, is_verified INTEGER NOT NULL, document_file_id TEXT, created_at TEXT, updated_at TEXT)"
        )
    )
    return src, dst


def test_a_vehicle_incident_deleted_in_v1_is_a_named_refusal_and_the_severity_is_kept() -> None:
    rows = [
        dict(
            incident_id=_id(n),
            organization_id=TENANT,
            vehicle_id=_id(0xB0),
            reported_by_id=None,
            driver_id=None,
            incident_type="ACCIDENT",
            severity=severity,
            incident_date="2026-01-02",
            location=COMMENT_TEXT,
            description=COMMENT_TEXT,
            status="reported",
            police_report_number=None,
            insurance_claim_number=None,
            estimated_repair_cost=None,
            actual_repair_cost=None,
            resolution_date=None,
            is_active=active,
            created_at="2026-01-02",
            updated_at="2026-01-02",
        )
        for n, active, severity in ((1, 1, "major"), (2, 0, "minor"), (3, 1, "minor"))
    ]
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE vehicle_incident ({', '.join(INCIDENT_COLUMNS)})"))
    _insert(src, "vehicle_incident", rows)
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(
        sa.text(
            "CREATE TABLE fleet_incidents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, profile_id TEXT, "
            "reported_by_id TEXT, driver_id TEXT, incident_type TEXT, severity TEXT NOT NULL, incident_date TEXT, "
            "location TEXT, description TEXT, status TEXT, police_report_number TEXT, insurance_claim_number TEXT, "
            "estimated_repair_cost TEXT, actual_repair_cost TEXT, resolution_date TEXT, created_at TEXT, "
            "updated_at TEXT)"
        )
    )
    spec = _specs("public.vehicle_incident", "fleet_incidents", VehicleIncident.__table__, INCIDENT_COLUMNS)
    report = _run(src, dst, spec)
    assert {e.source_key: e.reason for e in report.exceptions} == {_id(2): "transform_queue:incident_deleted_in_v1"}
    assert dict(dst.execute(sa.text("SELECT id, severity FROM fleet_incidents")).all()) == {
        _id(1): "major",
        _id(3): "minor",
    }
    assert all(COMMENT_TEXT not in repr(e) for e in report.exceptions)


def test_the_new_refusal_codes_are_stable_and_every_new_map_has_a_builder() -> None:
    for code in ("qualification_deleted_in_v1", "incident_deleted_in_v1", "customer_active_flag_unmapped"):
        assert census.reason_code(f"transform_queue:{code}") == f"transform_queue:{code}"
    for name in ("qualification_basis", "vehicle_incident_basis"):
        assert name in MAP_BUILDERS


def test_a_null_flag_lands_retired_for_the_payroll_catalogue_and_stays_a_refusal_elsewhere() -> None:
    for table in (PayComponent.__table__, PayStructure.__table__):
        assert set(sm.PAY_CATALOGUE_ACTIVE_MAPPED.values()) <= _check_values(table, "status"), table.name
    assert sm.PAY_CATALOGUE_ACTIVE_MAPPED == {True: "active", False: "retired", None: "retired"}
    catalogue = sm.status_map("pay_catalogue_status_by_active_flag")
    assert (catalogue[True], catalogue[False], catalogue[None]) == ("active", "retired", "retired")
    assert catalogue[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: "pay_catalogue_active_flag_unmapped"}  # anything else
    assert MAP_BUILDERS["pay_catalogue_status_by_active_flag"](None, None) == catalogue
    # the shared map keeps refusing NULL: build_map keeps a mapped NULL and refuses it otherwise
    assert sm.status_map("active_retired_status_by_active_flag")[None] == {sm.REFUSAL_KEY: "active_flag_unmapped"}
    assert sm.build_map("x_unmapped", {"A": "a", None: "n"})[None] == "n"
    assert sm.build_map("x_unmapped", {"A": "a"})[None] == {sm.REFUSAL_KEY: "x_unmapped"}


def test_no_other_closed_map_maps_a_null_label() -> None:
    # build_map keeps a mapped NULL; a map that already carried one would have changed behaviour with that rule
    assert [name for name, (_r, mapped, refused) in sm.STATUS_MAP_SPECS.items() if None in {*mapped, *refused}] == [
        "pay_catalogue_status_by_active_flag"
    ]


def test_a_null_pay_structure_lands_retired_and_a_null_bank_is_refused() -> None:
    columns = (
        "structure_id",
        "organization_id",
        "structure_code",
        "structure_name",
        "currency_code",
        "is_active",
        "created_at",
        "updated_at",
    )
    rows = [
        (
            "salary_structure",
            {
                "structure_id": _id(n),
                "organization_id": TENANT,
                "structure_code": f"S{n}",
                "structure_name": f"Structure {n}",
                "currency_code": "NGN",
                "is_active": flag,
                "created_at": "2026-01-02",
                "updated_at": "2026-01-02",
            },
        )
        for n, flag in ((1, 1), (2, 0), (3, None))
    ]
    src, dst = _simple_world(
        f"CREATE TABLE salary_structure ({', '.join(columns)})",
        rows,
        "mod_payroll",
        "CREATE TABLE mod_payroll.pay_structures (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, code TEXT, name TEXT, "
        "currency_code TEXT, minor_units INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT, updated_at TEXT)",
    )
    spec = _specs("public.salary_structure", "mod_payroll.pay_structures", PayStructure.__table__, columns)
    maps = EnrolmentMaps(src, dst)
    report = execute_transform(
        src, dst, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": TENANT, "minor_units": 2}
    )
    assert report.exceptions == []  # a NULL flag is not refused here
    assert dict(dst.execute(sa.text("SELECT id, status FROM mod_payroll.pay_structures")).all()) == {
        _id(1): "active",
        _id(2): "retired",
        _id(3): "retired",
    }
