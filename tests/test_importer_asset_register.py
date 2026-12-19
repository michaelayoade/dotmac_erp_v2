"""Importer fix 7 (asset register WITHOUT values, design c0-asset-stock-design 3.5): SQLite units.

v1 ``fa.asset`` lands in ``mod_assets.assets`` and v1 ``hr.asset_assignment`` in ``mod_assets.asset_assignments``. These
tests run the REAL pairings (built against the locked dotmac-assets tables) through the executor over SQLite stand-ins,
so each rule is judged where it acts:

* state, condition and assignment words go through closed maps (targets checked against the locked enums and checks);
* a blank code or name, two active assignments for one asset and an active assignment with an end date are refused by
  name; a serial or tag that two landing assets share is withheld from both, never decided;
* v1's value columns are not landed and not refused: they are counted per asset as waiting for Finance's signed list;
  nothing reaches a book, an event or a journal table;
* every refusal and counted condition reaches the census and the rejection gate;
* the reconciliation (source assets = landed + named refusals, no value rows).

Each test is written to fail when its rule is removed. The real destination (constraints, foreign keys, NOT NULL
columns, no book or journal row) is judged in tests/test_importer_asset_register_pg.py."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
import sqlalchemy as sa
from dotmac_assets.contracts import AssetCondition, AssetState, AssignmentStatus
from dotmac_assets.models import Asset, AssetAssignment

from erp_v2.importer import asset_register as ar
from erp_v2.importer import census, landed_vocabulary, rejection_gate
from erp_v2.importer import status_maps as sm
from erp_v2.importer.enrolment import COUNTED_MAP_BUILDERS, MAP_BUILDERS, EnrolmentMaps, required_maps, unbuilt_maps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

ASSETS_DEST = "mod_assets.assets"
ASSIGNMENTS_DEST = "mod_assets.asset_assignments"
TENANT = "t0000000000000000000000000000001"
FINANCE_TABLES = (
    "mod_finance.depreciation_runs",
    "mod_finance.asset_books",
    "mod_finance.depreciation_lines",
    "mod_finance.accounting_events",
    "mod_finance.accounting_consequences",
    "mod_finance.accounting_consequence_lines",
)


def _id(n: int) -> str:
    return f"{n:032x}"


CAT = _id(0xCA)

ASSET_COLUMNS = (
    "asset_id",
    "organization_id",
    "asset_number",
    "asset_name",
    "description",
    "category_id",
    "location_id",
    "cost_center_id",
    "custodian_employee_id",
    "project_id",
    "acquisition_date",
    "in_service_date",
    "acquisition_cost",
    "currency_code",
    "functional_currency_cost",
    "source_type",
    "source_document_id",
    "supplier_id",
    "invoice_reference",
    "depreciation_method",
    "useful_life_months",
    "remaining_life_months",
    "residual_value",
    "depreciation_start_date",
    "accumulated_depreciation",
    "net_book_value",
    "revalued_amount",
    "impairment_loss",
    "status",
    "current_depreciation_schedule_id",
    "cash_generating_unit_id",
    "serial_number",
    "barcode",
    "manufacturer",
    "model",
    "warranty_expiry_date",
    "insured_value",
    "insurance_policy_number",
    "disposal_date",
    "disposal_proceeds",
    "disposal_gain_loss",
    "is_component_parent",
    "parent_asset_id",
    "created_by_user_id",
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

_STATES = "('registered','in_service','out_of_service','retired','disposed')"
_CONDITIONS = "('new','good','fair','poor','damaged')"
_DEST_DDL = (
    "CREATE TABLE mod_assets.assets (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, code TEXT NOT NULL, "
    "name TEXT NOT NULL, kind TEXT NOT NULL, description TEXT, serial_number TEXT, tag TEXT, manufacturer TEXT, "
    f"model TEXT, acquired_on TEXT, state TEXT NOT NULL CHECK (state IN {_STATES}), "
    f"condition TEXT NOT NULL CHECK (condition IN {_CONDITIONS}), location_id TEXT, source_ref TEXT, "
    "created_by_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (tenant_id, code), "
    "UNIQUE (tenant_id, serial_number), UNIQUE (tenant_id, tag))",
    "CREATE TABLE mod_assets.asset_assignments (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, asset_id TEXT NOT NULL, "
    "custodian_id TEXT NOT NULL, preceding_assignment_id TEXT, starts_on TEXT NOT NULL, expected_return_on TEXT, "
    "ended_on TEXT, status TEXT NOT NULL CHECK (status IN ('active','returned','transferred','lost')), "
    f"condition_on_issue TEXT CHECK (condition_on_issue IS NULL OR condition_on_issue IN {_CONDITIONS}), "
    f"condition_on_return TEXT CHECK (condition_on_return IS NULL OR condition_on_return IN {_CONDITIONS}), "
    "location_id TEXT, notes TEXT, created_by_id TEXT, ended_by_id TEXT, created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL)",
    "CREATE UNIQUE INDEX mod_assets.uq_one_active ON asset_assignments (tenant_id, asset_id) WHERE status = 'active'",
    "CREATE TABLE parties (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL)",
)


def _insert(conn, table: str, rows) -> None:
    for row in rows:
        names = ", ".join(row)
        marks = ", ".join(f":{c}" for c in row)
        conn.execute(sa.text(f"INSERT INTO {table} ({names}) VALUES ({marks})"), row)  # noqa: S608


def _asset(n: int, **overrides):
    row = dict.fromkeys(ASSET_COLUMNS)
    row.update(
        asset_id=_id(n),
        organization_id=TENANT,
        asset_number=f"AST-{n:04d}",
        asset_name=f"Asset {n}",
        category_id=CAT,
        acquisition_date="2024-01-02",
        status="IN_USE",
        created_at="2024-01-02 09:00:00",
    )
    row.update(overrides)
    return row


def _assignment(n: int, asset: int, employee: str = "e1", status: str = "ISSUED", **overrides):
    row = dict.fromkeys(ASSIGNMENT_COLUMNS)
    row.update(
        assignment_id=_id(0x1000 + n),
        organization_id=TENANT,
        asset_id=_id(asset),
        employee_id=employee,
        issued_on="2024-01-05",
        status=status,
        created_at="2024-01-05 09:00:00",
    )
    row.update(overrides)
    return row


def _world(assets=(), assignments=(), employees=(("e1", "p1"), ("e2", "p2")), parties=("p1", "p2")):
    """(source connection, destination connection): v1 stand-ins, the two register tables and the finance stand-ins."""

    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE asset ({', '.join(ASSET_COLUMNS)})"))
    src.execute(sa.text(f"CREATE TABLE asset_assignment ({', '.join(ASSIGNMENT_COLUMNS)})"))
    src.execute(sa.text("CREATE TABLE asset_category (category_id, category_code)"))
    src.execute(sa.text("INSERT INTO asset_category VALUES (:i, 'LAPTOP')"), {"i": CAT})
    src.execute(sa.text("CREATE TABLE employee (employee_id TEXT, person_id TEXT)"))
    for employee, person in employees:
        src.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})
    _insert(src, "asset", assets)
    _insert(src, "asset_assignment", assignments)
    dst = sa.create_engine("sqlite://").connect()
    for schema in ("mod_assets", "mod_finance"):
        dst.execute(sa.text(f"ATTACH DATABASE ':memory:' AS {schema}"))
    for ddl in _DEST_DDL:
        dst.execute(sa.text(ddl))
    for table in FINANCE_TABLES:
        dst.execute(sa.text(f"CREATE TABLE {table} (id TEXT, tenant_id TEXT)"))
    for party in parties:
        dst.execute(sa.text("INSERT INTO parties VALUES (:i, :t)"), {"i": party, "t": TENANT})
    return src, dst


def _specs():
    sources = {"public.asset": "asset", "public.asset_assignment": "asset_assignment"}
    wanted = {ASSETS_DEST, ASSIGNMENTS_DEST}
    pairings = [replace(p, source=sources[p.source]) for p in ALL_WAVE_PAIRINGS if p.destination in wanted]
    assert len(pairings) == 2
    columns = {"asset": ASSET_COLUMNS, "asset_assignment": ASSIGNMENT_COLUMNS}
    tables = {ASSETS_DEST: Asset.__table__, ASSIGNMENTS_DEST: AssetAssignment.__table__}
    specs, _generated = build_specs(pairings, columns, tables)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return specs


def _run(src, dst):
    maps = EnrolmentMaps(src, dst)
    reports = [execute_transform(src, dst, spec, id_maps=maps.for_spec(spec)) for spec in _specs()]
    return {r.destination_table: r for r in reports}, maps


def _reasons(report) -> dict[str, str]:
    return {e.source_key: e.reason for e in report.exceptions}


def _landed_assets(dst) -> dict[str, tuple]:
    rows = dst.execute(sa.text("SELECT code, state, serial_number, tag, location_id FROM mod_assets.assets"))
    return {r[0]: tuple(r[1:]) for r in rows}


def _check_values(table: sa.Table, column: str) -> set[str]:
    """The word set of the table's check constraint on ``column`` (the first ``<column> IN (...)``)."""

    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if f"{column} IN (" in text:
            return {item.strip().strip("'") for item in re.search(r"IN \(([^)]*)\)", text).group(1).split(",")}
    raise AssertionError(f"no {column} IN (...) check on {table.name}")


# --- the closed word maps ---------------------------------------------------------------------------------------------


def test_assignment_and_condition_words_are_closed_and_every_target_is_a_locked_word() -> None:
    # the v1 enum NAMES (hr.AssignmentStatus, hr.AssetCondition), read from the v1 model on 2026-12-19
    assert set(sm.ASSET_ASSIGNMENT_STATUS_MAPPED) == {"ISSUED", "RETURNED", "TRANSFERRED", "LOST"}
    assert set(sm.ASSET_CONDITION_MAPPED) == {"NEW", "GOOD", "FAIR", "POOR", "DAMAGED"}
    assert sm.ASSET_ASSIGNMENT_STATUS_MAPPED["ISSUED"] == "active"
    # every v2 word is a word of the locked module, and each one passes the real database check of its column
    assert set(sm.ASSET_ASSIGNMENT_STATUS_MAPPED.values()) == {m.value for m in AssignmentStatus}
    assert set(sm.ASSET_CONDITION_MAPPED.values()) == {m.value for m in AssetCondition}
    table = AssetAssignment.__table__
    assert set(sm.ASSET_ASSIGNMENT_STATUS_MAPPED.values()) <= _check_values(table, "status")
    for column in ("condition_on_issue", "condition_on_return"):
        assert set(sm.ASSET_CONDITION_MAPPED.values()) <= _check_values(table, column)
    # the asset state map is unchanged and still lands on the real check (v1 statuses seen on the 7-Dec copy)
    seen = {"IN_USE": "in_service", "NOT_IN_USE": "registered", "IN_STORE": "registered", "FAULTY": "out_of_service"}
    assert {k: sm.ASSET_STATE_MAPPED[k] for k in seen} == seen
    assert sm.ASSET_STATE_MAPPED["FULLY_DEPRECIATED"] == "in_service"
    assert set(sm.ASSET_STATE_MAPPED.values()) <= {m.value for m in AssetState}
    assert set(sm.ASSET_STATE_MAPPED.values()) <= _check_values(Asset.__table__, "state")


def test_the_status_map_refuses_unknown_lowercase_and_null_words_and_the_condition_map_passes_null() -> None:
    status = sm.status_map("asset_assignment_status_by_legacy")
    refusal = {sm.REFUSAL_KEY: "asset_assignment_status_unmapped"}
    assert status[None] == refusal and status[sm.UNMAPPED_KEY] == refusal
    assert "issued" not in status and "Issued" not in status  # only the exact v1 names
    condition = sm.status_map("asset_condition_by_legacy")
    assert None not in condition  # NULL: the executor passes it on, the column is optional
    assert condition[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: "asset_assignment_condition_unmapped"}
    assert "good" not in condition and "Good" not in condition
    assert MAP_BUILDERS["asset_assignment_status_by_legacy"](None, None) == status
    assert MAP_BUILDERS["asset_condition_by_legacy"](None, None) == condition


# --- the register: what lands, what is refused, what is withheld, what is counted -------------------------------------


def _register_world():
    """Nine assets: duplicates, blanks, a state no map knows, values and no values, a site, a component link."""

    assets = [
        # 1 and 2 share an exact serial; 1 and 7 share an exact tag (the destination would refuse the second copy)
        _asset(
            1,
            serial_number="SN-1",
            barcode="TAG-1",
            acquisition_cost="1000.00",
            location_id=_id(0xB1),
            status="IN_USE",
            custodian_employee_id="e1",
        ),
        _asset(2, serial_number="SN-1", barcode="TAG-2", functional_currency_cost="250.50", status="FAULTY"),
        # 3: padded serial lands trimmed; a blank barcode lands as absent; zero amounts hold no value
        _asset(
            3, serial_number=" SN-3 ", barcode="   ", accumulated_depreciation=0, acquisition_cost=0, status="IN_STORE"
        ),
        # 4: a state no map knows: refused once, by the closed map, and not counted as landing
        _asset(4, status="BOGUS", net_book_value="10", location_id=_id(0xB2)),
        # 5 and 6: a blank code, a blank name
        _asset(5, asset_number="  ", impairment_loss="5"),
        _asset(6, asset_name=""),
        # 7: only a depreciation start date (a value input), a component link, a shared tag
        _asset(
            7,
            barcode="TAG-1",
            depreciation_start_date="2024-02-01",
            parent_asset_id=_id(1),
            status="NOT_IN_USE",
            custodian_employee_id="e1",
        ),
        # 8 and 9: serials that differ only in case are identity for neither
        _asset(8, serial_number="Ab-1", status="FULLY_DEPRECIATED"),
        _asset(9, serial_number="aB-1"),
    ]
    assignments = [_assignment(1, 1, "e2")]  # the holder of asset 1 is e2, not the custodian e1 recorded on the asset
    return _world(assets, assignments)


def test_the_register_lands_state_serial_tag_and_site_and_refuses_or_withholds_by_name() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    report = reports[ASSETS_DEST]
    assert (report.source_total, report.written, report.refused) == (9, 6, 3)
    assert _reasons(report) == {
        _id(4): "transform_queue:asset_state_unmapped",
        _id(5): "transform_queue:asset_code_unusable",
        _id(6): "transform_queue:asset_name_unusable",
    }
    assert all("BOGUS" not in e.reason for e in report.exceptions)  # the word never reaches the receipt
    landed = _landed_assets(dst)
    assert landed == {
        # state, serial, tag, location
        "AST-0001": ("in_service", None, None, _id(0xB1)),  # serial and tag shared: withheld, the asset still lands
        "AST-0002": ("out_of_service", None, "TAG-2", None),
        "AST-0003": ("registered", "SN-3", None, None),  # trimmed serial; blank tag lands as absent
        "AST-0007": ("registered", None, None, None),
        "AST-0008": ("in_service", None, None, None),  # FULLY_DEPRECIATED: still in service
        "AST-0009": ("in_service", None, None, None),  # serial shared with 8, in another case
    }
    # v1 ids are kept, and the entry points at the v1 row it came from
    refs = dict(dst.execute(sa.text("SELECT code, source_ref FROM mod_assets.assets")).all())
    assert refs["AST-0001"] == f"legacy:asset:{_id(1)}"


def test_every_register_condition_is_counted_and_reaches_the_census_and_the_gate() -> None:
    src, dst = _register_world()
    reports, maps = _run(src, dst)
    counts = maps.assumptions()["asset_register_basis"]
    assert counts == {
        # value columns, over EVERY source asset (1 cost, 2 functional cost, 4 book value, 5 impairment, 7 start date)
        ar.COUNT_VALUES_WAITING: 5,
        # no cost figure at all: 3 (zeros), 4, 5, 6, 7, 8, 9
        ar.COUNT_COST_MISSING: 7,
        ar.COUNT_SERIAL_WITHHELD: 4,  # 1 and 2 (same serial), 8 and 9 (same serial, other case)
        ar.COUNT_TAG_WITHHELD: 2,  # 1 and 7
        ar.COUNT_LOCATION_NO_SITE: 1,  # asset 1 (asset 4 never lands)
        ar.COUNT_PARENT_LINK: 1,
        ar.COUNT_HOLDER_NO_ASSIGNMENT: 1,  # asset 7: a custodian and no active assignment
        ar.COUNT_HOLDER_DIFFERS: 1,  # asset 1: the active assignment is e2's
        ar.COUNT_FULLY_DEPRECIATED: 1,  # asset 8
        ar.COUNT_IN_STORE: 1,  # asset 3
        ar.COUNT_UNDER_REPAIR: 0,
    }
    snapshot = {"asset": 9, "asset_assignment": 1}
    after = {
        d: dst.execute(sa.text(f"SELECT count(*) FROM {d}")).scalar_one()  # noqa: S608
        for d in (ASSETS_DEST, ASSIGNMENTS_DEST)
    }
    found = census.collect_assumptions(maps.assumptions(), (), snapshot)
    section = census.build_table_census(
        paid_claims_payable=0,
        walk_incomplete=0,
        apply=True,
        snapshot=snapshot,
        reports=list(reports.values()),
        skipped=(),
        generated_destinations=(),
        named_tables={},
        destination_before={ASSETS_DEST: 0, ASSIGNMENTS_DEST: 0},
        destination_after=after,
        landed_values={"checked": [], "unreadable": [], "unavailable": []},
        assumptions=found,
    )
    entries = {(e["source_table"], e["destination_table"]): e for e in section["entries"]}
    assets = entries[("asset", ASSETS_DEST)]
    # source = landed + refused, with the register counts as census assumptions on their real tables
    assert (assets["source_rows"], assets["imported"], assets["refused_rows"], assets["check1_balanced"]) == (
        9,
        6,
        3,
        True,
    )
    by_code = {(a["code"], a["source_table"], a["destination_table"]): a["count"] for a in found}
    # the census leaves out a zero count by design: every non-zero count is there, no zero one is
    for code, count in counts.items():
        assert by_code.get((code, "asset", ASSETS_DEST), 0) == count
    assert {c for c, _s, _d in by_code if c in counts} == {c for c, n in counts.items() if n}
    assert census.MAP_ASSUMPTION_TABLES["asset_register_basis"] == ("public.asset", ASSETS_DEST)
    assert census.MAP_ASSUMPTION_TABLES["asset_assignment_basis"] == ("public.asset_assignment", ASSIGNMENTS_DEST)
    # the gate lists every refusal family and every counted condition: an unruled run cannot pass
    families = rejection_gate.collect_families(census.attribute_exceptions(list(reports.values()), ()), section)
    codes = {key[3] for key in families}
    expected = {
        "transform_queue:asset_state_unmapped",
        "transform_queue:asset_code_unusable",
        "transform_queue:asset_name_unusable",
        *(f"assumption:{code}" for code, count in counts.items() if count),
    }
    assert expected <= codes
    verdict = rejection_gate.evaluate(
        rejection_gate.AllowList("apply", "rehearsal", "snap", "rev", None, {}, (), "f" * 64),
        families,
        section,
        mode="apply",
        snapshot_sha256="snap",
        candidate_revision="rev",
        purpose="rehearsal",
    )
    assert not verdict["passed"]
    assert expected <= {v["code"] for v in verdict["violations"] if v["kind"] == "unlisted_family"}


def test_a_refused_asset_is_not_counted_as_landing_but_its_values_still_wait_for_the_list() -> None:
    assets = [_asset(1, asset_number=" ", acquisition_cost="500", serial_number="X", location_id=_id(0xB1))]
    src, _dst = _world(assets)
    mapping, counts = ar.asset_basis(src)
    assert mapping[_id(1)] == {"_refusal": ar.REASON_CODE}
    assert counts[ar.COUNT_VALUES_WAITING] == 1  # the signed list covers every v1 asset
    assert counts[ar.COUNT_LOCATION_NO_SITE] == 0 and counts[ar.COUNT_SERIAL_WITHHELD] == 0  # it does not land


def test_values_are_counted_never_landed_and_never_refused() -> None:
    assets = [
        _asset(1, acquisition_cost="1000", accumulated_depreciation="400", net_book_value="600"),
        _asset(2, depreciation_start_date="2023-05-01"),
        _asset(3, acquisition_cost="0", net_book_value="0.000000", residual_value=None),
        _asset(4),
    ]
    src, dst = _world(assets)
    reports, maps = _run(src, dst)
    report = reports[ASSETS_DEST]
    assert report.written == 4 and report.exceptions == []  # a value is never a reason to refuse an asset
    counts = maps.assumptions()["asset_register_basis"]
    assert counts[ar.COUNT_VALUES_WAITING] == 2  # 1 and 2; zero amounts are not figures
    assert counts[ar.COUNT_COST_MISSING] == 3  # 2, 3, 4
    spec = next(s for s in _specs() if s.destination_table == ASSETS_DEST)
    # no value column is read into any destination column: all of them are residue (v1 archive) ...
    assert set(ar.VALUE_COLUMNS) <= set(spec.residue)
    assert not set(ar.VALUE_COLUMNS) & set(spec.column_map.values())
    assert {"currency_code", "depreciation_method", "useful_life_months", "remaining_life_months"} <= set(spec.residue)
    assert "insured_value" in spec.residue and "disposal_proceeds" in spec.residue
    # ... and the locked register has no column that could hold one
    columns = {c.name for c in Asset.__table__.columns}
    assert not [c for c in columns if any(word in c for word in ("cost", "deprec", "value", "amount", "price"))]
    # nothing reached a book, a depreciation line or an accounting event
    for table in FINANCE_TABLES:
        assert dst.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one() == 0, table  # noqa: S608


def test_a_held_asset_has_no_book_so_nothing_can_depreciate_it() -> None:
    # the importer never pairs a source with a book or a consequence: they are GENERATED (no row copy) ...
    for destination in (
        "mod_finance.asset_books",
        "mod_finance.depreciation_lines",
        "mod_finance.accounting_events",
        "mod_finance.accounting_consequences",
        "mod_finance.accounting_consequence_lines",
    ):
        pairings = [p for p in ALL_WAVE_PAIRINGS if p.destination == destination]
        assert pairings and all(p.source is None for p in pairings), destination
    # ... and the register states that the vehicle entries stay outside every value
    assert "legacy-vehicle:" in next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_finance.asset_books").note


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("IN_USE", "in_service"),
        ("NOT_IN_USE", "registered"),
        ("IN_STORE", "registered"),
        ("FAULTY", "out_of_service"),
        ("FULLY_DEPRECIATED", "in_service"),
    ],
)
def test_each_v1_status_seen_on_the_copy_lands_on_its_state(status, state) -> None:
    src, dst = _world([_asset(1, status=status)])
    reports, _maps = _run(src, dst)
    assert reports[ASSETS_DEST].written == 1
    assert _landed_assets(dst)["AST-0001"][0] == state


def test_shared_serials_are_withheld_from_both_and_the_destination_would_have_refused_the_second() -> None:
    src, dst = _world(
        [_asset(1, serial_number="SN-9"), _asset(2, serial_number="SN-9"), _asset(3, serial_number="SN-3")]
    )
    reports, maps = _run(src, dst)
    assert reports[ASSETS_DEST].written == 3 and reports[ASSETS_DEST].exceptions == []
    landed = _landed_assets(dst)
    assert [landed[c][1] for c in ("AST-0001", "AST-0002", "AST-0003")] == [None, None, "SN-3"]
    assert maps.assumptions()["asset_register_basis"][ar.COUNT_SERIAL_WITHHELD] == 2
    # without the rule the unique key refuses the second asset: the register would be shorter by one
    with pytest.raises(sa.exc.IntegrityError):
        _insert(
            dst,
            "mod_assets.assets",
            [
                {
                    "id": n,
                    "tenant_id": TENANT,
                    "code": n,
                    "name": n,
                    "kind": "K",
                    "serial_number": "SN-9",
                    "state": "registered",
                    "condition": "good",
                    "created_at": "x",
                    "updated_at": "x",
                }
                for n in ("a", "b")
            ],
        )


def test_a_serial_shared_with_an_asset_that_does_not_land_is_not_withheld() -> None:
    src, dst = _world([_asset(1, serial_number="SN-9"), _asset(2, serial_number="SN-9", status="BOGUS")])
    reports, maps = _run(src, dst)
    assert reports[ASSETS_DEST].written == 1
    assert _landed_assets(dst)["AST-0001"][1] == "SN-9"
    assert maps.assumptions()["asset_register_basis"][ar.COUNT_SERIAL_WITHHELD] == 0


# --- the holder: assignments ------------------------------------------------------------------------------------------


def _assignment_world():
    assets = [_asset(n) for n in range(1, 7)]
    assignments = [
        _assignment(1, 1, "e1", condition_on_issue="GOOD"),
        _assignment(2, 2, "e1", "RETURNED", returned_on="2024-02-01", condition_on_return="FAIR"),
        _assignment(3, 3, "e1", "TRANSFERRED"),  # v1 sets no end date on a transfer
        _assignment(4, 3, "e2", issued_on="2024-03-01", transfer_from_assignment_id=_id(0x1003)),
        _assignment(5, 4, "e1"),  # two active assignments for one asset: neither is chosen
        _assignment(6, 4, "e2"),
        _assignment(7, 5, "e1", returned_on="2024-03-01"),  # active, with an end date: contradicts itself
        _assignment(8, 6, "e1", "issued"),  # not a v1 word
        _assignment(9, 2, "e1", "LOST", condition_on_return="mint"),  # not a v1 condition
        _assignment(10, 2, "e2", "LOST"),  # closed, no end date, lands and is counted
    ]
    return _world(assets, assignments)


def test_assignments_land_through_closed_maps_and_the_holder_rules_refuse_by_name() -> None:
    src, dst = _assignment_world()
    reports, maps = _run(src, dst)
    report = reports[ASSIGNMENTS_DEST]
    assert (report.source_total, report.written, report.refused) == (10, 5, 5)
    assert _reasons(report) == {
        _id(0x1005): "transform_queue:asset_assignment_two_active_for_one_asset",
        _id(0x1006): "transform_queue:asset_assignment_two_active_for_one_asset",
        _id(0x1007): "transform_queue:asset_assignment_active_with_end_date",
        _id(0x1008): "transform_queue:asset_assignment_status_unmapped",
        _id(0x1009): "transform_queue:asset_assignment_condition_unmapped",
    }
    assert all("issued" not in e.reason and "mint" not in e.reason for e in report.exceptions)
    rows = {
        r[0]: tuple(r[1:])
        for r in dst.execute(
            sa.text(
                "SELECT id, status, custodian_id, ended_on, condition_on_issue, condition_on_return, "
                "preceding_assignment_id FROM mod_assets.asset_assignments"
            )
        )
    }
    assert rows == {
        _id(0x1001): ("active", "p1", None, "good", None, None),
        _id(0x1002): ("returned", "p1", "2024-02-01", None, "fair", None),
        _id(0x1003): ("transferred", "p1", None, None, None, None),
        _id(0x1004): ("active", "p2", None, None, None, _id(0x1003)),  # the transfer link is set after all landed
        _id(0x100A): ("lost", "p2", None, None, None, None),
    }
    # the one-active rule of the destination is real: it would have refused the second of the two
    with pytest.raises(sa.exc.IntegrityError):
        _insert(
            dst,
            "mod_assets.asset_assignments",
            [
                {
                    "id": n,
                    "tenant_id": TENANT,
                    "asset_id": _id(4),
                    "custodian_id": "p1",
                    "starts_on": "x",
                    "status": "active",
                    "created_at": "x",
                    "updated_at": "x",
                }
                for n in ("a", "b")
            ],
        )
    # the closed assignments v1 left without an end date are counted: the transfer and the lost one, not the refused row
    assert maps.assumptions()["asset_assignment_basis"] == {ar.COUNT_CLOSED_WITHOUT_END: 2}


def test_an_unlisted_condition_or_status_is_never_passed_through() -> None:
    src, dst = _world(
        [_asset(1)],
        [_assignment(1, 1, condition_on_issue="Good"), _assignment(2, 1, status="LOST", condition_on_issue="NEW")],
    )
    reports, _maps = _run(src, dst)
    assert _reasons(reports[ASSIGNMENTS_DEST]) == {_id(0x1001): "transform_queue:asset_assignment_condition_unmapped"}
    assert reports[ASSIGNMENTS_DEST].written == 1


def _verdicts(assignments):
    src, _dst = _world([_asset(1)], assignments)
    return ar.judge_assignments(ar.read_assignments(src))


def test_two_active_assignments_are_judged_together_and_a_transfer_is_not_two_active() -> None:
    transfer = _verdicts(
        [
            _assignment(1, 1, "e1", "TRANSFERRED"),
            _assignment(2, 1, "e2", transfer_from_assignment_id=_id(0x1001)),
        ]
    )
    assert [v.refusal for v in transfer.values()] == [None, None]
    two = _verdicts([_assignment(1, 1, "e1"), _assignment(2, 1, "e2")])
    assert {v.refusal for v in two.values()} == {ar.REASON_TWO_ACTIVE}


def test_the_holder_counts_follow_the_assignment_not_the_custodian_column() -> None:
    assets = [
        _asset(1, custodian_employee_id="e1"),  # active assignment of e1: consistent
        _asset(2, custodian_employee_id="e1"),  # no assignment at all
        _asset(3, custodian_employee_id="e1"),  # only a returned assignment
        _asset(4, custodian_employee_id="e1"),  # active assignment of another employee
        _asset(5),  # no custodian recorded
    ]
    assignments = [
        _assignment(1, 1, "e1"),
        _assignment(2, 3, "e1", "RETURNED", returned_on="2024-02-01"),
        _assignment(3, 4, "e2"),
    ]
    src, _dst = _world(assets, assignments)
    _mapping, counts = ar.asset_basis(src)
    assert counts[ar.COUNT_HOLDER_NO_ASSIGNMENT] == 2  # assets 2 and 3
    assert counts[ar.COUNT_HOLDER_DIFFERS] == 1  # asset 4


# --- registration, wiring, vocabulary --------------------------------------------------------------------------------


def test_the_maps_are_registered_and_the_pairings_declare_them() -> None:
    assert {
        "asset_register_basis",
        "asset_assignment_basis",
        "asset_assignment_status_by_legacy",
        "asset_condition_by_legacy",
    } <= set(MAP_BUILDERS)
    assert {"asset_register_basis", "asset_assignment_basis"} <= set(COUNTED_MAP_BUILDERS)
    specs = _specs()
    assert unbuilt_maps(specs) == frozenset()
    assert required_maps(specs) >= {
        "asset_register_basis",
        "asset_assignment_basis",
        "asset_assignment_status_by_legacy",
        "asset_condition_by_legacy",
        "employee_party",
    }
    assets = next(p for p in ALL_WAVE_PAIRINGS if p.destination == ASSETS_DEST)
    assert assets.lookups["serial_number"] == ("asset_register_basis", "id", "serial_number")
    assert assets.lookups["tag"] == ("asset_register_basis", "id", "tag")
    assert assets.fk_rewrites == {"state": "asset_state_by_legacy"}
    assignments = next(p for p in ALL_WAVE_PAIRINGS if p.destination == ASSIGNMENTS_DEST)
    assert assignments.fk_rewrites["status"] == "asset_assignment_status_by_legacy"
    assert assignments.fk_rewrites["condition_on_issue"] == "asset_condition_by_legacy"
    assert assignments.fk_rewrites["condition_on_return"] == "asset_condition_by_legacy"
    assert assignments.lookups["ended_on"] == ("asset_assignment_basis", "id", "ended_on")
    assert assignments.deferred == ("preceding_assignment_id",)
    assert assignments.renames["expected_return_on"] == "expected_return_date"
    assert assignments.renames["preceding_assignment_id"] == "transfer_from_assignment_id"


def test_the_real_pairing_leaves_only_the_documented_assignment_columns_as_residue() -> None:
    spec = next(s for s in _specs() if s.destination_table == ASSIGNMENTS_DEST)
    # v1 returned_on and the transfer link are read (through the basis map and the deferred link), nothing else is lost
    assert set(spec.column_map.values()) >= {"expected_return_date", "transfer_from_assignment_id", "issued_on"}
    assert set(spec.residue) == {"returned_on"}  # read by asset_assignment_basis, not by a column of its own


def test_the_landed_check_reads_the_register_words_from_the_locked_module() -> None:
    declared = {(v.destination_table, v.column): v.allowed for v in landed_vocabulary.landed_vocabulary()}
    assert declared[(ASSETS_DEST, "state")] == {m.value for m in AssetState}
    assert declared[(ASSETS_DEST, "condition")] == {m.value for m in AssetCondition}
    assert declared[(ASSIGNMENTS_DEST, "status")] == {m.value for m in AssignmentStatus}
    for column in ("condition_on_issue", "condition_on_return"):
        assert declared[(ASSIGNMENTS_DEST, column)] == {m.value for m in AssetCondition}
    # the v1 upper-case names are never in a locked vocabulary, so a raw copy is always caught
    assert not any("ISSUED" in v or "FAULTY" in v for v in declared.values())


def test_required_source_columns_are_not_demanded_of_a_thin_extract() -> None:
    # SELECT * reads whatever the extract has: a missing column is NULL, never a failure of the map
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text("CREATE TABLE asset (asset_id TEXT, asset_number TEXT, asset_name TEXT, status TEXT)"))
    src.execute(sa.text("CREATE TABLE asset_assignment (asset_id TEXT, status TEXT)"))
    src.execute(sa.text("INSERT INTO asset VALUES ('a', 'N-1', 'Name', 'IN_USE')"))
    mapping, counts = ar.asset_basis(src)
    assert mapping == {"a": {"serial_number": None, "tag": None}}
    assert counts[ar.COUNT_VALUES_WAITING] == 0 and counts[ar.COUNT_COST_MISSING] == 1


# --- reconciliation ---------------------------------------------------------------------------------------------------


def _reconcile(src, dst, **kwargs):
    return ar.reconcile(src, dst, tenant_id=TENANT, value_tables=FINANCE_TABLES, **kwargs)


def test_the_reconciliation_balances_over_the_landed_register_and_names_each_refusal() -> None:
    src, dst = _register_world()
    _run(src, dst)
    rec = _reconcile(src, dst)
    assert (rec.source_assets, rec.landed, rec.refused, rec.destination_assets) == (9, 6, 3, 6)
    assert rec.by_reason == (
        ("asset_code_unusable", 1),
        ("asset_name_unusable", 1),
        ("asset_state_unmapped", 1),
    )
    assert (rec.source_assignments, rec.landed_assignments, rec.refused_assignments) == (1, 1, 0)
    assert rec.value_rows == tuple((t, 0) for t in FINANCE_TABLES)
    assert rec.findings == () and rec.balanced


def test_the_reconciliation_fails_on_a_book_a_lost_asset_a_changed_state_and_a_custodian_who_never_landed() -> None:
    src, dst = _register_world()
    _run(src, dst)
    dst.execute(sa.text("INSERT INTO mod_finance.asset_books VALUES ('b1', :t)"), {"t": TENANT})
    rec = _reconcile(src, dst)
    assert not rec.balanced and dict(rec.value_rows)["mod_finance.asset_books"] == 1  # a value row is never acceptable
    dst.execute(sa.text("DELETE FROM mod_finance.asset_books"))
    dst.execute(sa.text("DELETE FROM mod_assets.assets WHERE code = 'AST-0003'"))
    dst.execute(sa.text("UPDATE mod_assets.assets SET state = 'retired' WHERE code = 'AST-0001'"))
    dst.execute(sa.text("DELETE FROM parties WHERE id = 'p2'"))
    rec = _reconcile(src, dst)
    kinds = {f.kind for f in rec.findings}
    assert {
        ar.FINDING_MISSING,
        "state_changed",
        "custodian_is_not_a_landed_party",
    } <= kinds
    assert not rec.balanced


def test_an_unreadable_value_table_is_a_finding_not_zero() -> None:
    src, dst = _register_world()
    _run(src, dst)
    rec = ar.reconcile(src, dst, tenant_id=TENANT, value_tables=("mod_finance.no_such_table",))
    assert rec.value_rows == (("mod_finance.no_such_table", -1),)
    assert any(f.kind == "value_table_unreadable" for f in rec.findings) and not rec.balanced


def test_the_vehicle_register_entries_are_counted_apart_and_never_a_finding() -> None:
    src, dst = _world([_asset(1)])
    _run(src, dst)
    dst.execute(
        sa.text(
            "INSERT INTO mod_assets.assets (id, tenant_id, code, name, kind, state, condition, source_ref, "
            "created_at, updated_at) VALUES ('v1', :t, 'VEH-1', 'Van', 'VEHICLE', 'in_service', 'good', "
            "'legacy-vehicle:9', 'x', 'x')"
        ),
        {"t": TENANT},
    )
    rec = _reconcile(src, dst)
    assert (rec.landed, rec.minted_vehicle_entries, rec.destination_assets) == (1, 1, 2)
    assert rec.findings == () and rec.balanced
    # an entry that is neither a v1 asset nor a vehicle entry is a finding
    dst.execute(sa.text("UPDATE mod_assets.assets SET source_ref = 'other' WHERE id = 'v1'"))
    assert any(f.kind == "asset_in_destination_that_v1_never_held" for f in _reconcile(src, dst).findings)


def test_the_value_tables_include_the_v1_depreciation_runs() -> None:
    assert "mod_finance.depreciation_runs" in ar.VALUE_TABLES
    src, dst = _world([_asset(1)])
    _run(src, dst)
    dst.execute(sa.text("INSERT INTO mod_finance.depreciation_runs VALUES ('r1', :t)"), {"t": TENANT})
    rec = ar.reconcile(src, dst, tenant_id=TENANT, value_tables=FINANCE_TABLES)
    assert dict(rec.value_rows)["mod_finance.depreciation_runs"] == 1 and not rec.balanced


# --- review R-1: v1 depreciation runs are refused by name, whatever their status ------------------------------------


def test_every_v1_depreciation_run_is_refused_by_name_and_none_can_land() -> None:
    pairing = next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_finance.depreciation_runs")
    assert pairing.source == "public.depreciation_run"
    assert pairing.source_row_refusal is not None
    assert (pairing.source_row_refusal.source_key, pairing.source_row_refusal.reason) == (
        "run_id",
        "depreciation_run_not_migrated",
    )
    assert not pairing.renames and not pairing.lookups and not pairing.fk_rewrites  # no map can resurrect a row
    assert "never posted" not in (pairing.note or "")
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text("CREATE TABLE depreciation_run (run_id TEXT, status TEXT, total_depreciation NUMERIC)"))
    for key, status in (("r1", "CALCULATED"), ("r2", "POSTED"), ("r3", None)):
        src.execute(sa.text("INSERT INTO depreciation_run VALUES (:k, :s, 5)"), {"k": key, "s": status})
    table = sa.Table("depreciation_runs", sa.MetaData(), sa.Column("id", sa.String))
    specs, _generated = build_specs(
        (replace(pairing, source="depreciation_run"),),
        {"depreciation_run": ("run_id", "status", "total_depreciation")},
        {pairing.destination: table},
    )
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text("CREATE TABLE depreciation_runs (id TEXT)"))
    report = execute_transform(src, dst, specs[0])
    assert (report.source_total, report.written, report.refused) == (3, 0, 3)
    assert {e.reason for e in report.exceptions} == {"depreciation_run_not_migrated"}
    assert dst.execute(sa.text("SELECT count(*) FROM depreciation_runs")).scalar_one() == 0


# --- review R-3: merged states are counted --------------------------------------------------------------------------


def test_the_three_merged_states_are_each_counted_and_reach_the_census() -> None:
    assets = [
        _asset(1, status="FULLY_DEPRECIATED"),
        _asset(2, status="IN_STORE"),
        _asset(3, status="IN_STORE", asset_number=" "),  # refused: not counted as landing
        _asset(4, status="UNDER_REPAIR"),
        _asset(5, status="NOT_IN_USE"),  # lands registered too, but is not the store distinction
        _asset(6, status="IN_USE"),
    ]
    src, dst = _world(assets)
    _reports, maps = _run(src, dst)
    counts = maps.assumptions()["asset_register_basis"]
    assert counts[ar.COUNT_FULLY_DEPRECIATED] == 1
    assert counts[ar.COUNT_IN_STORE] == 1
    assert counts[ar.COUNT_UNDER_REPAIR] == 1
    found = census.collect_assumptions(maps.assumptions(), (), {"asset": 6, "asset_assignment": 0})
    by_code = {(a["code"], a["source_table"], a["destination_table"]) for a in found}
    for code in (ar.COUNT_FULLY_DEPRECIATED, ar.COUNT_IN_STORE, ar.COUNT_UNDER_REPAIR):
        assert (code, "asset", ASSETS_DEST) in by_code
    assert set(ar.MERGED_STATE_COUNTS) == {"FULLY_DEPRECIATED", "IN_STORE", "UNDER_REPAIR"}


# --- review R-2: the RIGHT holder, dates, conditions and link -------------------------------------------------------


def _two_holders():
    assets = [_asset(1), _asset(2)]
    assignments = [
        _assignment(1, 1, "e1", issued_on="2024-01-05", expected_return_date="2024-06-01", condition_on_issue="GOOD"),
        _assignment(2, 2, "e2", "TRANSFERRED"),
        _assignment(3, 2, "e1", issued_on="2024-03-01", transfer_from_assignment_id=_id(0x1002)),
    ]
    src, dst = _world(assets, assignments)
    _run(src, dst)
    return src, dst


def test_a_balanced_register_with_the_right_holders_has_no_finding() -> None:
    src, dst = _two_holders()
    rec = _reconcile(src, dst)
    assert rec.findings == () and rec.balanced


def test_swapped_holders_are_a_finding_though_both_are_landed_parties() -> None:
    src, dst = _two_holders()
    update = "UPDATE mod_assets.asset_assignments SET custodian_id = 'p2' WHERE id = :i"
    dst.execute(sa.text(update), {"i": _id(0x1001)})
    rec = _reconcile(src, dst)
    # p2 is a landed party, so the old check passed
    assert {f.kind for f in rec.findings} == {"assignment_holder_differs"}
    assert not rec.balanced


def test_an_extra_assignment_that_v1_never_held_is_a_finding() -> None:
    src, dst = _two_holders()
    dst.execute(
        sa.text(
            "INSERT INTO mod_assets.asset_assignments (id, tenant_id, asset_id, custodian_id, starts_on, status, "
            "created_at, updated_at) VALUES ('x1', :t, :a, 'p1', '2024-01-01', 'returned', 'x', 'x')"
        ),
        {"t": TENANT, "a": _id(1)},
    )
    rec = _reconcile(src, dst)
    assert "assignment_in_destination_that_v1_never_held" in {f.kind for f in rec.findings} and not rec.balanced


@pytest.mark.parametrize(
    ("column", "value", "kind"),
    [
        ("starts_on", "2020-01-01", "assignment_dates_differ"),
        ("ended_on", "2024-02-02", "assignment_dates_differ"),
        ("expected_return_on", "2030-01-01", "assignment_dates_differ"),
        ("condition_on_issue", "poor", "assignment_conditions_differ"),
        ("condition_on_return", "new", "assignment_conditions_differ"),
        ("asset_id", _id(9), "assignment_asset_differs"),
        ("preceding_assignment_id", None, "assignment_transfer_link_differs"),
    ],
)
def test_each_changed_assignment_field_is_a_finding(column: str, value, kind: str) -> None:
    src, dst = _two_holders()
    target = _id(0x1003) if column == "preceding_assignment_id" else _id(0x1001)
    update = f"UPDATE mod_assets.asset_assignments SET {column} = :v WHERE id = :i"  # noqa: S608
    dst.execute(sa.text(update), {"v": value, "i": target})
    assert kind in {f.kind for f in _reconcile(src, dst).findings}


@pytest.mark.parametrize(
    ("column", "value", "kind"),
    [
        ("name", "Other", "name_changed"),
        ("kind", "VAN", "kind_changed"),
        ("condition", "poor", "condition_changed"),
        ("location_id", "elsewhere", "site_changed"),
        ("acquired_on", "1999-09-09", "acquired_date_changed"),
        ("code", "CHANGED", "code_changed"),
        ("serial_number", "SN-X", "serial_or_tag_differs"),
        ("tag", "TAG-X", "serial_or_tag_differs"),
    ],
)
def test_each_changed_register_field_is_a_finding(column: str, value: str, kind: str) -> None:
    src, dst = _world([_asset(1, location_id=_id(0xB1))])
    _run(src, dst)
    update = f"UPDATE mod_assets.assets SET {column} = :v"  # noqa: S608
    dst.execute(sa.text(update), {"v": value})
    assert kind in {f.kind for f in _reconcile(src, dst).findings}


def test_an_asset_or_assignment_that_the_judgement_refuses_but_the_destination_holds_is_a_finding() -> None:
    src, dst = _world([_asset(1), _asset(2, asset_number=" ")], [_assignment(1, 1), _assignment(2, 1, "e2")])
    _run(src, dst)
    dst.execute(
        sa.text(
            "INSERT INTO mod_assets.assets (id, tenant_id, code, name, kind, state, condition, source_ref, "
            "created_at, updated_at) VALUES (:i, :t, 'c', 'n', 'LAPTOP', 'registered', 'good', 'legacy:x', 'x', 'x')"
        ),
        {"i": _id(2), "t": TENANT},
    )
    dst.execute(
        sa.text(
            "INSERT INTO mod_assets.asset_assignments (id, tenant_id, asset_id, custodian_id, starts_on, status, "
            "created_at, updated_at) VALUES (:i, :t, :a, 'p1', '2024-01-05', 'returned', 'x', 'x')"
        ),
        {"i": _id(0x1001), "t": TENANT, "a": _id(1)},
    )
    kinds = {f.kind for f in _reconcile(src, dst).findings}
    assert {"landed_but_judged_refused", "assignment_landed_but_judged_refused"} <= kinds


# --- review R-4: the totals must equal the receipt's ----------------------------------------------------------------


def test_the_reconciliation_totals_are_compared_with_the_receipt() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    totals = ar.receipt_totals(list(reports.values()))
    assert totals is not None and (totals.assets_landed, totals.assets_refused) == (6, 3)
    assert _reconcile(src, dst, receipt=totals).balanced
    wrong = replace(totals, assets_landed=totals.assets_landed + 1, assignments_refused=5)
    rec = _reconcile(src, dst, receipt=wrong)
    assert {(f.kind, f.scope) for f in rec.findings} == {
        ("receipt_total_differs", "assets_landed"),
        ("receipt_total_differs", "assignments_refused"),
    }
    assert not rec.balanced
    assert ar.receipt_totals([reports[ASSETS_DEST]]) is None  # a run that did not land both tables has no section


def test_the_receipt_section_is_balanced_or_fails_closed() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    section = ar.receipt_section(src, dst, list(reports.values()), None)
    assert section is not None and section["ran"] and section["balanced"] and section["findings"] == []
    assert section["assets"]["source"] == 9 and section["assets"]["landed"] == 6
    broken = sa.create_engine("sqlite://").connect()  # no tables at all: cannot run, so never balanced
    failed = ar.receipt_section(broken, broken, list(reports.values()), None)
    assert failed is not None and failed["ran"] is False and failed["balanced"] is False and failed["error"]
    assert failed["reason"] == "reconciliation_raised"


def test_neither_table_has_no_section_but_exactly_one_fails_instead_of_returning_nothing() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    assert ar.receipt_section(src, dst, [], None) is None  # neither ran: the gate still lists the missing tables
    for only in (ASSETS_DEST, ASSIGNMENTS_DEST):
        section = ar.receipt_section(src, dst, [reports[only]], None)
        assert section is not None and section["balanced"] is False and section["ran"] is False
        assert section["reason"] == "only_one_register_table_ran"


def test_a_dry_run_is_skipped_and_says_so_where_the_same_data_would_have_failed() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    dst.execute(sa.text("DELETE FROM mod_assets.asset_assignments"))
    dst.execute(sa.text("DELETE FROM mod_assets.assets"))  # a dry run writes nothing: the destination holds no asset
    wrong = ar.receipt_section(src, dst, list(reports.values()), None)
    assert wrong is not None and wrong["balanced"] is False and wrong["findings"]  # compared, it reports a loss
    skipped = ar.receipt_section(src, dst, list(reports.values()), None, dry_run=True)
    assert skipped == {"ran": False, "balanced": None, "reason": "dry_run", "error": None, "findings": []}


def test_findings_are_grouped_by_kind_and_scope_with_a_count() -> None:
    src, dst = _register_world()
    reports, _maps = _run(src, dst)
    dst.execute(sa.text("UPDATE mod_assets.assets SET name = 'changed'"))
    section = ar.receipt_section(src, dst, list(reports.values()), None)
    assert section is not None
    grouped = {(f["kind"], f["scope"]): f["count"] for f in section["findings"]}
    assert grouped[("name_changed", "")] == 6  # one line for six rows, not six lines
    assert len(section["findings"]) == len(grouped)


# --- review M-5 and M-6 ---------------------------------------------------------------------------------------------


def test_placeholder_serials_are_blank_and_never_withhold_a_real_pair() -> None:
    assets = [_asset(1, serial_number="N/A"), _asset(2, serial_number=" none "), _asset(3, serial_number="NULL")]
    src, dst = _world(assets)
    _run(src, dst)
    assert {v[1] for v in _landed_assets(dst).values()} == {None}
    _mapping, counts = ar.asset_basis(src)
    assert counts[ar.COUNT_SERIAL_WITHHELD] == 0  # three placeholders are not a shared identity


def test_a_holder_whose_only_assignments_are_refused_counts_as_without_a_holder() -> None:
    assets = [_asset(1, custodian_employee_id="e1"), _asset(2, custodian_employee_id="e1")]
    assignments = [_assignment(1, 1, "e1", condition_on_issue="mint"), _assignment(2, 2, "e1")]  # 1: refused
    src, _dst = _world(assets, assignments)
    _mapping, counts = ar.asset_basis(src)
    assert counts[ar.COUNT_HOLDER_NO_ASSIGNMENT] == 1  # asset 1: v2 will show no holder
    assert counts[ar.COUNT_HOLDER_DIFFERS] == 0
