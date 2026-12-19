"""Payslip lines (importer-fix PR 4, design c0-payslip-lines-design sections 3.1 to 3.3 and 4).

v1 records every payslip line as a fact: the component, the amount and the order. v2 stores the same fact in
``mod_payroll.payroll_calculation_lines``. This module holds the pure rules the importer applies, so that the import
maps, the pay-assignment mint and the reconciliation judge a payslip the same way:

* the kind of a component is decided by the COMPONENT, not by the v1 type: the employer pension is an employer cost
  (``employer_liability``), never a deduction taken from staff (H1);
* a payslip is judged as a whole before any of its lines land: counted earnings must equal the gross, counted
  deductions the total deduction, to the kobo; the net must be explained; flags and line order must be consistent. A
  payslip that fails keeps its totals and ALL its lines are refused by name, never adjusted;
* only POSTED and PAID payslips of POSTED runs migrate (v2 has no payslip status, so a cancelled v1 payslip would
  otherwise look valid).

Amounts are copied, never computed, prorated or rounded. Nothing here reads or writes the ledger, a liability or a
payout. Counts, codes and names only; no row value reaches a refusal reason.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

LINE_METHOD: Final = "input"  # v2: an amount supplied from outside, with an evidence reference (legacy:<table>:<id>)
EMPLOYER_PENSION_CODE: Final = "PENSION_EMPLOYER"
# v1 components whose amounts v1 computes in code (tax bands, statutory rates): a structure rule for one of them is not
# convertible to a v2 rule, whatever its formula column says (design F-3).
STATUTORY_CODES: Final = frozenset({"PAYE", "PENSION", "NHF", EMPLOYER_PENSION_CODE})

POSTED_SLIP_STATUSES: Final = frozenset({"POSTED", "PAID"})
POSTED_RUN_STATUSES: Final = frozenset({"POSTED", "FINALIZED"})

# Named refusals (stable codes; the census and the gate count them as ``transform_queue:<code>``).
REASON_SLIP_NOT_POSTED: Final = "payslip_not_posted"
REASON_RUN_NOT_POSTED: Final = "payslip_run_not_posted"
REASON_TOTALS: Final = "payslip_lines_do_not_total"
REASON_NET: Final = "payslip_net_unexplained"
REASON_FLAG: Final = "payslip_line_flag_conflict"
REASON_KIND: Final = "payslip_line_kind_conflict"
REASON_SEQUENCE: Final = "payslip_sequence_collision"
REASON_COMPONENT_TYPE: Final = "pay_component_type_unmapped"
REASON_STATUTORY_RULE: Final = "pay_rule_statutory_not_convertible"

# Counted conditions (never refusals, never values): each reaches the census and becomes a gate family needing a ruling.
COUNT_NET_ROUNDED: Final = "payslip_net_rounded"  # lines land; v1 rounded the net to whole naira (differs by < 0.50)
COUNT_TOTALS_KEPT: Final = "payslip_totals_kept_lines_refused"  # payslips whose totals land and whose lines do not
# lines refused although v1 held an employer line: the payslip then lands with an employer cost of 0
COUNT_EMPLOYER_DROPPED: Final = "payslip_employer_cost_dropped"
COUNT_NO_LINES: Final = "payslip_without_source_lines"  # a payslip that would land, with no v1 line at all
COUNT_EMPLOYER_COST: Final = "pay_component_employer_cost_from_deduction"  # components v1 types DEDUCTION, v2 employer

HISTORY_ASSIGNMENT_STEP: Final = "pay_assignment_history"
HISTORY_ASSIGNMENT_SOURCE_PREFIX: Final = "legacy-payslip-history:"  # source_ref of an imported, closed assignment
COUNT_HISTORY_ASSIGNMENT: Final = "pay_assignment_history_minted"
COUNT_HISTORY_PEOPLE: Final = "pay_assignment_history_people"

_TYPE_KIND: Final[Mapping[str, str]] = {
    "EARNING": "earning",
    "DEDUCTION": "deduction",
    "EMPLOYER_LIABILITY": "employer_liability",
    "INFORMATION": "information",
    "earning": "earning",
    "deduction": "deduction",
    "employer_liability": "employer_liability",
    "information": "information",
}
KINDS: Final = ("earning", "deduction", "employer_liability", "information")
_NET_ROUNDING_LIMIT: Final = Decimal("0.50")


def _clean(value: object) -> str:
    return str(value).strip() if value is not None else ""


def type_kind(component_type: object) -> str | None:
    """The v2 kind that v1's component type alone would give (None for a type nobody ruled)."""

    return _TYPE_KIND.get(_clean(component_type))


def component_kind(component_code: object, component_type: object) -> str | None:
    """The v2 kind of a component: the employer pension is an employer cost, the rest follow the v1 type."""

    if _clean(component_code).upper() == EMPLOYER_PENSION_CODE:
        return "employer_liability"
    return type_kind(component_type)


def is_statutory_component(component_code: object, is_statutory: object = None) -> bool:
    """v1 computes these amounts in code (design F-3): a v1 flag or a ruled code name."""

    return _clean(component_code).upper() in STATUTORY_CODES or flag(is_statutory) is True


def slip_status_ok(status: object) -> bool:
    return _clean(status).upper() in POSTED_SLIP_STATUSES


def run_status_ok(status: object) -> bool:
    return _clean(status).upper() in POSTED_RUN_STATUSES


def money(value: object) -> Decimal | None:
    """A v1 amount as an exact decimal, or None when it is absent or not a number."""

    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def flag(value: object) -> bool | None:
    """A v1 boolean flag; anything that is not clearly true or false is None (a named conflict, never a guess)."""

    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def day(value: object) -> str | None:
    """ISO date text of a date, datetime or ISO string (None when absent)."""

    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)[:10]


def same_id(a: object, b: object) -> bool:
    return str(a).replace("-", "").lower() == str(b).replace("-", "").lower()


def overlaps(effective_from: object, effective_to: object, start: object, end: object) -> bool:
    """Whether an assignment window [from, to] (open-ended without ``to``) overlaps a payslip period [start, end]."""

    a_from, a_to, p_start, p_end = day(effective_from), day(effective_to), day(start), day(end)
    if a_from is None or p_start is None or p_end is None:
        return False
    return a_from <= p_end and (a_to is None or a_to >= p_start)


@dataclass(frozen=True)
class Line:
    line_id: str
    origin: str  # "earning" or "deduction": the v1 table the line sits in
    kind: str | None  # v2 component kind (None: a component type nobody ruled)
    amount: Decimal | None
    sequence: int | None
    excluded: bool | None  # statistical or "do not include in total": v1 leaves the line out of the slip totals


@dataclass(frozen=True)
class Slip:
    slip_id: str
    organization_id: Any
    employee_id: Any
    structure_id: Any
    run_id: Any
    status: object
    run_status: object
    start_date: Any
    end_date: Any
    payment_days: Any
    working_days: Any
    gross: Decimal | None
    deduction: Decimal | None
    net: Decimal | None
    lines: tuple[Line, ...]

    @property
    def posted(self) -> bool:
        return slip_status_ok(self.status)

    @property
    def run_posted(self) -> bool:
        return self.run_id is None or run_status_ok(self.run_status)


@dataclass(frozen=True)
class Verdict:
    reason: str | None  # the first failing check, or None: the lines land
    net_rounded: bool = False  # the lines land and v1 rounded the net to whole naira


def judge(slip: Slip) -> Verdict:
    """The checks of design 3.2, in order, over one payslip that is itself acceptable (posted, in a posted run)."""

    if slip.gross is None or slip.deduction is None or any(line.amount is None for line in slip.lines):
        return Verdict(REASON_TOTALS)
    counted: dict[str, Decimal] = {"earning": Decimal(0), "deduction": Decimal(0)}
    for line in slip.lines:
        if not line.excluded and line.amount is not None:  # a missing flag is judged below, never assumed
            counted[line.origin] += line.amount
    if counted["earning"] != slip.gross or counted["deduction"] != slip.deduction:
        return Verdict(REASON_TOTALS)
    if slip.net is None:
        return Verdict(REASON_NET)
    difference = slip.net - (slip.gross - slip.deduction)
    rounded = False
    if difference != 0:
        if slip.net != slip.net.to_integral_value() or abs(difference) >= _NET_ROUNDING_LIMIT:
            return Verdict(REASON_NET)
        rounded = True
    # A line lands by its component's kind but was added up by its v1 table: the two must agree, except for the employer
    # pension, the one ruled exception (it lands as an employer cost from the deduction table).
    for line in slip.lines:
        if line.kind != "employer_liability" and line.kind != line.origin:
            return Verdict(REASON_KIND)
    for line in slip.lines:  # a flagged line is an employer cost, and every employer cost is flagged
        if line.excluded is None or line.excluded != (line.kind == "employer_liability"):
            return Verdict(REASON_FLAG)
    sequences = [line.sequence for line in slip.lines]
    if None in sequences or len(set(sequences)) != len(sequences):
        return Verdict(REASON_SEQUENCE)
    return Verdict(None, net_rounded=rounded)


def slip_refusal(slip: Slip) -> str | None:
    """Why the payslip itself does not migrate (its lines follow it), or None."""

    if not slip.posted:
        return REASON_SLIP_NOT_POSTED
    if not slip.run_posted:
        return REASON_RUN_NOT_POSTED
    return None


def employer_cost(slip: Slip, verdict: Verdict) -> Decimal:
    """The employer-cost total of a payslip whose lines land: its employer lines summed (0 when its lines do not)."""

    if verdict.reason is not None:
        return Decimal(0)
    return sum((line.amount for line in slip.lines if line.kind == "employer_liability" and line.amount), Decimal(0))


def component_kinds(source: sa.Connection) -> dict[str, str | None]:
    """v1 component id (hex or text as stored, normalised) -> v2 kind."""

    out: dict[str, str | None] = {}
    for component_id, code, ctype in source.execute(
        sa.text("SELECT component_id, component_code, component_type FROM salary_component")
    ):
        out[_key(component_id)] = component_kind(code, ctype)
    return out


def _key(value: object) -> str:
    """Join key of an id: a UUID in any spelling is one key (as the importer's maps treat it)."""

    return str(value).replace("-", "").lower() if value is not None else ""


def norm(value: Any) -> Any:
    """The spelling the enrolment maps use as a key: a UUID object becomes its 32-char hex, anything else is kept."""

    return value.hex if isinstance(value, uuid.UUID) else value


def read_slips(source: sa.Connection) -> list[Slip]:
    """Every v1 payslip with its lines and run status, read once (SELECT only)."""

    kinds = component_kinds(source)
    run_status = {_key(r[0]): r[1] for r in source.execute(sa.text("SELECT entry_id, status FROM payroll_entry"))}
    lines: dict[str, list[Line]] = defaultdict(list)
    for origin, table in (("earning", "salary_slip_earning"), ("deduction", "salary_slip_deduction")):
        rows = source.execute(
            sa.text(
                "SELECT line_id, slip_id, component_id, amount, display_order, "  # noqa: S608
                f"statistical_component, do_not_include_in_total FROM {table}"
            )
        ).mappings()
        for row in rows:
            statistical, excluded = flag(row["statistical_component"]), flag(row["do_not_include_in_total"])
            lines[_key(row["slip_id"])].append(
                Line(
                    line_id=norm(row["line_id"]),
                    origin=origin,
                    kind=kinds.get(_key(row["component_id"])),
                    amount=money(row["amount"]),
                    sequence=row["display_order"] if isinstance(row["display_order"], int) else None,
                    excluded=None if statistical is None or excluded is None else statistical or excluded,
                )
            )
    slips: list[Slip] = []
    rows = source.execute(
        sa.text(
            "SELECT slip_id, organization_id, employee_id, structure_id, payroll_entry_id, status, start_date, "
            "end_date, payment_days, total_working_days, gross_pay, total_deduction, net_pay FROM salary_slip"
        )
    ).mappings()
    for row in rows:
        slips.append(
            Slip(
                slip_id=norm(row["slip_id"]),
                organization_id=row["organization_id"],
                employee_id=row["employee_id"],
                structure_id=row["structure_id"],
                run_id=row["payroll_entry_id"],
                status=row["status"],
                run_status=run_status.get(_key(row["payroll_entry_id"])),
                start_date=row["start_date"],
                end_date=row["end_date"],
                payment_days=row["payment_days"],
                working_days=row["total_working_days"],
                gross=money(row["gross_pay"]),
                deduction=money(row["total_deduction"]),
                net=money(row["net_pay"]),
                lines=tuple(sorted(lines.get(_key(row["slip_id"]), ()), key=lambda ln: str(ln.line_id))),
            )
        )
    return slips


__all__ = [
    "COUNT_EMPLOYER_COST",
    "COUNT_EMPLOYER_DROPPED",
    "COUNT_HISTORY_ASSIGNMENT",
    "COUNT_HISTORY_PEOPLE",
    "COUNT_NET_ROUNDED",
    "COUNT_NO_LINES",
    "COUNT_TOTALS_KEPT",
    "EMPLOYER_PENSION_CODE",
    "HISTORY_ASSIGNMENT_SOURCE_PREFIX",
    "HISTORY_ASSIGNMENT_STEP",
    "KINDS",
    "LINE_METHOD",
    "REASON_COMPONENT_TYPE",
    "REASON_FLAG",
    "REASON_KIND",
    "REASON_NET",
    "REASON_RUN_NOT_POSTED",
    "REASON_SEQUENCE",
    "REASON_SLIP_NOT_POSTED",
    "REASON_STATUTORY_RULE",
    "REASON_TOTALS",
    "Line",
    "Slip",
    "Verdict",
    "component_kind",
    "component_kinds",
    "day",
    "employer_cost",
    "flag",
    "is_statutory_component",
    "judge",
    "money",
    "norm",
    "overlaps",
    "read_slips",
    "run_status_ok",
    "same_id",
    "slip_refusal",
    "slip_status_ok",
    "type_kind",
]
