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
from dotmac_ticketing.models import TenantTicketComment

from erp_v2.importer import census
from erp_v2.importer.enrolment import MAP_BUILDERS, EnrolmentMaps, required_maps, unbuilt_maps
from erp_v2.importer.executor import execute_transform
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
        for p in ALL_WAVE_PAIRINGS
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


def _comments_world(comments, *, with_is_active: bool = True):
    src = sa.create_engine("sqlite://").connect()
    columns = [c for c in COMMENT_COLUMNS if with_is_active or c != "is_active"]
    src.execute(sa.text(f"CREATE TABLE ticket_comment ({', '.join(columns)})"))
    _insert(src, "ticket_comment", [{k: v for k, v in c.items() if k in columns} for c in comments])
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
        status="active",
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
