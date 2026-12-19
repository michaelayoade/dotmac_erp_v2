"""Importer fix 3 (people, assets, fleet, MODERATE) on SQLite stand-ins and metadata (no database server).

Covers: the asset state / lifecycle maps and the M2 condition assumption (counted), the M3 vehicle register-entry mint,
the M4 party rebuild from `public.people`, and the M1 migration's identity. The PostgreSQL landing is
tests/test_importer_fix3_pg.py (hosted CI only)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import patch

import sqlalchemy as sa
from dotmac_assets.models import Asset, AssetLifecycleEvent
from dotmac_kernel.models import Party, PartyPerson

from erp_v2 import migrate
from erp_v2.importer import minting
from erp_v2.importer import status_maps as sm
from erp_v2.importer.enrolment import EnrolmentMaps, asset_condition_basis
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.minting import MintContext, run_mint_step
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.wave2 import WAVE2_PAIRINGS, build_wave2_specs
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

UTC = timezone.utc
CTX = MintContext(tenant_id="t1", occurred_at=datetime(2026, 12, 19, tzinfo=UTC))


def _conn(*ddl: str) -> sa.Connection:
    conn = sa.create_engine("sqlite://").connect()
    for schema in ("public", "mod_assets"):
        conn.execute(sa.text(f"ATTACH DATABASE ':memory:' AS {schema}"))
    for statement in ddl:
        conn.execute(sa.text(statement))
    return conn


def _pairing(destination: str):
    return next(p for p in ALL_WAVE_PAIRINGS if p.destination == destination)


# --- M1: the migration ----------------------------------------------------------------------------------------------


def test_the_severity_migration_is_the_one_e2_head_and_its_id_fits_alembic_version() -> None:
    from erp_v2.migrations.versions import e2_0042_case_severity_moderate as migration

    assert migration.revision == "e2_0042_case_severity_moderate"
    assert len(migration.revision) <= 32  # alembic_version.version_num is varchar(32)
    assert migration.down_revision == "e2_0041_ar_hold_admissions"
    e2_heads = [h for h in migrate.EXPECTED_HEADS if h.startswith("e2_0")]
    assert e2_heads == [migration.revision]


def test_the_model_check_and_the_migration_agree_on_the_wider_set() -> None:
    from erp_v2.hr.discipline import DisciplinaryCase
    from erp_v2.migrations.versions import e2_0042_case_severity_moderate as migration

    texts = [str(getattr(c, "sqltext", "")) for c in DisciplinaryCase.__table__.constraints]
    assert "severity IN ('minor','moderate','major','gross')" in texts
    assert set(sm.CASE_SEVERITY_MAPPED.values()) == {"minor", "moderate", "major", "gross"}
    source = open(migration.__file__).read()
    up = "op.create_check_constraint(_CK, _TABLE, \"severity IN ('minor','moderate','major','gross')\")"
    down = "op.create_check_constraint(_CK, _TABLE, \"severity IN ('minor','major','gross')\")"
    assert source.count(up) == 1 and source.count(down) == 1  # upgrade widens, downgrade restores the old set


# --- 2.2: asset state, lifecycle events ------------------------------------------------------------------------------


def test_every_asset_state_label_is_mapped_and_lands_on_a_real_check_value() -> None:
    labels = {"IN_USE", "FULLY_DEPRECIATED", "NOT_IN_USE", "IN_STORE", "FAULTY", "UNDER_REPAIR", "RETIRED"}
    reason, mapped, refused = sm.STATUS_MAP_SPECS["asset_state_by_legacy"]
    assert set(mapped) == labels and refused == ()
    check = next(
        str(c.sqltext) for c in Asset.__table__.constraints if str(getattr(c, "sqltext", "")).startswith("state IN")
    )
    allowed = {item.strip().strip("'") for item in check[check.index("(") + 1 : check.index(")")].split(",")}
    assert set(mapped.values()) <= allowed
    assert {sm.ASSET_STATE_MAPPED[k] for k in ("IN_USE", "FULLY_DEPRECIATED")} == {"in_service"}
    assert {sm.ASSET_STATE_MAPPED[k] for k in ("NOT_IN_USE", "IN_STORE")} == {"registered"}
    assert {sm.ASSET_STATE_MAPPED[k] for k in ("FAULTY", "UNDER_REPAIR")} == {"out_of_service"}
    built = sm.status_map("asset_state_by_legacy")
    assert built[None] == {sm.REFUSAL_KEY: reason} and built[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: reason}


def test_the_event_state_map_lets_null_through_and_refuses_everything_else_unknown() -> None:
    built = sm.status_map("asset_event_state_by_legacy")
    assert None not in built  # an optional column: NULL is not an error
    assert built["IN_USE"] == "in_service"
    assert built[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: "asset_lifecycle_event_state_unmapped"}


def test_event_types_use_the_starter_names_and_ownership_changed_keeps_its_label() -> None:
    mapped = sm.ASSET_EVENT_TYPE_MAPPED
    assert mapped["STATE_CHANGED"] == "asset_state_changed" and mapped["LOCATION_CHANGED"] == "asset_location_changed"
    assert mapped["ASSIGNED"] == "assignment_started" and mapped["RETURNED"] == "assignment_returned"
    assert mapped["OWNERSHIP_TRANSFERRED"] == "assignment_transferred"
    assert mapped["OWNERSHIP_CHANGED"] == "OWNERSHIP_CHANGED"
    built = sm.status_map("asset_event_type_by_legacy")
    assert built[None] == {sm.REFUSAL_KEY: "asset_lifecycle_event_type_unmapped"}  # event_type is required
    # the free-form maintenance label is refused by name, never passed through
    assert built[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: "asset_lifecycle_event_type_unmapped"}


def test_the_asset_pairings_declare_the_maps() -> None:
    assets = _pairing("mod_assets.assets")
    assert assets.fk_rewrites == {"state": "asset_state_by_legacy"}
    assert assets.lookups["condition"] == ("asset_condition", "id", "condition")
    events = _pairing("mod_assets.asset_lifecycle_events")
    assert events.fk_rewrites == {
        "event_type": "asset_event_type_by_legacy",
        "previous_state": "asset_event_state_by_legacy",
        "new_state": "asset_event_state_by_legacy",
    }
    assert events.renames["previous_state"] == "previous_status" and events.renames["new_state"] == "new_status"


def _asset_landing(statuses: dict[str, str | None]) -> tuple[Any, dict[str, tuple[Any, ...]]]:
    pairing = _pairing("mod_assets.assets")
    src = _conn(
        "CREATE TABLE asset_category (category_id TEXT, category_code TEXT)",
        "INSERT INTO asset_category VALUES ('c1','LAPTOP')",
        "CREATE TABLE asset (asset_id TEXT, organization_id TEXT, asset_number TEXT, asset_name TEXT, "
        "category_id TEXT, status TEXT)",
        "CREATE TABLE asset_assignment (asset_id TEXT, issued_on TEXT, returned_on TEXT, "
        "condition_on_issue TEXT, condition_on_return TEXT)",
        "INSERT INTO asset_assignment VALUES ('IN_USE','2026-01-01',NULL,'Fair',NULL)",
    )
    for key, status in statuses.items():
        src.execute(
            sa.text("INSERT INTO asset VALUES (:k, 't1', :n, :n, 'c1', :s)"), {"k": key, "n": f"N-{key}", "s": status}
        )
    dst = _conn(
        "CREATE TABLE assets (id TEXT, tenant_id TEXT, code TEXT, name TEXT, kind TEXT, state TEXT, condition TEXT, "
        "serial_number TEXT, tag TEXT)"
    )
    spec = build_spec(
        source_table="asset",
        destination_table="assets",
        source_columns=("asset_id", "organization_id", "asset_number", "asset_name", "category_id", "status"),
        destination_columns=tuple(
            DestinationColumn(n, nullable=False, has_default=False)
            for n in ("id", "tenant_id", "code", "name", "kind", "state", "condition", "serial_number", "tag")
        ),
        renames=pairing.renames,
        fk_rewrites=pairing.fk_rewrites,
        lookups=pairing.lookups,
    )
    maps = EnrolmentMaps(src, dst)
    report = execute_transform(src, dst, spec, id_maps=maps.for_spec(spec))
    landed = {r[0]: tuple(r[1:]) for r in dst.execute(sa.text("SELECT id, state, condition FROM assets")).all()}
    return (report, maps), landed


def test_assets_land_with_the_mapped_state_and_the_assumed_condition() -> None:
    (report, maps), landed = _asset_landing(
        {
            "IN_USE": "IN_USE",  # has assignment evidence 'fair'
            "FAULTY": "FAULTY",
            "IN_STORE": "IN_STORE",
            "UNDER_REPAIR": "UNDER_REPAIR",
            "RETIRED": "RETIRED",
            "FULLY_DEPRECIATED": "FULLY_DEPRECIATED",
            "NOT_IN_USE": "NOT_IN_USE",
            "BOGUS": "BOGUS",
            "NULLED": None,
        }
    )
    assert landed == {
        "IN_USE": ("in_service", "fair"),  # evidence wins
        "FAULTY": ("out_of_service", "damaged"),  # M2: faulty is damaged
        "IN_STORE": ("registered", "good"),
        "UNDER_REPAIR": ("out_of_service", "good"),
        "RETIRED": ("retired", "good"),
        "FULLY_DEPRECIATED": ("in_service", "good"),
        "NOT_IN_USE": ("registered", "good"),
    }
    reasons = {e.source_key: e.reason for e in report.exceptions}
    assert reasons == dict.fromkeys(("BOGUS", "NULLED"), "transform_queue:asset_state_unmapped")
    assert all("BOGUS" not in e.reason for e in report.exceptions)  # the label never reaches the receipt
    # the condition assumption is counted over the source assets: 1 evidence, 1 damaged, 7 good
    # (importer fix 7: the register map is built for the same spec; its counts: test_importer_asset_register.py)
    assert maps.assumptions()["asset_condition"] == {
        "asset_condition_from_evidence": 1,
        "asset_condition_assumed_good": 7,
        "asset_condition_assumed_damaged": 1,
    }


def test_the_condition_basis_never_invents_evidence() -> None:
    src = _conn(
        "CREATE TABLE asset (asset_id TEXT, status TEXT)",
        "INSERT INTO asset VALUES ('a','IN_USE'), ('b','faulty'), ('c',NULL)",
        "CREATE TABLE asset_assignment (asset_id TEXT, issued_on TEXT, returned_on TEXT, "
        "condition_on_issue TEXT, condition_on_return TEXT)",
        "INSERT INTO asset_assignment VALUES ('a','2026-01-01',NULL,'excellent',NULL)",  # not an enum value
    )
    mapping, counts = asset_condition_basis(src)
    assert mapping == {"a": {"condition": "good"}, "b": {"condition": "damaged"}, "c": {"condition": "good"}}
    assert counts == {
        "asset_condition_from_evidence": 0,
        "asset_condition_assumed_good": 2,
        "asset_condition_assumed_damaged": 1,
    }


def test_lifecycle_events_map_state_and_type() -> None:
    pairing = _pairing("mod_assets.asset_lifecycle_events")
    src = _conn(
        "CREATE TABLE asset_lifecycle_event (event_id TEXT, organization_id TEXT, asset_id TEXT, event_type TEXT, "
        "event_at TEXT, previous_status TEXT, new_status TEXT)",
        "INSERT INTO asset_lifecycle_event VALUES "
        "('e1','t1','a1','STATE_CHANGED','2026-01-01','IN_USE','FAULTY'),"
        "('e2','t1','a1','ASSIGNED','2026-01-02',NULL,NULL),"
        "('e3','t1','a1','OWNERSHIP_CHANGED','2026-01-03',NULL,NULL),"
        "('e4','t1','a1','ASSET_SCHEDULED_TO_IN_PROGRESS','2026-01-04',NULL,NULL),"
        "('e5','t1','a1','STATE_CHANGED','2026-01-05','SCHEDULED','IN_USE')",
    )
    dst = _conn(
        "CREATE TABLE events (id TEXT, tenant_id TEXT, asset_id TEXT, event_type TEXT, occurred_at TEXT, "
        "previous_state TEXT, new_state TEXT)"
    )
    spec = build_spec(
        source_table="asset_lifecycle_event",
        destination_table="events",
        source_columns=(
            "event_id",
            "organization_id",
            "asset_id",
            "event_type",
            "event_at",
            "previous_status",
            "new_status",
        ),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("tenant_id", nullable=False, has_default=False),
            DestinationColumn("asset_id", nullable=False, has_default=False),
            DestinationColumn("event_type", nullable=False, has_default=False),
            DestinationColumn("occurred_at", nullable=False, has_default=False),
            DestinationColumn("previous_state", nullable=True, has_default=False),
            DestinationColumn("new_state", nullable=True, has_default=False),
        ),
        renames=pairing.renames,
        fk_rewrites=pairing.fk_rewrites,
    )
    report = execute_transform(src, dst, spec, id_maps=EnrolmentMaps(src, dst).for_spec(spec))
    landed = {
        r[0]: tuple(r[1:]) for r in dst.execute(sa.text("SELECT id, event_type, previous_state, new_state FROM events"))
    }
    assert landed == {
        "e1": ("asset_state_changed", "in_service", "out_of_service"),
        "e2": ("assignment_started", None, None),
        "e3": ("OWNERSHIP_CHANGED", None, None),
    }
    assert {e.source_key: e.reason for e in report.exceptions} == {
        "e4": "transform_queue:asset_lifecycle_event_type_unmapped",
        "e5": "transform_queue:asset_lifecycle_event_state_unmapped",
    }
    assert {c.name for c in AssetLifecycleEvent.__table__.columns} >= {"previous_state", "new_state", "event_type"}


# --- 2.3 (M3): the vehicle register entries --------------------------------------------------------------------------

_ASSETS_DDL = (
    "CREATE TABLE mod_assets.assets (id TEXT, tenant_id TEXT, code TEXT, name TEXT, kind TEXT, serial_number TEXT, "
    "description TEXT, state TEXT, condition TEXT, source_ref TEXT, created_at TEXT, updated_at TEXT)"
)


_VEHICLE_DDL = (
    "CREATE TABLE vehicle (vehicle_id TEXT, organization_id TEXT, vehicle_code TEXT, registration_number TEXT, "
    "vin TEXT, make TEXT, model TEXT, status TEXT, ownership_type TEXT)"
)


def _vehicles() -> sa.Connection:
    rows = (
        ("v1", "t1", "V1", "REG-1", "VIN-AAA", "Make", "Model", "ACTIVE", "OWNED"),  # exact VIN match with an asset
        ("v2", "t1", "V2", "REG-2", None, "Make", "Model", "ACTIVE", "LEASED"),  # no VIN; not owned
        ("v3", "t1", "V3", "REG-3", "DUP-1", None, None, "RESERVED", "OWNED"),  # two vehicles share a VIN ...
        ("v4", "t1", "V4", "REG-4", "dup-1", None, None, "MAINTENANCE", "RENTED"),  # ... in two spellings
        ("v5", "t1", "V5", "REG-5", "VIN-5", "Make", "Model", "DISPOSED", "OWNED"),
        ("v6", "t1", "TAKEN", "REG-6", None, None, None, "ACTIVE", "OWNED"),  # its code is held by another asset
        ("v7", "t1", "V7", "REG-7", None, None, None, "WEIRD", "OWNED"),  # a status with no asset state
        ("v8", "t2", "V8", "REG-8", None, None, None, "ACTIVE", "OWNED"),  # another organisation (L-4)
        ("v9", "t1", "V9", "REG-9", "vin-aaa", None, None, "ACTIVE", "OWNED"),  # the VIN of v1's asset too (L-3)
    )
    conn = _conn(_VEHICLE_DDL)
    for row in rows:
        conn.execute(
            sa.text("INSERT INTO vehicle VALUES (:a,:b,:c,:d,:e,:f,:g,:h,:i)"), dict(zip("abcdefghi", row, strict=True))
        )
    return conn


def _dest_assets() -> sa.Connection:
    dst = _conn(_ASSETS_DDL)
    dst.execute(sa.text("INSERT INTO mod_assets.assets (id, code, serial_number) VALUES ('a1','A-1','VIN-AAA')"))
    dst.execute(sa.text("INSERT INTO mod_assets.assets (id, code, serial_number) VALUES ('a2','TAKEN',NULL)"))
    return dst


def test_the_vehicle_mint_creates_one_register_entry_per_unmatched_vehicle() -> None:
    src, dst = _vehicles(), _dest_assets()
    first = run_mint_step("vehicle_assets", src, dst, CTX)
    assert first.refused is None and (first.created, first.existing) == (4, 0)
    assert sorted(first.blockers) == sorted(  # named, never guessed
        [
            "a vehicle code is already held by another asset",
            "a vehicle status has no asset state",
            "a vehicle belongs to another organisation than the run's tenant",
            "two vehicles carry the VIN of one existing asset",
        ]
    )
    assert first.details == {
        "vehicle_asset_minted": 4,
        "vehicle_asset_condition_assumed_good": 4,
        "vehicle_asset_serial_withheld_duplicate_vin": 2,
        "vehicle_asset_not_owned": 2,  # v2 LEASED, v4 RENTED: minted all the same, but counted
        "vehicle_asset_disposed_as_retired": 1,  # v5
    }
    assert first.tables == {"mod_assets.assets": 4}  # the census CHECK 2 reads this
    rows = {
        r[0]: tuple(r[1:])
        for r in dst.execute(
            sa.text(
                "SELECT source_ref, code, kind, serial_number, state, condition FROM mod_assets.assets "
                "WHERE source_ref IS NOT NULL"
            )
        )
    }
    assert rows == {
        "legacy-vehicle:v2": ("V2", "VEHICLE", None, "in_service", "good"),
        "legacy-vehicle:v3": ("V3", "VEHICLE", None, "in_service", "good"),  # duplicate VIN withheld
        "legacy-vehicle:v4": ("V4", "VEHICLE", None, "out_of_service", "good"),
        "legacy-vehicle:v5": ("V5", "VEHICLE", "VIN-5", "retired", "good"),
    }
    # M-2: every minted entry carries the exclusion marker, in the reference and in words
    marked = dst.execute(
        sa.text("SELECT count(*) FROM mod_assets.assets WHERE source_ref LIKE 'legacy-vehicle:%' AND description = :d"),
        {"d": minting.VEHICLE_ASSET_DESCRIPTION},
    ).scalar()
    assert marked == 4 and minting.VEHICLE_ASSET_SOURCE_PREFIX == "legacy-vehicle:"
    # an exact VIN match wins: v1 is not minted
    assert dst.execute(sa.text("SELECT count(*) FROM mod_assets.assets WHERE code = 'V1'")).scalar() == 0
    # the id is derived from the vehicle id: stable across runs
    minted = dst.execute(sa.text("SELECT id FROM mod_assets.assets WHERE source_ref = 'legacy-vehicle:v2'")).scalar()
    assert minted == minting._mint_id("vehicle_assets", "t1", "v2")


def test_the_vehicle_mint_is_idempotent_and_the_link_map_reads_it() -> None:
    src, dst = _vehicles(), _dest_assets()
    run_mint_step("vehicle_assets", src, dst, CTX)
    again = run_mint_step("vehicle_assets", src, dst, CTX)
    assert (again.created, again.existing) == (0, 4) and again.details["vehicle_asset_minted"] == 0
    assert dst.execute(sa.text("SELECT count(*) FROM mod_assets.assets")).scalar() == 2 + 4
    linked = EnrolmentMaps(src, dst).get("vehicle_asset")
    # v6, v7, v8 stay unlinked (refused by the lookup, by name); v9 links to the same asset as v1 (its profile is then
    # refused by the one-profile-per-asset rule: named at the mint)
    assert set(linked) == {"v1", "v2", "v3", "v4", "v5", "v9"}
    assert linked["v1"] == {"asset_id": "a1"}
    assert linked["v2"] == {"asset_id": minting._mint_id("vehicle_assets", "t1", "v2")}


def test_an_ambiguous_vin_is_a_blocker_not_a_mint_or_a_link() -> None:
    src = _conn(_VEHICLE_DDL, "INSERT INTO vehicle VALUES ('v1','t1','V1','R1','TWIN','m','m','ACTIVE','OWNED')")
    dst = _conn(_ASSETS_DDL)
    dst.execute(sa.text("INSERT INTO mod_assets.assets (id, code, serial_number) VALUES ('a1','A1','twin')"))
    dst.execute(sa.text("INSERT INTO mod_assets.assets (id, code, serial_number) VALUES ('a2','A2','TWIN')"))
    result = run_mint_step("vehicle_assets", src, dst, CTX)
    assert result.created == 0 and result.blockers == ["a vehicle VIN matches more than one asset serial number"]
    assert EnrolmentMaps(src, dst).get("vehicle_asset") == {}


def test_the_vehicle_mint_needs_a_tenant_and_is_registered_where_the_link_is_read() -> None:
    result = run_mint_step("vehicle_assets", _vehicles(), _dest_assets(), MintContext(tenant_id=None, occurred_at=None))
    assert result.refused is not None and "tenant_id" in result.refused
    assert minting.MAP_MINTS["vehicle_asset"] == "vehicle_assets"
    assert "mod_assets.assets" in minting.MINT_TARGET_TABLES
    from erp_v2.importer.enrolment import MAP_DESTINATION_DEPENDENCIES

    assert MAP_DESTINATION_DEPENDENCIES["vehicle_asset"] == frozenset({"mod_assets.assets"})


# --- 4 (M4): the party rebuild from public.people -------------------------------------------------------------------

LEGACY_PEOPLE = (
    "id",
    "organization_id",
    "first_name",
    "last_name",
    "display_name",
    "email",
    "phone",
    "status",
    "is_active",
    "created_at",
    "updated_at",
)


def _party_specs():
    import erp_v2.importer.wave2 as wave2

    pairings = tuple(p for p in WAVE2_PAIRINGS if p.destination in {"parties", "party_persons"})
    with patch.object(wave2, "WAVE2_PAIRINGS", pairings):
        specs, generated = build_wave2_specs(
            {"public.people": LEGACY_PEOPLE}, {"parties": Party.__table__, "party_persons": PartyPerson.__table__}
        )
    assert generated == ()
    return {s.destination_table: s for s in specs}


def test_both_party_pairings_read_public_people_and_leave_email_empty() -> None:
    specs = _party_specs()
    assert set(specs) == {"parties", "party_persons"}
    assert all(s.executable and s.source_table == "public.people" for s in specs.values())
    parties = specs["parties"]
    assert parties.column_map["id"] == "id" and parties.column_map["tenant_id"] == "organization_id"
    assert parties.column_map["is_active"] == "is_active"  # v1's own flag, not the projection's
    assert "email" not in parties.column_map and dict(parties.constants) == {"party_type": "person", "email": None}
    assert parties.lookups["display_name"] == ("person_party", "id", "display_name")
    persons = specs["party_persons"]
    assert persons.column_map == {"party_id": "id"}
    assert set(persons.lookups) == {"first_name", "last_name"}
    assert "email" in parties.residue and "phone" in parties.residue


def test_the_person_party_map_repeats_the_v1_projection_rule() -> None:
    long_name = "x" * 101
    src = _conn(
        "CREATE TABLE people (id TEXT, first_name TEXT, last_name TEXT, display_name TEXT)",
        "INSERT INTO people VALUES ('p1',' Ada ','Test','Ada T')",
        "INSERT INTO people VALUES ('p2','Bo ',' Test','   ')",  # blank display name falls back to the parts
        "INSERT INTO people VALUES ('p3',NULL,NULL,'Solo')",
        "INSERT INTO people VALUES ('p4','', '', NULL)",  # no name at all
    )
    for pid, first, display in (("p5", long_name, "Long"), ("p6", "A", "y" * 201)):  # a part / a name over the limit
        src.execute(sa.text("INSERT INTO people VALUES (:i, :f, 'T', :d)"), {"i": pid, "f": first, "d": display})
    mapping = EnrolmentMaps(src, _conn()).get("person_party")
    assert mapping["p1"] == {"display_name": "Ada T", "first_name": "Ada", "last_name": "Test"}
    assert mapping["p2"] == {"display_name": "Bo Test", "first_name": "Bo", "last_name": "Test"}
    assert mapping["p3"] == {"display_name": "Solo", "first_name": "", "last_name": ""}
    refused = {"_refusal": "person_party_projection_refused"}
    assert [mapping[k] for k in ("p4", "p5", "p6")] == [refused] * 3


def test_parties_and_their_person_rows_land_from_people_with_a_null_email() -> None:
    specs = _party_specs()
    src = _conn(
        "CREATE TABLE public.people (id TEXT, organization_id TEXT, first_name TEXT, last_name TEXT, "
        "display_name TEXT, email TEXT, phone TEXT, status TEXT, is_active INTEGER, created_at TEXT, updated_at TEXT)",
    )
    people = (
        ("p1", "Ada", "Test", "Ada T", "ada@example.test", 1),
        ("p2", "Bo", "Test", "", "bo@example.test", 0),  # resigned: inactive in v1
        ("p3", "", "", "", "nobody@example.test", 1),  # unrepresentable: refused in both tables
    )
    for pid, first, last, display, email, active in people:
        src.execute(
            sa.text("INSERT INTO public.people VALUES (:i,'t1',:f,:l,:d,:e,'0','x',:a,'2026-01-01','2026-01-02')"),
            dict(i=pid, f=first, l=last, d=display, e=email, a=active),
        )
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(
        sa.text(
            "CREATE TABLE parties (id TEXT, tenant_id TEXT, party_type TEXT, display_name TEXT, email TEXT, "
            "is_active INTEGER, created_at TEXT, updated_at TEXT)"
        )
    )
    dst.execute(sa.text("CREATE TABLE party_persons (party_id TEXT, first_name TEXT, last_name TEXT)"))
    maps = EnrolmentMaps(src, dst)
    reports = {n: execute_transform(src, dst, specs[n], id_maps=maps.for_spec(specs[n])) for n in specs}
    assert dst.execute(
        sa.text("SELECT id, display_name, is_active, email, party_type FROM parties ORDER BY id")
    ).all() == [
        ("p1", "Ada T", 1, None, "person"),
        ("p2", "Bo Test", 0, None, "person"),
    ]
    assert dst.execute(sa.text("SELECT party_id, first_name, last_name FROM party_persons ORDER BY 1")).all() == [
        ("p1", "Ada", "Test"),
        ("p2", "Bo", "Test"),
    ]
    for report in reports.values():
        assert [(e.source_key, e.reason) for e in report.exceptions] == [
            ("p3", "transform_queue:person_party_projection_refused")
        ]


def test_the_projection_tables_are_not_read_any_more() -> None:
    assert {p.source for p in WAVE2_PAIRINGS if p.destination in {"parties", "party_persons"}} == {"public.people"}
    assert WAVE2_PAIRINGS[0].destination == "parties"  # still first: parties before the employees that point at them


def test_the_vehicle_status_map_covers_every_v1_label_and_lands_on_real_asset_states() -> None:
    v1_labels = {"ACTIVE", "MAINTENANCE", "OUT_OF_SERVICE", "RESERVED", "DISPOSED"}  # v1 VehicleStatus
    assert set(minting._VEHICLE_STATE) == v1_labels
    check = next(
        str(c.sqltext) for c in Asset.__table__.constraints if str(getattr(c, "sqltext", "")).startswith("state IN")
    )
    allowed = {item.strip().strip("'") for item in check[check.index("(") + 1 : check.index(")")].split(",")}
    assert set(minting._VEHICLE_STATE.values()) <= allowed
    assert minting._VEHICLE_STATE["OUT_OF_SERVICE"] == "out_of_service"
    assert "disposed" not in minting._VEHICLE_STATE.values()  # a disposal is a recorded event this mint never makes


def test_every_mint_step_that_sets_details_is_registered_or_named_as_not_an_assumption() -> None:
    import inspect
    import re

    from erp_v2.importer import census

    setters = {name for name, fn in minting.MINT_STEPS if re.search(r"\.details\b|details=\{", inspect.getsource(fn))}
    assert {"vehicle_assets", "payee_bank_instructions"} <= setters  # the scan finds the known setters
    assert setters <= set(census.MINT_ASSUMPTION_TABLES) | set(census.MINT_NOT_ASSUMPTION), setters
