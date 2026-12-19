"""Importer fix 5 (plan c0-remaining-migration-plan, section 2 F-1 and F-3) on SQLite stand-ins and metadata.

F-1: closed status/priority/costing maps for projects, tickets and stock items, checked against the LOCKED Starter
module enums; the landed-value check that keeps an unreadable landed word from ever passing the census.
F-3 is in tests/test_importer_rejection_gate.py (list scope and run purpose). No database server is needed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from erp_v2.importer import census, landed_vocabulary, snapshot
from erp_v2.importer import status_maps as sm
from erp_v2.importer.enrolment import MAP_BUILDERS, required_maps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

# Every label of the v1 enums, as read from dotmac_erp at 7f45538b (app/models/finance/core_org/project.py,
# app/models/support/ticket.py, app/models/inventory/item.py).
V1_LABELS = {
    "project_status_by_legacy": {"PLANNING", "ACTIVE", "ON_HOLD", "COMPLETED", "CANCELLED"},
    "project_priority_by_legacy": {"LOW", "MEDIUM", "HIGH", "CRITICAL"},
    "ticket_status_by_legacy": {"OPEN", "REPLIED", "ON_HOLD", "RESOLVED", "CLOSED"},
    "ticket_priority_by_legacy": {"LOW", "MEDIUM", "HIGH", "URGENT"},
    "item_costing_method_by_legacy": {"FIFO", "WEIGHTED_AVERAGE", "SPECIFIC_IDENTIFICATION", "STANDARD_COST"},
}


def _enum_values(enum: Any) -> set[str]:
    return {str(member.value) for member in enum}


def _locked_vocabularies() -> dict[str, set[str]]:
    from dotmac_inventory.contracts import CostingMethod
    from dotmac_projects.contracts import Priority as ProjectPriority
    from dotmac_projects.contracts import ProjectStatus
    from dotmac_ticketing.lifecycle import Priority as TicketPriority
    from dotmac_ticketing.lifecycle import Status as TicketStatus

    return {
        "project_status_by_legacy": _enum_values(ProjectStatus),
        "project_priority_by_legacy": _enum_values(ProjectPriority),
        "ticket_status_by_legacy": _enum_values(TicketStatus),
        "ticket_priority_by_legacy": _enum_values(TicketPriority),
        "item_costing_method_by_legacy": _enum_values(CostingMethod),
    }


@pytest.mark.parametrize("name", sorted(V1_LABELS))
def test_every_v1_label_is_mapped_or_a_named_refusal(name: str) -> None:
    reason, mapped, refused = sm.STATUS_MAP_SPECS[name]
    assert set(mapped) | set(refused) == V1_LABELS[name]
    built = sm.status_map(name)
    for label in V1_LABELS[name]:
        entry = built[label]
        assert entry == (mapped[label] if label in mapped else {sm.REFUSAL_KEY: reason})
    # NULL, a lower-case word, a v2 word and anything else are refused by name, never passed through
    assert built[None] == {sm.REFUSAL_KEY: reason} and built[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: reason}
    assert reason.endswith("_unmapped")
    assert not (set(V1_LABELS[name]) & {str(v) for v in built.values() if isinstance(v, str)})  # words really change
    assert MAP_BUILDERS[name](None, None) == built


@pytest.mark.parametrize("name", sorted(V1_LABELS))
def test_every_mapped_value_is_read_by_the_locked_starter_module(name: str) -> None:
    landed = set(sm.STATUS_MAP_SPECS[name][1].values())
    assert landed <= _locked_vocabularies()[name], (name, sorted(landed - _locked_vocabularies()[name]))


def test_the_ruled_words() -> None:
    assert sm.PROJECT_STATUS_MAPPED["PLANNING"] == "planned" and sm.PROJECT_STATUS_MAPPED["CANCELLED"] == "canceled"
    assert sm.PROJECT_STATUS_MAPPED["ACTIVE"] == "active" and sm.PROJECT_STATUS_MAPPED["ON_HOLD"] == "on_hold"
    # v1 REPLIED means "we replied" (plan, inferred): waiting on the customer, never `open`
    assert sm.TICKET_STATUS_MAPPED["REPLIED"] == "waiting_on_customer"
    assert sm.TICKET_STATUS_MAPPED["CLOSED"] == "closed" and sm.TICKET_STATUS_MAPPED["ON_HOLD"] == "on_hold"
    assert sm.ITEM_COSTING_METHOD_MAPPED["WEIGHTED_AVERAGE"] == "weighted_average"
    assert sm.PROJECT_PRIORITY_MAPPED["CRITICAL"] == "critical"


def _pairing(destination: str):
    return next(p for p in ALL_WAVE_PAIRINGS if p.destination == destination)


def test_the_pairings_declare_the_maps_and_the_project_dates() -> None:
    assert _pairing("mod_inventory.items").fk_rewrites == {"costing_method": "item_costing_method_by_legacy"}
    projects = _pairing("mod_projects.projects")
    assert projects.fk_rewrites == {"status": "project_status_by_legacy", "priority": "project_priority_by_legacy"}
    assert projects.renames == {"starts_at": "start_date", "due_at": "end_date"}
    assert _pairing("mod_tkt.tickets").fk_rewrites == {
        "status": "ticket_status_by_legacy",
        "priority": "ticket_priority_by_legacy",
    }
    for name in V1_LABELS:
        assert name in MAP_BUILDERS


def test_the_real_starter_tables_take_the_maps_and_the_dates() -> None:
    from dotmac_inventory.models import Item
    from dotmac_projects.models import Project
    from dotmac_ticketing.models import TenantTicket

    sources = {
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
            "project_type",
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
    pairings = [p for p in ALL_WAVE_PAIRINGS if p.source in sources]
    tables = {
        "mod_projects.projects": Project.__table__,
        "mod_tkt.tickets": TenantTicket.__table__,
        "mod_inventory.items": Item.__table__,
    }
    specs, _generated = build_specs(pairings, sources, tables)
    by_destination = {s.destination_table: s for s in specs}
    project = by_destination["mod_projects.projects"]
    assert project.column_map["starts_at"] == "start_date" and project.column_map["due_at"] == "end_date"
    assert project.column_map["status"] == "status" and project.column_map["priority"] == "project_priority"
    assert "start_date" not in project.residue and "end_date" not in project.residue
    ticket = by_destination["mod_tkt.tickets"]
    assert ticket.column_map["status"] == "status" and ticket.column_map["priority"] == "priority"
    item = by_destination["mod_inventory.items"]
    assert item.column_map["costing_method"] == "costing_method"
    for spec in (project, ticket, item):
        assert spec.missing_required == () and set(spec.fk_rewrites.values()) <= set(MAP_BUILDERS)
        assert required_maps([spec]) <= set(MAP_BUILDERS)


def _land(name: str, labels: dict[str, str | None]):
    """Run ``labels`` through the executor with the named closed map; returns (report, landed values)."""

    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE t (t_id TEXT, status TEXT)"))
        for key, label in labels.items():
            c.execute(sa.text("INSERT INTO t VALUES (:k, :s)"), {"k": key, "s": label})
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE t_out (id TEXT, status TEXT NOT NULL)"))
    spec = build_spec(
        source_table="t",
        destination_table="t_out",
        source_columns=("t_id", "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=False, has_default=False),
        ),
        renames={"id": "t_id"},
        fk_rewrites={"status": name},
    )
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec, id_maps={name: sm.status_map(name)})
        landed = dict(d_.execute(sa.text("SELECT id, status FROM t_out")).all())
    return report, landed


def test_the_executor_lands_ticket_words_and_refuses_the_rest_by_name() -> None:
    report, landed = _land(
        "ticket_status_by_legacy",
        {"a": "OPEN", "b": "REPLIED", "c": "BOGUS", "d": None, "e": "open", "f": "MERGED", "g": "CLOSED"},
    )
    assert landed == {"a": "open", "b": "waiting_on_customer", "g": "closed"}
    reasons = {e.source_key: e.reason for e in report.exceptions}
    assert reasons == dict.fromkeys("cdef", "transform_queue:ticket_status_unmapped")
    assert all("BOGUS" not in e.reason for e in report.exceptions)  # the word never reaches the receipt


def test_the_executor_refuses_an_unmapped_project_and_costing_word_by_name() -> None:
    report, landed = _land("project_status_by_legacy", {"a": "PLANNING", "b": "ARCHIVED", "c": None})
    assert landed == {"a": "planned"}
    assert {e.reason for e in report.exceptions} == {"transform_queue:project_status_unmapped"}
    report, landed = _land("item_costing_method_by_legacy", {"a": "FIFO", "b": "LIFO", "c": None})
    assert landed == {"a": "fifo"}
    assert {e.reason for e in report.exceptions} == {"transform_queue:inventory_item_costing_method_unmapped"}


# --- the landed-value check -------------------------------------------------------------------------------------------


def _table(metadata: sa.MetaData, name: str = "projects", column: str = "status") -> sa.Table:
    return sa.Table(
        name, metadata, sa.Column("id", sa.String), sa.Column("tenant_id", sa.String), sa.Column(column, sa.String)
    )


def _vocab(table: str = "projects", column: str = "status", allowed=("active", "planned")):
    return landed_vocabulary.VocabularyColumn(table, column, "dotmac-projects", frozenset(allowed))


def _check(rows: list[tuple[str, str, str | None]], *, tenant: str | None = "t1", **kwargs):
    engine = sa.create_engine("sqlite://")
    table = _table(sa.MetaData())
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE projects (id TEXT, tenant_id TEXT, status TEXT)"))
        for row in rows:
            c.execute(sa.text("INSERT INTO projects VALUES (:a, :b, :c)"), dict(zip("abc", row, strict=True)))
    with engine.connect() as c:
        return landed_vocabulary.check_landed_values(c, {"projects": table}, tenant, kwargs.pop("columns", (_vocab(),)))


def test_the_landed_check_passes_readable_words_and_counts_unreadable_ones_without_naming_them() -> None:
    clean = _check([("1", "t1", "active"), ("2", "t1", "planned"), ("3", "t1", None)])
    assert clean["unreadable"] == [] and clean["unavailable"] == []
    assert clean["checked"][0]["rows"] == 3 and clean["checked"][0]["unreadable_rows"] == 0
    dirty = _check([("1", "t1", "ACTIVE"), ("2", "t1", "ACTIVE"), ("3", "t1", "CANCELLED"), ("4", "t1", "active")])
    assert dirty["unreadable"] == ["projects.status"]
    entry = dirty["checked"][0]
    assert entry["unreadable_rows"] == 3 and entry["unreadable_words"] == 2  # counts only
    assert "ACTIVE" not in json.dumps(dirty) and "CANCELLED" not in json.dumps(dirty)


def test_the_landed_check_is_tenant_scoped_and_fails_closed_when_it_cannot_run() -> None:
    other_tenant = _check([("1", "t2", "ACTIVE")], tenant="t1")
    assert other_tenant["unreadable"] == []
    # a vocabulary column the table no longer has cannot be checked: unavailable, never "clean"
    engine = sa.create_engine("sqlite://")
    with engine.connect() as c:
        result = landed_vocabulary.check_landed_values(
            c, {"projects": _table(sa.MetaData())}, None, (_vocab(column="nope"),)
        )
    assert result["unavailable"] == ["projects.nope"] and result["unreadable"] == []
    # a table that is in the metadata but missing from the database holds no row
    with engine.connect() as c:
        absent = landed_vocabulary.check_landed_values(c, {"projects": _table(sa.MetaData())}, None, (_vocab(),))
    assert absent["unreadable"] == [] and absent["checked"][0]["rows"] == 0
    # a table that destination metadata does not carry cannot have been landed: listed, not failed
    with engine.connect() as c:
        unknown = landed_vocabulary.check_landed_values(c, {}, None, (_vocab(),))
    assert unknown["not_in_metadata"] == ["projects"] and unknown["unavailable"] == []


def test_the_vocabulary_is_read_from_the_locked_modules() -> None:
    declared = {(v.destination_table, v.column): v.allowed for v in landed_vocabulary.landed_vocabulary()}
    locked = _locked_vocabularies()
    assert declared[("mod_projects.projects", "status")] == locked["project_status_by_legacy"]
    assert declared[("mod_projects.projects", "priority")] == locked["project_priority_by_legacy"]
    assert declared[("mod_tkt.tickets", "status")] == locked["ticket_status_by_legacy"]
    assert declared[("mod_tkt.tickets", "priority")] == locked["ticket_priority_by_legacy"]
    assert declared[("mod_inventory.items", "costing_method")] == locked["item_costing_method_by_legacy"]
    # the v1 upper-case words are never in a locked vocabulary, so a raw copy is always caught
    assert not any(label in allowed for allowed in declared.values() for label in ("ACTIVE", "OPEN", "FIFO"))
    # every vocabulary column exists on the real Starter table
    from dotmac_inventory.models import Item
    from dotmac_projects.models import Project, ProjectTask
    from dotmac_ticketing.models import TenantTicket

    tables = {
        "mod_projects.projects": Project.__table__,
        "mod_projects.project_tasks": ProjectTask.__table__,
        "mod_tkt.tickets": TenantTicket.__table__,
        "mod_inventory.items": Item.__table__,
    }
    for table, column in declared:
        assert column in tables[table].c, (table, column)


def _census_with(landed: dict[str, Any] | None, **kwargs):
    src, dst = "main.invoices", "mod_payables.supplier_invoices"
    from erp_v2.importer.executor import TransformReport

    report = TransformReport(source_table=src, destination_table=dst, read=3, written=3, exceptions=[], source_total=3)
    return census.build_table_census(
        apply=True,
        snapshot={src: 3},
        reports=[report],
        skipped=(),
        generated_destinations=(),
        named_tables={},
        destination_before={dst: 0},
        destination_after={dst: 3},
        landed_values=landed,
        **kwargs,
    )


def test_an_unreadable_landed_word_means_the_census_is_never_proven() -> None:
    clean = {"checked": [], "unreadable": [], "unavailable": []}
    ok = _census_with(clean)
    assert ok["proven"] is True and ok["failures"]["landed_values_unreadable"] == []
    dirty = _census_with(
        {
            "checked": [{"destination_table": "mod_tkt.tickets"}],
            "unreadable": ["mod_tkt.tickets.status"],
            "unavailable": [],
        }
    )
    assert dirty["proven"] is False
    assert dirty["failures"]["landed_values_unreadable"] == ["mod_tkt.tickets.status"]
    assert dirty["landed_values"] == [{"destination_table": "mod_tkt.tickets"}]
    unavailable = _census_with({"checked": [], "unreadable": [], "unavailable": ["mod_inventory.items.costing_method"]})
    assert unavailable["proven"] is False
    assert unavailable["failures"]["landed_values_check_unavailable"] == ["mod_inventory.items.costing_method"]
    # a run that never took the check cannot prove either
    not_run = _census_with(None)
    assert not_run["proven"] is False and not_run["failures"]["landed_values_check_not_run"] is True


def test_an_unreadable_landed_word_cannot_be_ruled_away_through_the_gate() -> None:
    from erp_v2.importer import rejection_gate as gate

    section = _census_with({"checked": [], "unreadable": ["mod_tkt.tickets.status"], "unavailable": []})
    families = gate.collect_families([], section)
    assert not any("landed" in code for (_s, _d, _c, code) in families)  # no family: a ruling has nothing to name
    assert section["proven"] is False  # and `accepted` needs `proven`


# --- the manifest purpose --------------------------------------------------------------------------------------------


def _manifest_file(tmp_path: Path, **extra: Any) -> Path:
    path = tmp_path / "m.json"
    path.write_text(
        json.dumps(
            {
                "snapshot_sha256": "a" * 64,
                "source_database": "src",
                "destination_database": "dst",
                "candidate_revision": "rev",
                "tenant_extent": ["t"],
                **extra,
            }
        )
    )
    return path


def test_the_manifest_purpose_is_optional_but_closed(tmp_path: Path) -> None:
    assert snapshot.SnapshotManifest.load(_manifest_file(tmp_path)).purpose is None
    assert "purpose" not in snapshot.SnapshotManifest.load(_manifest_file(tmp_path)).as_dict()
    for purpose in ("rehearsal", "production"):
        loaded = snapshot.SnapshotManifest.load(_manifest_file(tmp_path, purpose=purpose))
        assert loaded.purpose == purpose and loaded.as_dict()["purpose"] == purpose
    for bad in ("prod", "", "Production", 1, ["production"]):
        with pytest.raises(snapshot.ManifestError):
            snapshot.SnapshotManifest.load(_manifest_file(tmp_path, purpose=bad))
