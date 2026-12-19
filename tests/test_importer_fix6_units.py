"""Importer fix 6 (project tasks, plan c0-remaining-migration-plan section 3.2): SQLite units.

v1 ``pm.task`` lands in ``mod_projects.project_tasks`` next to the milestones, and each assigned task gets one
``project_task_assignees`` row. These tests run the REAL pairings (built against the locked dotmac-projects tables)
through the executor over SQLite stand-ins, so each rule is judged where it acts:

* the closed word maps (targets checked against the locked enums; unknown, lower-case and NULL words are refused);
* the whole-source judgement: a parent in another project, a missing parent, a parent cycle, a parent that was itself
  refused (down the subtree), a task id that is also a milestone id, unusable titles and hours;
* fractional hours are never rounded silently (counted, with the exact residue in the reconciliation);
* completed_at only for COMPLETED tasks, at 00:00 UTC;
* assignee rows through the employee-to-person map, unassigned tasks counted as not applicable;
* every refusal and counted condition reaches the census and the rejection gate;
* the reconciliation (3,797 = landed + named refusals, per project and per status; assigned = assignee rows).

The real destination (constraints, foreign keys, NOT NULL columns) is judged in tests/test_importer_fix6_pg.py."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
import sqlalchemy as sa
from dotmac_projects.contracts import Priority, TaskStatus
from dotmac_projects.models import ProjectTask, ProjectTaskAssignee

from erp_v2.importer import census, project_tasks, rejection_gate
from erp_v2.importer import status_maps as sm
from erp_v2.importer.enrolment import COUNTED_MAP_BUILDERS, MAP_BUILDERS, EnrolmentMaps, required_maps, unbuilt_maps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.project_tasks import SourceTask, judge_tasks
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

TASKS_DEST = "mod_projects.project_tasks"
ASSIGNEES_DEST = "mod_projects.project_task_assignees"
TENANT = "t0000000000000000000000000000001"


def _id(n: int) -> str:
    return f"{n:032x}"


P1, P2 = _id(0xA1), _id(0xA2)

TASK_COLUMNS = (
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
)
MILESTONE_COLUMNS = (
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
)

_DEST_DDL = (
    "CREATE TABLE mod_projects.project_tasks (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
    "parent_task_id TEXT, template_task_id TEXT, title TEXT NOT NULL, description TEXT, status TEXT NOT NULL, "
    "priority TEXT NOT NULL, effort_hours INTEGER NOT NULL, starts_at TEXT, due_at TEXT, completed_at TEXT, "
    "created_by_id TEXT, is_active INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)",
    "CREATE TABLE mod_projects.project_task_assignees (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, "
    "project_id TEXT NOT NULL, task_id TEXT NOT NULL, assignee_id TEXT NOT NULL, created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL)",
    "CREATE TABLE mod_projects.projects (id TEXT PRIMARY KEY)",
    "CREATE TABLE parties (id TEXT PRIMARY KEY)",
)


def _task(n: int, project: str = P1, **overrides):
    row = dict.fromkeys(TASK_COLUMNS)
    row.update(
        task_id=_id(n),
        organization_id=TENANT,
        project_id=project,
        task_code=f"TASK-{n:04d}",
        task_name=f"Task {n}",
        status="OPEN",
        priority="MEDIUM",
        actual_hours=0,
        progress_percent=0,
        created_at="2026-01-02 09:00:00",
    )
    row.update(overrides)
    return row


def _milestone(n: int, project: str = P1, **overrides):
    row = dict.fromkeys(MILESTONE_COLUMNS)
    row.update(
        milestone_id=_id(n),
        organization_id=TENANT,
        project_id=project,
        milestone_code=f"MS-{n:04d}",
        milestone_name=f"Milestone {n}",
        target_date="2026-09-30",
        status="PENDING",
        created_at="2026-01-02 09:00:00",
    )
    row.update(overrides)
    return row


def _insert(conn, table: str, rows) -> None:
    for row in rows:
        names = ", ".join(row)
        marks = ", ".join(f":{c}" for c in row)
        conn.execute(sa.text(f"INSERT INTO {table} ({names}) VALUES ({marks})"), row)  # noqa: S608


def _world(tasks=(), milestones=None, employees=(("e1", "p1"),), parties=("p1",), projects=(P1, P2)):
    """(source connection, destination connection): v1 stand-ins and the two destination tables."""

    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE task ({', '.join(TASK_COLUMNS)})"))
    if milestones is not None:  # None: the extract holds no milestone table at all
        src.execute(sa.text(f"CREATE TABLE milestone ({', '.join(MILESTONE_COLUMNS)})"))
        _insert(src, "milestone", milestones)
    src.execute(sa.text("CREATE TABLE employee (employee_id TEXT, person_id TEXT)"))
    for employee, person in employees:
        src.execute(sa.text("INSERT INTO employee VALUES (:e, :p)"), {"e": employee, "p": person})
    _insert(src, "task", tasks)
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text("ATTACH DATABASE ':memory:' AS mod_projects"))
    for ddl in _DEST_DDL:
        dst.execute(sa.text(ddl))
    for project in projects:
        dst.execute(sa.text("INSERT INTO mod_projects.projects VALUES (:i)"), {"i": project})
    for party in parties:  # the people who landed as parties (an assignee must be one of them)
        dst.execute(sa.text("INSERT INTO parties VALUES (:i)"), {"i": party})
    return src, dst


def _specs(*, with_milestones: bool = True):
    sources = {"public.task": "task", "public.milestone": "milestone"}
    wanted = {TASKS_DEST, ASSIGNEES_DEST}
    pairings = [
        replace(p, source=sources[p.source])
        for p in ALL_WAVE_PAIRINGS
        if p.destination in wanted and p.source in sources and (with_milestones or p.source != "public.milestone")
    ]
    columns = {"task": TASK_COLUMNS, "milestone": MILESTONE_COLUMNS}
    tables = {TASKS_DEST: ProjectTask.__table__, ASSIGNEES_DEST: ProjectTaskAssignee.__table__}
    specs, _generated = build_specs(pairings, columns, tables)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return specs


def _run(src, dst, *, with_milestones: bool = True):
    maps = EnrolmentMaps(src, dst)
    reports = [
        execute_transform(src, dst, spec, id_maps=maps.for_spec(spec))
        for spec in _specs(with_milestones=with_milestones)
    ]
    return {(r.source_table, r.destination_table): r for r in reports}, maps


def _rows(dst, table: str, columns: str = "*"):
    return dst.execute(sa.text(f"SELECT {columns} FROM {table} ORDER BY id")).mappings().all()  # noqa: S608


def _reasons(report) -> dict[str, str]:
    return {e.source_key: e.reason for e in report.exceptions}


def _st(n: int, project: str = P1, **overrides) -> SourceTask:
    fields = {
        "key": _id(n),
        "project": project,
        "parent": None,
        "title": f"Task {n}",
        "status": "OPEN",
        "priority": "MEDIUM",
        "hours": None,
        "end_date": None,
    }
    fields.update(overrides)
    if fields["parent"] is not None and not isinstance(fields["parent"], str):
        fields["parent"] = _id(fields["parent"])
    return SourceTask(**fields)


# --- the closed word maps ---------------------------------------------------------------------------------------------


def test_the_word_maps_match_the_plan_and_every_target_is_a_locked_word() -> None:
    assert sm.TASK_STATUS_MAPPED == {
        "OPEN": "todo",
        "IN_PROGRESS": "in_progress",
        "PENDING_REVIEW": "review",
        "COMPLETED": "done",
        "CANCELLED": "canceled",
        "ON_HOLD": "blocked",
    }
    assert set(sm.TASK_STATUS_MAPPED.values()) <= {str(m.value) for m in TaskStatus}
    assert sm.TASK_PRIORITY_MAPPED == {"LOW": "low", "MEDIUM": "medium", "HIGH": "high", "URGENT": "urgent"}
    assert set(sm.TASK_PRIORITY_MAPPED.values()) <= {str(m.value) for m in Priority}
    assert set(sm.MILESTONE_STATUS_MAPPED.values()) <= {str(m.value) for m in TaskStatus}
    assert sm.MILESTONE_STATUS_MAPPED == {"PENDING": "todo", "ACHIEVED": "done", "CANCELLED": "canceled"}
    assert sm.MILESTONE_STATUS_REFUSED == ("MISSED",)


@pytest.mark.parametrize(
    ("name", "reason", "words"),
    [
        ("task_status_by_legacy", "project_task_status_unmapped", ("OPEN", "ON_HOLD", "COMPLETED")),
        ("task_priority_by_legacy", "project_task_priority_unmapped", ("LOW", "URGENT")),
        ("milestone_status_by_legacy", "project_milestone_status_unmapped", ("PENDING", "ACHIEVED", "CANCELLED")),
    ],
)
def test_each_map_is_closed_total_and_refuses_unknown_lowercase_and_null_words(name, reason, words) -> None:
    mapping = sm.status_map(name)
    refusal = {sm.REFUSAL_KEY: reason}
    assert mapping[sm.UNMAPPED_KEY] == refusal and mapping[None] == refusal
    for word in words:
        assert isinstance(mapping[word], str)
    assert not any(label.lower() in mapping for label in words)  # lower case is not a v1 word
    assert name in MAP_BUILDERS and MAP_BUILDERS[name](None, None) == mapping


def _land_status(name: str, labels: dict[str, str | None]):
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


def test_the_executor_lands_task_words_and_refuses_the_rest_by_name_without_the_word() -> None:
    report, landed = _land_status(
        "task_status_by_legacy",
        {"a": "ON_HOLD", "b": "PENDING_REVIEW", "c": "BOGUS", "d": None, "e": "open", "f": "Completed"},
    )
    assert landed == {"a": "blocked", "b": "review"}
    assert _reasons(report) == dict.fromkeys("cdef", "transform_queue:project_task_status_unmapped")
    assert all("BOGUS" not in e.reason for e in report.exceptions)


def test_a_missed_milestone_is_a_named_refusal_and_never_guessed() -> None:
    report, landed = _land_status("milestone_status_by_legacy", {"a": "ACHIEVED", "b": "MISSED", "c": "weird"})
    assert landed == {"a": "done"}
    assert _reasons(report) == dict.fromkeys("bc", "transform_queue:project_milestone_status_unmapped")


# --- landing, the hierarchy, hours, dates -----------------------------------------------------------------------------


def test_a_task_lands_with_its_words_dates_and_whole_hours_and_the_archive_columns_stay_out() -> None:
    src, dst = _world(
        [
            _task(
                1,
                status="IN_PROGRESS",
                priority="URGENT",
                estimated_hours=8,
                start_date="2026-03-05",
                due_date="2026-06-30",
                description="d",
                created_by_id=_id(0xC1),
                task_code="TASK-0001",
                actual_hours=3.5,
                progress_percent=40,
                ticket_id=_id(0xD1),
            )
        ],
        milestones=[],
    )
    reports, _maps = _run(src, dst)
    report = reports[("task", TASKS_DEST)]
    assert report.complete and report.written == 1
    (row,) = _rows(dst, "mod_projects.project_tasks")
    assert (row["id"], row["tenant_id"], row["project_id"], row["parent_task_id"]) == (_id(1), TENANT, P1, None)
    assert (row["title"], row["status"], row["priority"], row["effort_hours"]) == ("Task 1", "in_progress", "urgent", 8)
    assert (row["starts_at"], row["due_at"], row["completed_at"]) == ("2026-03-05", "2026-06-30", None)
    assert (row["is_active"], row["created_by_id"], row["template_task_id"]) == (1, _id(0xC1), None)
    spec = next(s for s in _specs() if s.source_table == "task" and s.destination_table == TASKS_DEST)
    # the task code, actual hours, percent done and the ticket link are in no destination column (archive only)
    assert {"task_code", "actual_hours", "progress_percent", "ticket_id"} <= set(spec.residue)
    assert not {"task_code", "actual_hours", "progress_percent", "ticket_id"} & set(spec.column_map.values())


def test_parent_links_are_set_after_all_tasks_land_in_the_same_project() -> None:
    # the child sorts BEFORE its parent: a direct insert would meet the parent link first
    src, dst = _world([_task(1, parent_task_id=_id(2)), _task(2), _task(3, parent_task_id=_id(1))], milestones=[])
    reports, _maps = _run(src, dst)
    spec = next(s for s in _specs() if s.source_table == "task" and s.destination_table == TASKS_DEST)
    assert spec.deferred == ("parent_task_id",)  # not part of the INSERT: set in the pass after every task has landed
    assert reports[("task", TASKS_DEST)].complete
    parents = {r["id"]: r["parent_task_id"] for r in _rows(dst, "mod_projects.project_tasks")}
    assert parents == {_id(1): _id(2), _id(2): None, _id(3): _id(1)}


def test_a_parent_in_another_project_is_a_named_refusal_and_the_parent_still_lands() -> None:
    src, dst = _world([_task(1), _task(2, P2, parent_task_id=_id(1)), _task(3, P2)], milestones=[])
    reports, _maps = _run(src, dst)
    report = reports[("task", TASKS_DEST)]
    assert _reasons(report) == {_id(2): "transform_queue:project_task_parent_other_project"}
    assert [r["id"] for r in _rows(dst, "mod_projects.project_tasks")] == [_id(1), _id(3)]
    assert (report.read, report.written, report.refused) == (3, 2, 1)


def test_a_task_whose_parent_was_itself_refused_is_refused_down_the_subtree() -> None:
    src, dst = _world(
        [
            _task(1, task_name="  "),  # the parent: no usable title
            _task(2, parent_task_id=_id(1)),
            _task(3, parent_task_id=_id(2)),  # a grandchild
            _task(4, status="WEIRD"),  # a second parent, refused by the status map
            _task(5, parent_task_id=_id(4)),
            _task(6),  # untouched
        ],
        milestones=[],
    )
    reports, _maps = _run(src, dst)
    reasons = _reasons(reports[("task", TASKS_DEST)])
    assert reasons == {
        _id(1): "transform_queue:project_task_title_unusable",
        _id(2): "transform_queue:project_task_parent_refused",
        _id(3): "transform_queue:project_task_parent_refused",
        _id(4): "transform_queue:project_task_status_unmapped",  # ONE named reason, not a second from the judgement
        _id(5): "transform_queue:project_task_parent_refused",
    }
    assert [r["id"] for r in _rows(dst, "mod_projects.project_tasks")] == [_id(6)]
    assert len(reports[("task", TASKS_DEST)].exceptions) == 5


def test_fractional_hours_land_as_whole_hours_are_counted_and_never_rounded() -> None:
    src, dst = _world(
        [
            _task(1, estimated_hours=7.75),
            _task(2, estimated_hours=7.99),
            _task(3, estimated_hours=2),
            _task(4, estimated_hours=None),
            _task(5, estimated_hours=0.5),
        ],
        milestones=[],
    )
    reports, maps = _run(src, dst)
    assert reports[("task", TASKS_DEST)].complete
    hours = {r["id"]: r["effort_hours"] for r in _rows(dst, "mod_projects.project_tasks")}
    assert hours == {_id(1): 7, _id(2): 7, _id(3): 2, _id(4): 0, _id(5): 0}  # 7.99 is 7, never 8
    assert maps.assumptions()["project_task_basis"] == {
        project_tasks.COUNT_HOURS_FRACTION: 3,  # 7.75, 7.99 and 0.5; whole hours and NULL are not residue
        project_tasks.COUNT_END_DATE_NOT_COMPLETION: 0,
        project_tasks.COUNT_DONE_WITHOUT_DATE: 0,
    }
    verdicts = judge_tasks([_st(1, hours=Decimal("7.75")), _st(2, hours=Decimal("0.5"))])
    assert verdicts[_id(1)].residue == Decimal("0.75") and verdicts[_id(2)].residue == Decimal("0.5")


@pytest.mark.parametrize("hours", [-1, -0.25, "not a number", float("nan"), 2**31])
def test_unusable_hours_are_a_named_refusal_not_a_clamp(hours) -> None:
    assert project_tasks.split_hours(hours) is None
    verdict = judge_tasks([_st(1, hours=hours)])[_id(1)]
    assert verdict.refusal == "project_task_hours_unusable" and verdict.blocked


def test_completed_at_is_the_end_date_of_a_completed_task_at_midnight_utc_and_otherwise_empty() -> None:
    src, dst = _world(
        [
            _task(1, status="COMPLETED", actual_end_date="2026-04-10"),
            _task(2, status="IN_PROGRESS", actual_end_date="2026-04-11"),  # an end date that is not a completion time
            _task(3, status="COMPLETED"),  # completed, v1 holds no date
        ],
        milestones=[],
    )
    reports, maps = _run(src, dst)
    assert reports[("task", TASKS_DEST)].complete
    done = {r["id"]: r["completed_at"] for r in _rows(dst, "mod_projects.project_tasks")}
    assert done == {_id(1): "2026-04-10 00:00:00+00:00", _id(2): None, _id(3): None}
    assert maps.assumptions()["project_task_basis"] == {
        project_tasks.COUNT_HOURS_FRACTION: 0,
        project_tasks.COUNT_END_DATE_NOT_COMPLETION: 1,
        project_tasks.COUNT_DONE_WITHOUT_DATE: 1,
    }


# --- the whole-source judgement ---------------------------------------------------------------------------------------


def test_parent_missing_self_parent_and_cycles_are_named_and_the_chain_into_a_cycle_follows() -> None:
    verdicts = judge_tasks(
        [
            _st(1, parent=2),  # 1 <-> 2: a cycle
            _st(2, parent=1),
            _st(3, parent=3),  # its own parent
            _st(4, parent=1),  # leads into the cycle
            _st(5, parent=0xFFFF),  # a parent that is not in the extract
            _st(6),
        ]
    )
    reasons = {key: v.refusal for key, v in verdicts.items()}
    assert reasons == {
        _id(1): "project_task_parent_cycle",
        _id(2): "project_task_parent_cycle",
        _id(3): "project_task_parent_cycle",
        _id(4): "project_task_parent_refused",
        _id(5): "project_task_parent_missing",
        _id(6): None,
    }


def test_a_task_id_that_is_also_a_milestone_id_is_refused_and_the_milestone_lands() -> None:
    src, dst = _world(
        [_task(1), _task(2)], milestones=[_milestone(1, milestone_name="Go live"), _milestone(3, status="MISSED")]
    )
    reports, _maps = _run(src, dst)
    assert _reasons(reports[("task", TASKS_DEST)]) == {
        _id(1): "transform_queue:project_task_id_collides_with_milestone"
    }
    assert _reasons(reports[("milestone", TASKS_DEST)]) == {_id(3): "transform_queue:project_milestone_status_unmapped"}
    rows = {r["id"]: (r["title"], r["status"], r["priority"]) for r in _rows(dst, "mod_projects.project_tasks")}
    assert rows == {_id(1): ("Go live", "todo", "medium"), _id(2): ("Task 2", "todo", "medium")}


def test_a_snapshot_without_a_milestone_table_has_no_clash_and_no_error() -> None:
    src, dst = _world([_task(1)], milestones=None)
    assert project_tasks.read_milestone_ids(src) == frozenset()
    reports, _maps = _run(src, dst, with_milestones=False)
    assert reports[("task", TASKS_DEST)].complete


def test_milestone_status_words_are_written_through_the_map_not_raw() -> None:
    src, dst = _world(
        [], milestones=[_milestone(1), _milestone(2, status="ACHIEVED"), _milestone(3, status="CANCELLED")]
    )
    _run(src, dst)
    statuses = {r["id"]: r["status"] for r in _rows(dst, "mod_projects.project_tasks")}
    assert statuses == {_id(1): "todo", _id(2): "done", _id(3): "canceled"}
    # the milestone's target date is carried as its due date (date only, stored as 00:00 UTC on PostgreSQL)
    assert {r["due_at"] for r in _rows(dst, "mod_projects.project_tasks")} == {"2026-09-30"}


# --- assignees --------------------------------------------------------------------------------------------------------


def test_assignees_go_through_the_employee_map_and_unassigned_tasks_are_counted_not_refused() -> None:
    src, dst = _world(
        [
            _task(1, assigned_to_id="e1"),
            _task(2),  # unassigned
            _task(3, assigned_to_id="ghost"),  # an employee the map does not know
        ],
        milestones=[],
    )
    reports, _maps = _run(src, dst)
    report = reports[("task", ASSIGNEES_DEST)]
    (row,) = _rows(dst, "mod_projects.project_task_assignees")
    assert (row["id"], row["task_id"], row["assignee_id"], row["tenant_id"], row["project_id"]) == (
        _id(1),
        _id(1),
        "p1",
        TENANT,
        P1,
    )
    assert (report.source_total, report.not_applicable, report.read, report.written) == (3, 1, 2, 1)
    assert _reasons(report) == {_id(3): "no employee_party id-map entry for source value"}
    spec = next(s for s in _specs() if s.destination_table == ASSIGNEES_DEST)
    assert spec.require_columns == ("assigned_to_id",) and spec.fk_rewrites == {"assignee_id": "employee_party"}


def test_the_assignee_spec_without_its_requirement_would_refuse_every_unassigned_task() -> None:
    # the control: the same rows with no `require_columns` (the rule removed) turn the unassigned task into a refusal
    src, dst = _world([_task(1, assigned_to_id="e1"), _task(2)], milestones=[])
    spec = replace(next(s for s in _specs() if s.destination_table == ASSIGNEES_DEST), require_columns=())
    report = execute_transform(src, dst, spec, id_maps=EnrolmentMaps(src, dst).for_spec(spec))
    assert report.not_applicable == 0 and report.written == 1 and report.refused == 1


# --- the census and the gate ------------------------------------------------------------------------------------------


def _full_world():
    return _world(
        [
            _task(1, assigned_to_id="e1", estimated_hours=1.5),
            _task(2, P2, parent_task_id=_id(1)),
            _task(3, P2, parent_task_id=_id(2)),
            _task(4, status="BOGUS"),
            _task(5, status="COMPLETED", actual_end_date="2026-04-10", assigned_to_id="e1"),
            _task(6, status="COMPLETED"),
            _task(7, status="OPEN", actual_end_date="2026-04-10"),
        ],
        milestones=[_milestone(9)],
    )


def _census_of(src, dst, reports, maps):
    snapshot = {"task": 7, "milestone": 1}
    after = {
        TASKS_DEST: dst.execute(sa.text("SELECT count(*) FROM mod_projects.project_tasks")).scalar_one(),
        ASSIGNEES_DEST: dst.execute(sa.text("SELECT count(*) FROM mod_projects.project_task_assignees")).scalar_one(),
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
        destination_before={TASKS_DEST: 0, ASSIGNEES_DEST: 0},
        destination_after=after,
        landed_values={"checked": [], "unreadable": [], "unavailable": []},
        assumptions=found,
    )
    return section, found


def test_every_refusal_and_counted_condition_reaches_the_census_and_the_gate() -> None:
    src, dst = _full_world()
    reports, maps = _run(src, dst)
    section, found = _census_of(src, dst, reports, maps)
    entries = {(e["source_table"], e["destination_table"]): e for e in section["entries"]}
    tasks = entries[("task", TASKS_DEST)]
    assignees = entries[("task", ASSIGNEES_DEST)]
    # source = landed + refused for the tasks; source = landed + not applicable + refused for the assignees
    assert (tasks["source_rows"], tasks["imported"], tasks["refused_rows"], tasks["check1_balanced"]) == (7, 4, 3, True)
    assert tasks["refused"] == {
        "transform_queue:project_task_parent_other_project": 1,
        "transform_queue:project_task_parent_refused": 1,
        "transform_queue:project_task_status_unmapped": 1,
    }
    assert (assignees["source_rows"], assignees["not_applicable"], assignees["imported"]) == (7, 5, 2)
    assert assignees["check1_balanced"] and section["proven"], section["failures"]
    # the counted conditions are census assumptions with their real tables, not a placeholder
    by_code = {(a["code"], a["source_table"], a["destination_table"]): a["count"] for a in found}
    assert by_code == {
        (project_tasks.COUNT_HOURS_FRACTION, "task", TASKS_DEST): 1,
        (project_tasks.COUNT_END_DATE_NOT_COMPLETION, "task", TASKS_DEST): 1,
        (project_tasks.COUNT_DONE_WITHOUT_DATE, "task", TASKS_DEST): 1,
    }
    assert census.MAP_ASSUMPTION_TABLES["project_task_basis"] == ("public.task", TASKS_DEST)
    # ... and the gate lists every refusal family and every counted condition: an unruled run cannot pass
    families = rejection_gate.collect_families(census.attribute_exceptions(list(reports.values()), ()), section)
    codes = {key[3] for key in families}
    assert codes == {
        "transform_queue:project_task_parent_other_project",
        "transform_queue:project_task_parent_refused",
        "transform_queue:project_task_status_unmapped",
        "assumption:task_hours_fraction_kept_as_residue",
        "assumption:task_end_date_not_carried",
        "assumption:task_done_without_end_date",
    }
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
    assert {v["code"] for v in verdict["violations"] if v["kind"] == "unlisted_family"} == codes


def test_a_task_that_would_not_land_is_not_also_a_counted_condition() -> None:
    # a refused task with fractional hours and an end date adds nothing to the counts (it is a named refusal)
    verdicts = judge_tasks(
        [_st(1, title=" "), _st(2, parent=1, hours=Decimal("1.5"), status="COMPLETED", end_date="2026-01-01")]
    )
    assert project_tasks.counts(verdicts) == dict.fromkeys(project_tasks.COUNTS, 0)


def test_the_maps_and_the_basis_are_registered_and_the_pairings_declare_them() -> None:
    assert {
        "task_status_by_legacy",
        "task_priority_by_legacy",
        "milestone_status_by_legacy",
        "project_task_basis",
    } <= set(MAP_BUILDERS)
    assert "project_task_basis" in COUNTED_MAP_BUILDERS
    specs = _specs()
    assert unbuilt_maps(specs) == frozenset()
    assert required_maps(specs) >= {
        "task_status_by_legacy",
        "task_priority_by_legacy",
        "milestone_status_by_legacy",
        "project_task_basis",
        "employee_party",
    }
    task_pairing = next(p for p in ALL_WAVE_PAIRINGS if p.source == "public.task" and p.destination == TASKS_DEST)
    assert task_pairing.deferred == ("parent_task_id",)
    assert task_pairing.fk_rewrites == {"status": "task_status_by_legacy", "priority": "task_priority_by_legacy"}
    assert task_pairing.renames == {"title": "task_name", "starts_at": "start_date", "due_at": "due_date"}
    assert task_pairing.lookups["effort_hours"] == ("project_task_basis", "id", "effort_hours")
    assert task_pairing.lookups["completed_at"] == ("project_task_basis", "id", "completed_at")


def test_required_columns_are_validated_when_the_spec_is_built() -> None:
    columns = (DestinationColumn("id", nullable=False, has_default=False),)
    kwargs = {
        "source_table": "t",
        "destination_table": "d",
        "source_columns": ("t_id", "a"),
        "destination_columns": columns,
    }
    assert build_spec(**kwargs, require_columns=("a",)).require_columns == ("a",)
    with pytest.raises(ValueError, match="absent from the source"):
        build_spec(**kwargs, require_columns=("nope",))
    with pytest.raises(ValueError, match="duplicate"):
        build_spec(**kwargs, require_columns=("a", "a"))


def test_an_assignee_who_never_landed_as_a_party_is_refused_by_name_and_the_task_still_lands() -> None:
    src, dst = _world(
        [_task(1, assigned_to_id="e1"), _task(2, assigned_to_id="e2")],
        milestones=[],
        employees=(("e1", "p1"), ("e2", "p9")),  # p9 was refused as a person: no party
    )
    reports, _maps = _run(src, dst)
    assert reports[("task", TASKS_DEST)].complete
    report = reports[("task", ASSIGNEES_DEST)]
    assert _reasons(report) == {
        _id(2): "foreign key parent absent in destination parties (soft_parent:assignee_id)",
    }
    assert [r["assignee_id"] for r in _rows(dst, "mod_projects.project_task_assignees")] == ["p1"]
    spec = next(s for s in _specs() if s.destination_table == ASSIGNEES_DEST)
    assert dict(spec.soft_parents) == {"assignee_id": "parties"}


# --- require_columns is pinned ------------------------------------------------------------------------------


def test_only_the_assignee_pairing_may_drop_rows_through_require_columns() -> None:
    from erp_v2.importer.cli import _ALL_PAIRINGS

    users = [(p.source, p.destination, p.require_columns) for p in _ALL_PAIRINGS if p.require_columns]
    assert users == [("public.task", ASSIGNEES_DEST, ("assigned_to_id",))]  # any new use needs a reviewed change


def test_require_columns_cannot_be_combined_with_a_refusal_an_exclusion_or_a_cutoff() -> None:
    from erp_v2.importer.spec import SourceRowRefusal
    from erp_v2.importer.sub_origin import SubOriginPolicy

    kwargs = {
        "source_table": "t",
        "destination_table": "d",
        "source_columns": ("t_id", "a", "dotmac_sub_id"),
        "destination_columns": (DestinationColumn("id", nullable=False, has_default=False),),
        "require_columns": ("a",),
    }
    with pytest.raises(ValueError, match="source-row refusal or a Sub-origin exclusion"):
        build_spec(**kwargs, source_row_refusal=SourceRowRefusal("t_id", "some_reason"))
    with pytest.raises(ValueError, match="source-row refusal or a Sub-origin exclusion"):
        build_spec(**kwargs, sub_origin=SubOriginPolicy.EXCLUDE)
    with pytest.raises(ValueError, match="history cutoff"):
        build_spec(**kwargs, history_cutoff="journal")


# --- the reconciliation -----------------------------------------------------------------------------------------------


def test_the_reconciliation_balances_per_project_and_per_status_and_names_every_difference() -> None:
    src, dst = _world(
        [
            _task(1, assigned_to_id="e1", estimated_hours=2.25),
            _task(2, status="COMPLETED", actual_end_date="2026-04-10", assigned_to_id="e1"),
            _task(3, P2, parent_task_id=_id(1)),  # refused: a parent in another project
            _task(4, P2, status="ON_HOLD"),
        ],
        milestones=[],
    )
    _run(src, dst)
    rec = project_tasks.reconcile(src, dst)
    assert rec.balanced and (rec.source_tasks, rec.landed, rec.refused, rec.judged_refused) == (4, 3, 1, 1)
    assert rec.by_reason == (("project_task_parent_other_project", 1),)
    assert rec.by_project == ((P1, 2, 2), (P2, 2, 1))
    assert rec.by_status == (("COMPLETED", 1, 1), ("ON_HOLD", 1, 1), ("OPEN", 2, 1))
    assert (rec.assigned_source, rec.assigned_landed, rec.assignee_rows) == (2, 2, 2)
    assert rec.residue_hours == Decimal("0.25")  # the fraction that was never landed
    # a status changed after landing, and an assignee row lost: each is a named finding
    dst.execute(sa.text("UPDATE mod_projects.project_tasks SET status = 'done' WHERE id = :i"), {"i": _id(1)})
    dst.execute(sa.text("DELETE FROM mod_projects.project_task_assignees WHERE task_id = :i"), {"i": _id(2)})
    broken = project_tasks.reconcile(src, dst)
    assert not broken.balanced
    assert {f.kind for f in broken.findings} == {"status_changed", "assignee_rows_differ_from_assigned_tasks"}


def _landed_world():
    src, dst = _world(
        [
            _task(1, assigned_to_id="e1"),
            _task(2, parent_task_id=_id(1)),
            _task(3, P2, parent_task_id=_id(1)),  # refused: a parent in another project
            _task(4, status="BOGUS"),  # refused by the status map
            _task(5, P2),
        ],
        milestones=[],
    )
    _run(src, dst)
    return src, dst


def _kinds(rec) -> set[str]:
    return {f.kind for f in rec.findings}


def test_the_reconciliation_counts_every_named_reason_and_balances_only_then() -> None:
    src, dst = _landed_world()
    rec = project_tasks.reconcile(src, dst)
    assert rec.balanced and (rec.source_tasks, rec.landed, rec.refused, rec.judged_refused) == (5, 3, 2, 1)
    assert rec.by_reason == (("project_task_parent_other_project", 1), ("project_task_status_unmapped", 1))
    # a task whose project did not land is named too (the foreign key guard refuses it on an apply)
    dst.execute(sa.text("DELETE FROM mod_projects.project_tasks WHERE id = :i"), {"i": _id(5)})
    dst.execute(sa.text("DELETE FROM mod_projects.projects WHERE id = :i"), {"i": P2})
    rec = project_tasks.reconcile(src, dst)
    assert rec.balanced and dict(rec.by_reason)[project_tasks.REASON_PROJECT_NOT_LANDED] == 1


def test_a_task_that_silently_goes_missing_is_a_finding_and_never_counted_as_refused() -> None:
    src, dst = _landed_world()
    dst.execute(sa.text("DELETE FROM mod_projects.project_tasks WHERE id = :i"), {"i": _id(5)})  # P2 is still landed
    rec = project_tasks.reconcile(src, dst)
    assert not rec.balanced and _kinds(rec) == {project_tasks.FINDING_MISSING}
    assert rec.refused == 2 and rec.landed == 2  # the missing task is in neither count
    assert rec.findings == (project_tasks.Finding(project_tasks.FINDING_MISSING, P2),)


def test_a_cleared_parent_link_is_a_finding() -> None:
    src, dst = _landed_world()
    dst.execute(sa.text("UPDATE mod_projects.project_tasks SET parent_task_id = NULL WHERE id = :i"), {"i": _id(2)})
    rec = project_tasks.reconcile(src, dst)
    assert not rec.balanced and _kinds(rec) == {"parent_link_differs"}


def test_a_wrong_parent_link_is_a_finding() -> None:
    src, dst = _landed_world()
    dst.execute(
        sa.text("UPDATE mod_projects.project_tasks SET parent_task_id = :p WHERE id = :i"), {"p": _id(5), "i": _id(2)}
    )
    assert _kinds(project_tasks.reconcile(src, dst)) == {"parent_link_differs"}


def test_a_changed_assignee_is_a_finding_even_when_the_row_count_is_right() -> None:
    src, dst = _landed_world()
    dst.execute(sa.text("UPDATE mod_projects.project_task_assignees SET assignee_id = 'someone-else'"))
    rec = project_tasks.reconcile(src, dst)
    assert not rec.balanced and _kinds(rec) == {"assignee_differs"}
    assert rec.assignee_rows == rec.assigned_landed == 1


def test_a_changed_status_and_a_changed_project_are_findings() -> None:
    src, dst = _landed_world()
    dst.execute(sa.text("UPDATE mod_projects.project_tasks SET status = 'done' WHERE id = :i"), {"i": _id(1)})
    dst.execute(sa.text("UPDATE mod_projects.project_tasks SET project_id = :p WHERE id = :i"), {"p": P2, "i": _id(2)})
    assert _kinds(project_tasks.reconcile(src, dst)) == {"status_changed", "project_changed"}


def test_an_assigned_task_whose_person_never_landed_is_counted_and_named_and_a_wrong_row_is_a_finding() -> None:
    # importer small fixes 7 (#120 review N-2): this branch used to skip such a task without a count, so one lost row
    # plus one wrong extra row for that person cancelled out in the totals
    src, dst = _world(
        [_task(1, assigned_to_id="e1"), _task(2, assigned_to_id="e2")],
        milestones=[],
        employees=(("e1", "p1"), ("e2", "p9")),  # p9 never landed as a party
    )
    _run(src, dst)
    rec = project_tasks.reconcile(src, dst)
    assert rec.balanced  # the executor refused that row by name: nothing is expected, nothing differs
    assert rec.assignee_person_not_landed == 1
    assert rec.assignee_person_not_landed_tasks == (_id(2),)
    assert (rec.assigned_source, rec.assigned_landed, rec.assignee_rows) == (2, 1, 1)
    # one row lost (task 1) and one wrong row added for the absent person (task 2): the totals still agree (1 = 1)
    dst.execute(sa.text("DELETE FROM mod_projects.project_task_assignees WHERE task_id = :i"), {"i": _id(1)})
    dst.execute(
        sa.text(
            "INSERT INTO mod_projects.project_task_assignees VALUES ('x', :t, :p, :i, 'p9', '2026-01-01', '2026-01-01')"
        ),
        {"t": TENANT, "p": P1, "i": _id(2)},
    )
    broken = project_tasks.reconcile(src, dst)
    assert not broken.balanced
    assert project_tasks.FINDING_ASSIGNEE_ROW_FOR_ABSENT_PERSON in _kinds(broken)
    assert broken.assignee_person_not_landed_tasks == (_id(2),)
