"""Importer fix 6 (project tasks) on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Lands v1 projects, milestones, tasks and assignees through the REAL pairings against the migrated destination, so every
value is judged by the real constraints and the real foreign keys:

* the tasks of two projects land with their whole hours, completion time (00:00 UTC), parent links (set after all tasks
  landed) and assignee rows; a parent in another project, a parent that was itself refused, a task whose project did not
  land and a task with an unusable hour value are named refusals and nothing lands orphaned;
* the assignee row of a refused task is refused as a foreign key parent absent (named, never an orphan row);
* the destination itself refuses a parent in another project (the composite parent key), which is why the importer
  must name it first;
* every NOT NULL column and every foreign key of the landed tables is accounted for by the pairings (walked against
  the real schema, not a copy of it);
* the reconciliation balances over the landed data, and the landed-value check finds every status word readable.

Source setup follows test_importer_fix5_pg.py: a throwaway schema per run, the pairings' sources rewritten to it, a
unique tenant per run, a source connection whose search_path carries the schema."""

from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyPerson, PartyType, Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli, project_tasks
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.landed_vocabulary import check_landed_values
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

TASKS = "mod_projects.project_tasks"
ASSIGNEES = "mod_projects.project_task_assignees"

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
    "public.milestone": (
        "milestone_id",
        "organization_id",
        "project_id",
        "milestone_code",
        "milestone_name",
        "description",
        "target_date",
        "actual_date",
        "status",
        "linked_task_id",
        "created_at",
        "updated_at",
    ),
    "public.task": (
        "task_id",
        "organization_id",
        "project_id",
        "parent_task_id",
        "ticket_id",
        "task_code",
        "task_name",
        "description",
        "status",
        "priority",
        "assigned_to_id",
        "start_date",
        "due_date",
        "actual_start_date",
        "actual_end_date",
        "estimated_hours",
        "actual_hours",
        "progress_percent",
        "created_at",
        "updated_at",
        "created_by_id",
        "updated_by_id",
        "erpnext_id",
        "last_synced_at",
    ),
}
SOURCE_DDL = {
    "project": (
        "project_id uuid, organization_id uuid, project_code text, project_name text, description text, "
        "start_date date, end_date date, status text, project_priority text"
    ),
    "milestone": (
        "milestone_id uuid, organization_id uuid, project_id uuid, milestone_code text, milestone_name text, "
        "description text, target_date date, actual_date date, status text, linked_task_id uuid, "
        "created_at timestamptz, updated_at timestamptz"
    ),
    "task": (
        "task_id uuid, organization_id uuid, project_id uuid, parent_task_id uuid, ticket_id uuid, task_code text, "
        "task_name text, description text, status text, priority text, assigned_to_id uuid, start_date date, "
        "due_date date, actual_start_date date, actual_end_date date, estimated_hours numeric(10,2), "
        "actual_hours numeric(10,2), progress_percent integer, created_at timestamptz, updated_at timestamptz, "
        "created_by_id uuid, updated_by_id uuid, erpnext_id text, last_synced_at timestamptz"
    ),
    "employee": "employee_id uuid, person_id uuid",
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_tenant(engine, tenant: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix6"))
        db.commit()


def _specs(schema: str):
    """The real pairings of projects, milestones, tasks and assignees, in landing order, over the throwaway schema."""

    order = (
        ("mod_projects.projects", "public.project"),
        (TASKS, "public.milestone"),
        (TASKS, "public.task"),
        (ASSIGNEES, "public.task"),
    )
    pairings = [
        replace(p, source=f"{schema}.{p.source.partition('.')[2]}")
        for destination, source in order
        for p in ALL_WAVE_PAIRINGS
        if (p.destination, p.source) == (destination, source)
    ]
    assert len(pairings) == 4
    columns = {f"{schema}.{name.partition('.')[2]}": cols for name, cols in SOURCES.items()}
    specs, _generated = build_specs(pairings, columns, cli._destination_tables())
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return specs


def test_every_not_null_column_and_foreign_key_of_the_landed_tables_is_accounted_for(engine) -> None:
    """Walk the REAL schema: nothing NOT NULL, and no foreign key, is left to a default the importer does not write."""

    specs = _specs("fix6_walk")
    with engine.connect() as c:
        inspector = sa.inspect(c)
        for table in ("project_tasks", "project_task_assignees"):
            full = f"mod_projects.{table}"
            columns = {col["name"]: col for col in inspector.get_columns(table, schema="mod_projects")}
            not_null = {name for name, col in columns.items() if not col["nullable"]}
            assert not_null, full
            for spec in (s for s in specs if s.destination_table == full):
                supplied = set(spec.column_map)
                for written in (spec.constants, spec.defaults, spec.run_supplied, spec.computed, spec.lookups):
                    supplied |= set(written)
                assert spec.missing_required == ()
                assert not_null <= supplied, (spec.source_table, full, sorted(not_null - supplied))
                for fk in inspector.get_foreign_keys(table, schema="mod_projects"):
                    local = fk["constrained_columns"]
                    # every column of a foreign key is written, set afterwards (deferred), or empty by v1's own
                    # choice (a nullable column of a key passes: MATCH SIMPLE)
                    assert all(col in supplied or col in spec.deferred or columns[col]["nullable"] for col in local), (
                        spec.source_table,
                        fk["name"],
                        local,
                    )
        # the composite parent key is why a parent in another project could never be linked
        parent_key = next(
            fk
            for fk in inspector.get_foreign_keys("project_tasks", schema="mod_projects")
            if fk["name"] == "fk_project_tasks_parent"
        )
        assert parent_key["constrained_columns"] == ["tenant_id", "project_id", "parent_task_id"]
        assert parent_key["referred_columns"] == ["tenant_id", "project_id", "id"]
        spec = next(s for s in specs if s.source_table.endswith(".task") and s.destination_table == TASKS)
        assert spec.deferred == ("parent_task_id",) and "parent_task_id" not in spec.run_supplied


def test_tasks_land_with_hierarchy_assignees_and_named_refusals_on_the_real_schema(engine) -> None:
    tenant, schema = uuid4(), f"fix6_{uuid4().hex[:12]}"
    _seed_tenant(engine, tenant)
    org = tenant
    proj1, proj2, ghost_project = uuid4(), uuid4(), uuid4()
    e1, e2, e3, p1, p2, p3 = (uuid4() for _ in range(6))  # p3 never lands as a party
    t = {name: uuid4() for name in ("root", "child", "other", "orphan", "gone", "neg", "solo", "done", "nobody", "ms")}
    sources = {
        "root": ("OPEN", "HIGH", "8.50", e1, proj1, None, None),
        "child": ("IN_PROGRESS", "LOW", "2", None, proj1, t["root"], None),
        "other": ("ON_HOLD", "URGENT", None, e1, proj2, t["root"], None),  # a parent in another project
        "orphan": ("OPEN", "MEDIUM", None, None, proj2, t["other"], None),  # its parent is refused
        "gone": ("OPEN", "MEDIUM", None, e2, ghost_project, None, None),  # its project is not in the extract
        "neg": ("OPEN", "MEDIUM", "-1", None, proj1, None, None),
        "solo": ("PENDING_REVIEW", "MEDIUM", "0.50", e2, proj2, None, None),
        "done": ("COMPLETED", "MEDIUM", "4", None, proj1, None, "2026-04-10"),
        "nobody": ("OPEN", "MEDIUM", None, e3, proj1, None, None),  # its assignee's person never landed
    }
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for name, ddl in SOURCE_DDL.items():
            c.exec_driver_sql(f"CREATE TABLE {name} ({ddl})")
        for key, number, code in ((proj1, "P-1", "Fibre"), (proj2, "P-2", "Mast")):
            c.execute(
                sa.text(
                    "INSERT INTO project VALUES (:i, :o, :n, :c, 'd', '2026-03-05', '2026-06-30', 'ACTIVE', 'HIGH')"
                ),
                {"i": key, "o": org, "n": number, "c": code},
            )
        for employee, person in ((e1, p1), (e2, p2), (e3, p3)):
            c.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})
        for name, (status, priority, hours, assignee, project, parent, end) in sources.items():
            c.execute(
                sa.text(
                    "INSERT INTO task VALUES (:i, :o, :pr, :pa, NULL, :code, :name, 'd', :s, :p, :a, "
                    "'2026-03-05', '2026-06-30', NULL, CAST(:end AS date), CAST(:h AS numeric), 0, 0, "
                    "'2026-01-02 09:00+00', NULL, NULL, NULL, NULL, NULL)"
                ),
                {
                    "i": t[name],
                    "o": org,
                    "pr": project,
                    "pa": parent,
                    "code": f"TASK-{name}",
                    "name": f"Task {name}",
                    "s": status,
                    "p": priority,
                    "a": assignee,
                    "end": end,
                    "h": hours,
                },
            )
        c.execute(
            sa.text(
                "INSERT INTO milestone VALUES (:i, :o, :pr, 'MS-1', 'Go live', 'd', '2026-09-30', NULL, 'PENDING', "
                "NULL, '2026-01-02 09:00+00', NULL)"
            ),
            {"i": t["ms"], "o": org, "pr": proj1},
        )
    with Session(engine) as db:  # the people that landed (the assignee soft parent reads the kernel parties)
        for person in (p1, p2):
            db.add(Party(id=person, tenant_id=tenant, party_type=PartyType.person, display_name=f"p{person.hex[:6]}"))
            db.flush()
            db.add(PartyPerson(party_id=person, first_name="First", last_name="Last"))
        db.commit()
    specs = _specs(schema)
    dest = engine.connect()
    try:
        dest.execute(sa.text("SET TIME ZONE 'Africa/Lagos'"))
        dest.commit()
        cli._set_destination_utc(dest)  # a v1 date lands at 00:00 UTC whatever the session zone was
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                (s.source_table.rpartition(".")[2], s.destination_table): execute_transform(
                    src, dest, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
            reasons = {(key, e.source_key): e.reason for key, report in reports.items() for e in report.exceptions}
            by_name = {v: k for k, v in t.items()}

            def refused(table: str, name: str) -> str:
                return reasons[(("task", table), str(t[name]))]

            assert reports[("project", "mod_projects.projects")].complete
            assert reports[("milestone", TASKS)].complete
            # --- the named refusals; each task is refused for ONE reason
            assert refused(TASKS, "other") == "transform_queue:project_task_parent_other_project"
            assert refused(TASKS, "orphan") == "transform_queue:project_task_parent_refused"
            assert refused(TASKS, "neg") == "transform_queue:project_task_hours_unusable"
            assert refused(TASKS, "gone") == (
                "foreign key parent absent in destination mod_projects.projects (fk_project_tasks_project)"
            )
            task_report = reports[("task", TASKS)]
            assert (task_report.source_total, task_report.written, task_report.refused) == (9, 5, 4)
            # --- tasks, hours, completion time, parent links (set after all tasks landed)
            landed = {
                r["id"]: r
                for r in dest.execute(
                    sa.text(
                        "SELECT id, project_id, parent_task_id, title, status, priority, effort_hours, "
                        "starts_at AT TIME ZONE 'UTC' AS starts_at, due_at AT TIME ZONE 'UTC' AS due_at, "
                        "completed_at AT TIME ZONE 'UTC' AS completed_at "
                        "FROM mod_projects.project_tasks WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings()
            }
            assert {by_name[i]: r["effort_hours"] for i, r in landed.items()} == {
                "root": 8,  # 8.50: the fraction is counted, never rounded up
                "child": 2,
                "solo": 0,  # 0.50
                "done": 4,
                "nobody": 0,  # no estimate lands as 0 hours
                "ms": 0,
            }
            assert landed[t["child"]]["parent_task_id"] == t["root"] and landed[t["root"]]["parent_task_id"] is None
            assert (landed[t["root"]]["status"], landed[t["root"]]["priority"]) == ("todo", "high")
            assert landed[t["solo"]]["status"] == "review"
            assert landed[t["done"]]["status"] == "done"
            assert landed[t["done"]]["completed_at"] == datetime(2026, 4, 10)
            assert landed[t["root"]]["completed_at"] is None
            assert (landed[t["root"]]["starts_at"], landed[t["root"]]["due_at"]) == (
                datetime(2026, 3, 5),
                datetime(2026, 6, 30),
            )
            assert (landed[t["ms"]]["title"], landed[t["ms"]]["status"], landed[t["ms"]]["priority"]) == (
                "Go live",
                "todo",
                "medium",
            )
            assert landed[t["ms"]]["due_at"] == datetime(2026, 9, 30)  # the target date, at 00:00 UTC
            # --- assignees: one per assigned task that landed; the refused task's row is refused by name
            assignee_report = reports[("task", ASSIGNEES)]
            assert (assignee_report.source_total, assignee_report.not_applicable) == (9, 4)
            assert assignee_report.written == 2  # root (e1) and solo (e2)
            assert reasons[(("task", ASSIGNEES), str(t["other"]))] == (
                "foreign key parent absent in destination mod_projects.project_tasks (fk_project_task_assignees_task)"
            )
            assert reasons[(("task", ASSIGNEES), str(t["nobody"]))] == (
                "foreign key parent absent in destination parties (soft_parent:assignee_id)"
            )
            assert reasons[(("task", ASSIGNEES), str(t["gone"]))].startswith("foreign key parent absent in destination")
            assignees = {
                r["task_id"]: r["assignee_id"]
                for r in dest.execute(
                    sa.text(
                        "SELECT task_id, assignee_id FROM mod_projects.project_task_assignees WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings()
            }
            assert assignees == {t["root"]: p1, t["solo"]: p2}
            # --- the destination refuses a parent in another project itself (the importer must name it first)
            with pytest.raises(sa.exc.IntegrityError), dest.begin_nested():
                dest.execute(
                    sa.text("UPDATE mod_projects.project_tasks SET parent_task_id = :p WHERE id = :c"),
                    {"p": t["solo"], "c": t["child"]},
                )
            # --- the reconciliation balances over the landed data (3,797 = landed + named refusals, in miniature)
            rec = project_tasks.reconcile(src, dest)
            assert rec.source_tasks == 9 and rec.landed == 5 and rec.refused == 4 and rec.judged_refused == 3
            assert rec.by_reason == (
                ("project_not_landed", 1),
                ("project_task_hours_unusable", 1),
                ("project_task_parent_other_project", 1),
                ("project_task_parent_refused", 1),
            )
            assert dict((p, (s, n)) for p, s, n in rec.by_project) == {
                project_tasks.canonical(proj1): (5, 4),  # root, child, neg, done, nobody: neg refused
                project_tasks.canonical(proj2): (3, 1),  # other, orphan, solo: only solo lands
                project_tasks.canonical(ghost_project): (1, 0),
            }
            assert (rec.assigned_source, rec.assigned_landed, rec.assignee_rows) == (
                5,
                2,
                2,
            )  # nobody: named, not expected
            assert rec.residue_hours == Decimal("1.00")  # 0.50 (solo) + 0.50 (root, 8.50)
            assert rec.findings == (), rec.findings
            # importer small fixes 7 (N-2): the task whose person never landed is counted and named, not skipped
            assert rec.assignee_person_not_landed == 1
            assert rec.assignee_person_not_landed_tasks == (project_tasks.canonical(t["nobody"]),)
            # --- every landed word is readable by the owning module
            checked = check_landed_values(dest, cli._destination_tables(), tenant.hex)
            assert checked["unavailable"] == [] and checked["unreadable"] == [], checked
            assert maps.assumptions()["project_task_basis"] == {
                project_tasks.COUNT_HOURS_FRACTION: 2,
                project_tasks.COUNT_END_DATE_NOT_COMPLETION: 0,
                project_tasks.COUNT_DONE_WITHOUT_DATE: 0,
            }
    finally:
        dest.rollback()
        dest.execute(sa.text("RESET TIME ZONE"))
        dest.commit()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
