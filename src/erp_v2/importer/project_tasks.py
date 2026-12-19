"""Project tasks (importer-fix PR 6, plan c0-remaining-migration-plan section 3.2).

v1 ``pm.task`` becomes ``mod_projects.project_tasks`` (next to the v1 milestones, which land there too) and the
task's one assignee becomes a ``project_task_assignees`` row. This module holds the pure rules, so the import map
and the reconciliation judge a task the same way:

* a task is judged as a whole BEFORE any row lands, because the Starter table ties a parent to its child by
  ``(tenant, project, id)``: a parent in another project could never be linked, and a child must not land with a
  hierarchy that v1 never held. Such a task is refused by name (never re-parented, never orphaned);
* a task whose parent is refused is refused too (``project_task_parent_refused``), down the whole subtree: the hierarchy
  is either carried or the task is named, never silently flattened;
* v2 stores whole hours (``effort_hours``), v1 stores fractions: the whole part lands, the fraction is NEVER rounded
  away silently. It is counted (tasks and, in the reconciliation, the exact residue hours) and the count reaches the
  census and the gate;
* ``completed_at`` follows the Starter service (``completed_at`` is set only for ``done``): the v1 actual end date lands
  as the completion time of a COMPLETED task, at 00:00 UTC, and is otherwise counted as not carried;
* the task code, actual hours, percent done, ticket link and the dates of actual start stay in the v1 archive.

Counts, codes and names only: no title, id or hour value reaches a refusal reason or a count.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer import status_maps

TITLE_MAX: Final = 200  # mod_projects.project_tasks.title is String(200)
HOURS_MAX: Final = 2**31 - 1  # effort_hours is an Integer column

# Named refusals (stable codes; the census and the gate count them as ``transform_queue:<code>``). The status and
# priority words are refused by the closed maps (status_maps), with their own codes.
REASON_PARENT_OTHER_PROJECT: Final = "project_task_parent_other_project"
REASON_PARENT_MISSING: Final = "project_task_parent_missing"
REASON_PARENT_CYCLE: Final = "project_task_parent_cycle"
REASON_PARENT_REFUSED: Final = "project_task_parent_refused"
REASON_HOURS: Final = "project_task_hours_unusable"
REASON_TITLE: Final = "project_task_title_unusable"
REASON_ID_COLLISION: Final = "project_task_id_collides_with_milestone"

# Counted conditions (never refusals, never values): each reaches the census and becomes a gate family needing a ruling.
COUNT_HOURS_FRACTION: Final = "task_hours_fraction_kept_as_residue"  # tasks that land with a whole-hour part only
COUNT_END_DATE_NOT_COMPLETION: Final = "task_end_date_not_carried"  # an actual end date on a task that is not COMPLETED
COUNT_DONE_WITHOUT_DATE: Final = "task_done_without_end_date"  # COMPLETED, no actual end date: no completed_at
COUNTS: Final = (COUNT_HOURS_FRACTION, COUNT_END_DATE_NOT_COMPLETION, COUNT_DONE_WITHOUT_DATE)

COMPLETED_WORD: Final = "COMPLETED"  # the one v1 status whose end date is a completion time
MAP_NAME: Final = "project_task_basis"


def canonical(value: object) -> str:
    """One spelling for an id: 32 lowercase hex characters (UUID objects, dashed and hex text meet)."""

    return str(value).replace("-", "").lower()


@dataclass(frozen=True)
class SourceTask:
    key: str  # canonical id
    project: str  # canonical id
    parent: str | None  # canonical id
    title: object
    status: object
    priority: object
    hours: object
    end_date: object
    assignee: str | None = None  # canonical v1 employee id (reconciliation only)


@dataclass(frozen=True)
class Verdict:
    refusal: str | None  # the named reason the lookup reports; None: the lookup does not refuse the row
    blocked: bool  # the task will NOT land (a lookup refusal, or the executor's own status/priority refusal)
    effort_hours: int = 0
    completed_at: datetime | None = None
    fraction: bool = False
    residue: Decimal = Decimal(0)  # the fractional part of the hours, never landed
    end_date_not_carried: bool = False
    done_without_date: bool = False


def read_tasks(source: sa.Connection) -> list[SourceTask]:
    """Every v1 task, in key order. Bare table name: the source search_path holds the legacy schemas."""

    rows = source.execute(
        sa.text(
            "SELECT task_id, project_id, parent_task_id, task_name, status, priority, estimated_hours, "
            "actual_end_date, assigned_to_id FROM task ORDER BY task_id"
        )
    ).mappings()
    return [
        SourceTask(
            key=canonical(r["task_id"]),
            project=canonical(r["project_id"]),
            parent=canonical(r["parent_task_id"]) if r["parent_task_id"] is not None else None,
            title=r["task_name"],
            status=r["status"],
            priority=r["priority"],
            hours=r["estimated_hours"],
            end_date=r["actual_end_date"],
            assignee=canonical(r["assigned_to_id"]) if r["assigned_to_id"] is not None else None,
        )
        for r in rows
    ]


def read_milestone_ids(source: sa.Connection) -> frozenset[str]:
    """The v1 milestone ids (they land in the same table). No milestone table in the extract: no milestone, no clash."""

    if not sa.inspect(source).has_table("milestone"):
        return frozenset()
    return frozenset(canonical(r[0]) for r in source.execute(sa.text("SELECT milestone_id FROM milestone")))


def _midnight_utc(value: object) -> datetime | None:
    """A v1 date (or datetime, or ISO text) as 00:00 UTC of that day, whatever the session time zone."""

    if value is None:
        return None
    if isinstance(value, datetime):
        day = value.date()
    elif isinstance(value, date):
        day = value
    else:
        try:
            day = date.fromisoformat(str(value)[:10])
        except ValueError:
            return None
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def split_hours(value: object) -> tuple[int, Decimal] | None:
    """(whole hours, fractional residue) of a v1 estimate; NULL is 0 hours. None when the value is not a usable
    non-negative number that fits the column (the task is then refused by name, never clamped)."""

    if value is None:
        return 0, Decimal(0)
    try:
        hours = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not hours.is_finite() or hours < 0:
        return None
    whole = hours.to_integral_value(rounding=ROUND_DOWN)
    if whole > HOURS_MAX:
        return None
    return int(whole), hours - whole


def _status_word(status: object) -> str | None:
    return status_maps.TASK_STATUS_MAPPED.get(status) if isinstance(status, str) else None


def _priority_word(priority: object) -> str | None:
    return status_maps.TASK_PRIORITY_MAPPED.get(priority) if isinstance(priority, str) else None


def _cycle_members(parents: Mapping[str, str]) -> frozenset[str]:
    """Tasks that sit on a parent cycle (a task that is its own parent is a cycle of one). ``parents`` maps a task to
    the parent that exists in the source."""

    on_cycle: set[str] = set()
    settled: set[str] = set()
    for start in sorted(parents):
        if start in settled:
            continue
        path: dict[str, int] = {}
        order: list[str] = []
        node: str | None = start
        while node is not None and node not in settled and node not in path:
            path[node] = len(order)
            order.append(node)
            node = parents.get(node)
        if node is not None and node in path:
            on_cycle.update(order[path[node] :])
        settled.update(order)
    return frozenset(on_cycle)


def judge_tasks(tasks: Sequence[SourceTask], milestone_ids: Iterable[str] = ()) -> dict[str, Verdict]:
    """Verdict per task key, over the WHOLE source (a task is judged against the other tasks, so a child of a refused
    parent is named here, before anything lands)."""

    by_key = {t.key: t for t in tasks}
    milestones = frozenset(milestone_ids)
    refusal: dict[str, str] = {}
    silent: set[str] = set()  # refused by the executor's own closed map (status or priority): no second reason here
    split: dict[str, tuple[int, Decimal]] = {}
    for t in tasks:
        if t.key in milestones:
            refusal[t.key] = REASON_ID_COLLISION
            continue
        if not isinstance(t.title, str) or not t.title.strip() or len(t.title) > TITLE_MAX:
            refusal[t.key] = REASON_TITLE
            continue
        parts = split_hours(t.hours)
        if parts is None:
            refusal[t.key] = REASON_HOURS
            continue
        split[t.key] = parts
        if _status_word(t.status) is None or _priority_word(t.priority) is None:
            silent.add(t.key)
    # the hierarchy: a parent that is not in the source, or sits in another project, or closes a cycle
    existing_parent = {t.key: t.parent for t in tasks if t.parent is not None and t.parent in by_key}
    cyclic = _cycle_members(existing_parent)
    for t in tasks:
        if t.key in refusal or t.parent is None:
            continue
        if t.parent not in by_key:
            refusal[t.key] = REASON_PARENT_MISSING
        elif t.key in cyclic:
            refusal[t.key] = REASON_PARENT_CYCLE
        elif by_key[t.parent].project != t.project:
            refusal[t.key] = REASON_PARENT_OTHER_PROJECT
    # a refused parent takes its whole subtree (walk up; the walk ends because a cycle member is refused already)
    blocked = set(refusal) | silent
    for t in tasks:
        if t.key in refusal:
            continue
        seen = {t.key}
        parent = t.parent
        while parent is not None and parent in by_key and parent not in seen:
            if parent in blocked:
                refusal[t.key] = REASON_PARENT_REFUSED
                break
            seen.add(parent)
            parent = by_key[parent].parent
    out: dict[str, Verdict] = {}
    for t in tasks:
        reason = refusal.get(t.key)
        if reason is not None:
            out[t.key] = Verdict(reason, True)
            continue
        whole, residue = split[t.key]
        completed = t.status == COMPLETED_WORD
        stamp = _midnight_utc(t.end_date) if completed else None
        out[t.key] = Verdict(
            None,
            t.key in silent,
            effort_hours=whole,
            completed_at=stamp,
            fraction=residue != 0,
            residue=residue,
            end_date_not_carried=t.end_date is not None and not completed,
            done_without_date=completed and t.end_date is None,
        )
    return out


def counts(verdicts: Mapping[str, Verdict]) -> dict[str, int]:
    """The counted conditions of the tasks that WILL land (a refused task is a named refusal, not a count)."""

    landing = [v for v in verdicts.values() if not v.blocked]
    return {
        COUNT_HOURS_FRACTION: sum(v.fraction for v in landing),
        COUNT_END_DATE_NOT_COMPLETION: sum(v.end_date_not_carried for v in landing),
        COUNT_DONE_WITHOUT_DATE: sum(v.done_without_date for v in landing),
    }


def basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int]]:
    """The ``project_task_basis`` enrolment map (key = task id) and its counted conditions.

    An entry is ``{"effort_hours": int, "completed_at": datetime | None}`` or ``{"_refusal": reason}``."""

    verdicts = judge_tasks(read_tasks(source), read_milestone_ids(source))
    mapping: dict[Any, dict[str, Any]] = {}
    for key, verdict in verdicts.items():
        if verdict.refusal is not None:
            mapping[key] = {"_refusal": verdict.refusal}
        else:
            mapping[key] = {"effort_hours": verdict.effort_hours, "completed_at": verdict.completed_at}
    return mapping, counts(verdicts)


# --- reconciliation (plan 3.2: source = landed + named refusals, per project and status; assigned = assignees) -------


@dataclass(frozen=True, order=True)
class Finding:
    kind: str
    scope: str = ""  # a project id or a status word; never a title or an hour value


REASON_PROJECT_NOT_LANDED: Final = "project_not_landed"  # reconciliation only: named by the foreign key guard
FINDING_MISSING: Final = "task_missing_without_a_reason"
FINDING_ASSIGNEE_ROW_FOR_ABSENT_PERSON: Final = "assignee_row_for_person_not_landed"


@dataclass(frozen=True)
class Reconciliation:
    source_tasks: int
    landed: int
    refused: int  # source tasks that are not in the destination AND have a named reason (see by_reason)
    judged_refused: int  # of those, refused by the judgement itself (the others: the executor's own maps or guards)
    by_reason: tuple[tuple[str, int], ...]
    by_project: tuple[tuple[str, int, int], ...]  # (project id, source tasks, landed tasks)
    by_status: tuple[tuple[str, int, int], ...]  # (v1 status word, source tasks, landed tasks with the mapped v2 word)
    assigned_source: int  # v1 tasks with an assignee
    assigned_landed: int  # ... of the tasks that landed
    assignee_rows: int  # landed assignee rows that belong to a landed v1 task
    residue_hours: Decimal  # the exact fractional hours of the tasks that landed (never landed itself)
    findings: tuple[Finding, ...] = field(default_factory=tuple)
    # Landed tasks whose assignee's person never landed as a party (importer small fixes 7, N-2): the executor refuses
    # that assignee row by name, so no row is expected. Counted and named by task id (never a person or a title).
    assignee_person_not_landed: int = 0
    assignee_person_not_landed_tasks: tuple[str, ...] = field(default_factory=tuple)

    @property
    def balanced(self) -> bool:
        """Every source task landed or has a named reason, and nothing differs. A task that is absent for no reason is
        a finding (``task_missing_without_a_reason``), never counted as refused."""

        return not self.findings and self.source_tasks == self.landed + self.refused


def _employee_people(source: sa.Connection) -> dict[str, str]:
    return {
        canonical(r[0]): canonical(r[1])
        for r in source.execute(sa.text("SELECT employee_id, person_id FROM employee"))
        if r[0] is not None and r[1] is not None
    }


def reconcile(
    source: sa.Connection,
    destination: sa.Connection,
    *,
    task_table: str = "mod_projects.project_tasks",
    assignee_table: str = "mod_projects.project_task_assignees",
    project_table: str = "mod_projects.projects",
    party_table: str = "parties",
) -> Reconciliation:
    """SELECT-only comparison of the v1 tasks with what landed. Ids, counts and status words only.

    A source task is landed, or it has a named reason: the judgement (``judge_tasks``), the status or priority map, or a
    project that did not land. Any other absent task is a finding, so ``balanced`` can fail. Landed tasks are compared
    on project, status word, parent link and assignee (through the v1 employee's person id). An assignee whose person
    did not land as a party is refused by name by the executor (soft parent), so that row is not expected."""

    tasks = read_tasks(source)
    verdicts = judge_tasks(tasks, read_milestone_ids(source))
    people = _employee_people(source)
    landed_rows = {
        canonical(r[0]): (canonical(r[1]), r[2], canonical(r[3]) if r[3] is not None else None)
        for r in destination.execute(
            sa.text(f"SELECT id, project_id, status, parent_task_id FROM {task_table}")  # noqa: S608
        )
    }
    landed_projects = {
        canonical(r[0])
        for r in destination.execute(sa.text(f"SELECT id FROM {project_table}"))  # noqa: S608
    }
    landed_parties = {
        canonical(r[0])
        for r in destination.execute(sa.text(f"SELECT id FROM {party_table}"))  # noqa: S608
    }
    assignee_tasks: Counter[str] = Counter()
    assignee_people: dict[str, set[str]] = {}
    for task_id, assignee_id in destination.execute(
        sa.text(f"SELECT task_id, assignee_id FROM {assignee_table}")  # noqa: S608
    ):
        assignee_tasks[canonical(task_id)] += 1
        assignee_people.setdefault(canonical(task_id), set()).add(canonical(assignee_id))
    findings: list[Finding] = []
    by_reason: Counter[str] = Counter()
    project_total: Counter[str] = Counter()
    project_landed: Counter[str] = Counter()
    status_total: Counter[str] = Counter()
    status_landed: Counter[str] = Counter()
    landed = judged = refused = assigned_source = assigned_landed = 0
    person_not_landed: list[str] = []
    residue = Decimal(0)
    source_keys = {t.key for t in tasks}
    for t in tasks:
        verdict = verdicts[t.key]
        word = str(t.status)
        project_total[t.project] += 1
        status_total[word] += 1
        if t.assignee is not None:
            assigned_source += 1
        row = landed_rows.get(t.key)
        if row is None:
            if verdict.refusal is not None:
                reason = verdict.refusal
                judged += 1
            elif verdict.blocked:  # the closed status or priority map refuses it (the judgement stays silent)
                reason = (
                    "project_task_status_unmapped"
                    if _status_word(t.status) is None
                    else "project_task_priority_unmapped"
                )
            elif t.project not in landed_projects:
                reason = REASON_PROJECT_NOT_LANDED
            else:
                findings.append(Finding(FINDING_MISSING, t.project))
                continue
            refused += 1
            by_reason[reason] += 1
            continue
        landed += 1
        project_landed[t.project] += 1
        if verdict.refusal is not None or verdict.blocked:
            findings.append(Finding("landed_but_judged_refused", t.project))
        if row[0] != t.project:
            findings.append(Finding("project_changed", t.project))
        expected = _status_word(t.status)
        if expected is not None and row[1] == expected:
            status_landed[word] += 1
        else:
            findings.append(Finding("status_changed", word))
        if row[2] != t.parent:
            findings.append(Finding("parent_link_differs", t.project))
        residue += verdict.residue
        person = people.get(t.assignee) if t.assignee is not None else None
        if t.assignee is not None and person in landed_parties:
            assigned_landed += 1
            if assignee_people.get(t.key, {person}) != {person}:
                findings.append(Finding("assignee_differs", t.project))
        elif t.assignee is not None:
            # The person never landed (or the employee has no person): the executor refuses this row by name (soft
            # parent), so none is expected. It is counted and named here, and a row that exists anyway is a finding:
            # without this, one lost row plus one wrong extra row would cancel out in the totals.
            person_not_landed.append(t.key)
            if t.key in assignee_tasks:
                findings.append(Finding(FINDING_ASSIGNEE_ROW_FOR_ABSENT_PERSON, t.project))
        elif t.key in assignee_tasks:
            findings.append(Finding("assignee_differs", t.project))
    assignee_rows = sum(n for key, n in assignee_tasks.items() if key in source_keys and key in landed_rows)
    if assignee_rows != assigned_landed:
        findings.append(Finding("assignee_rows_differ_from_assigned_tasks"))
    if any(n > 1 for n in assignee_tasks.values()):
        findings.append(Finding("task_with_more_than_one_assignee"))
    if any(key not in landed_rows for key in assignee_tasks if key in source_keys):
        findings.append(Finding("assignee_row_for_task_that_did_not_land"))
    return Reconciliation(
        source_tasks=len(tasks),
        landed=landed,
        refused=refused,
        judged_refused=judged,
        by_reason=tuple(sorted(by_reason.items())),
        by_project=tuple((p, project_total[p], project_landed[p]) for p in sorted(project_total)),
        by_status=tuple((s, status_total[s], status_landed[s]) for s in sorted(status_total)),
        assigned_source=assigned_source,
        assigned_landed=assigned_landed,
        assignee_rows=assignee_rows,
        residue_hours=residue,
        findings=tuple(sorted(findings)),
        assignee_person_not_landed=len(person_not_landed),
        assignee_person_not_landed_tasks=tuple(sorted(person_not_landed)),
    )


__all__ = [
    "COUNTS",
    "COUNT_DONE_WITHOUT_DATE",
    "COUNT_END_DATE_NOT_COMPLETION",
    "COUNT_HOURS_FRACTION",
    "FINDING_ASSIGNEE_ROW_FOR_ABSENT_PERSON",
    "FINDING_MISSING",
    "MAP_NAME",
    "REASON_HOURS",
    "REASON_ID_COLLISION",
    "REASON_PARENT_CYCLE",
    "REASON_PARENT_MISSING",
    "REASON_PARENT_OTHER_PROJECT",
    "REASON_PARENT_REFUSED",
    "REASON_PROJECT_NOT_LANDED",
    "REASON_TITLE",
    "Finding",
    "Reconciliation",
    "SourceTask",
    "Verdict",
    "basis",
    "canonical",
    "counts",
    "judge_tasks",
    "read_milestone_ids",
    "read_tasks",
    "reconcile",
    "split_hours",
]
