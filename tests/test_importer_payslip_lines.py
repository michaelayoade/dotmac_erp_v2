"""Importer fix 4 (payslip lines, design c0-payslip-lines): the rules, the maps, the pay-assignment mint and the
reach into the census and the rejection gate, on synthetic SQLite schemas. The PostgreSQL landing is in
test_importer_fix4_pg.py (hosted CI only)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
import sqlalchemy as sa

from erp_v2.importer import census, minting, payslip_lines, rejection_gate
from erp_v2.importer.enrolment import MAP_BUILDERS, EnrolmentMaps
from erp_v2.importer.minting import MAP_MINTS, MintContext, run_mint_step
from erp_v2.importer.payslip_lines import Line, Slip, Verdict, judge
from erp_v2.importer.wave2 import WAVE2_PAIRINGS

UTC = timezone.utc
CTX = MintContext(tenant_id="t1", actor_id="a1", occurred_at=datetime(2026, 12, 19, tzinfo=UTC))
_SCHEMAS = ("public", "mod_payroll", "mod_people")


def _conn(ddl: tuple[str, ...]):
    conn = sa.create_engine("sqlite://").connect()
    for schema in _SCHEMAS:
        conn.execute(sa.text(f"ATTACH DATABASE ':memory:' AS {schema}"))
    for statement in ddl:
        conn.execute(sa.text(statement))
    return conn


# --- the rules (pure) -----------------------------------------------------------------------------


def _line(kind="earning", amount="100", sequence=1, excluded=False, origin=None, line_id="l"):
    return Line(
        line_id=f"{line_id}{sequence}",
        origin=origin or ("earning" if kind == "earning" else "deduction"),
        kind=kind,
        amount=None if amount is None else Decimal(amount),
        sequence=sequence,
        excluded=excluded,
    )


def _slip(lines, gross="100", deduction="0", net="100", status="POSTED", run_status="POSTED"):
    return Slip(
        slip_id="s",
        organization_id="t1",
        employee_id="e",
        structure_id="st",
        run_id="r",
        status=status,
        run_status=run_status,
        start_date="2026-01-01",
        end_date="2026-01-31",
        payment_days=22,
        working_days=22,
        gross=None if gross is None else Decimal(gross),
        deduction=None if deduction is None else Decimal(deduction),
        net=None if net is None else Decimal(net),
        lines=tuple(lines),
    )


def test_the_kind_follows_the_component_not_the_v1_type() -> None:
    assert payslip_lines.component_kind("PENSION_EMPLOYER", "DEDUCTION") == "employer_liability"
    assert payslip_lines.component_kind(" pension_employer ", "DEDUCTION") == "employer_liability"
    assert payslip_lines.component_kind("PENSION", "DEDUCTION") == "deduction"
    assert payslip_lines.component_kind("BASIC", "EARNING") == "earning"
    assert payslip_lines.component_kind("X", "information") == "information"
    assert payslip_lines.component_kind("X", "SOMETHING_NEW") is None  # a type nobody ruled


def test_a_payslip_that_adds_up_lands_its_lines() -> None:
    lines = [
        _line("earning", "100", 1),
        _line("deduction", "30", 10),
        _line("employer_liability", "7", 20, excluded=True, origin="deduction"),
    ]
    assert judge(_slip(lines, gross="100", deduction="30", net="70")) == Verdict(None)


@pytest.mark.parametrize(
    ("slip", "reason"),
    [
        (_slip([_line("earning", "99.99", 1)]), "payslip_lines_do_not_total"),  # to the kobo
        (
            _slip([_line("earning", "100", 1), _line("deduction", "5", 10)], deduction="0", net="100"),
            "payslip_lines_do_not_total",
        ),
        (_slip([_line("earning", None, 1)]), "payslip_lines_do_not_total"),
        (_slip([_line("earning", "100", 1)], gross=None), "payslip_lines_do_not_total"),
        (_slip([_line("earning", "100", 1)], net="99.40"), "payslip_net_unexplained"),  # not a whole-naira net
        (_slip([_line("earning", "100", 1)], net="100.50"), "payslip_net_unexplained"),  # not whole naira
        (_slip([_line("earning", "100", 1)], net=None), "payslip_net_unexplained"),
        # a flagged line that is not an employer cost
        (
            _slip([_line("earning", "100", 1), _line("deduction", "9", 10, excluded=True)]),
            "payslip_line_flag_conflict",
        ),
        # an employer cost that v1 did not flag is counted in the deductions, and the flag check names it
        (
            _slip(
                [_line("earning", "100", 1), _line("employer_liability", "7", 10, origin="deduction")],
                deduction="7",
                net="93",
            ),
            "payslip_line_flag_conflict",
        ),
        (_slip([_line("earning", "100", 1, excluded=None)]), "payslip_line_flag_conflict"),  # unreadable flag
        (_slip([_line("earning", "60", 1), _line("earning", "40", 1)]), "payslip_sequence_collision"),
        (_slip([_line("earning", "100", None)]), "payslip_sequence_collision"),
    ],
)
def test_every_check_refuses_the_whole_payslip_by_name(slip, reason) -> None:
    assert judge(slip) == Verdict(reason)


def test_a_line_that_would_land_on_the_other_side_of_the_totals_refuses_the_payslip() -> None:
    # M-1: the lines are added up by the v1 table they sit in, but they land by their component's kind
    earning_on_deduction_component = _slip(
        [_line("earning", "60", 1), _line("deduction", "40", 2, origin="earning")], gross="100", net="100"
    )
    assert judge(earning_on_deduction_component) == Verdict("payslip_line_kind_conflict")
    deduction_on_earning_component = _slip(
        [_line("earning", "100", 1), _line("earning", "10", 10, origin="deduction")], deduction="10", net="90"
    )
    assert judge(deduction_on_earning_component) == Verdict("payslip_line_kind_conflict")
    information = _slip([_line("earning", "60", 1), _line("information", "40", 2, origin="earning")])
    assert judge(information) == Verdict("payslip_line_kind_conflict")
    unknown = _slip([_line("earning", "100", 1), _line(None, "0", 2, origin="deduction")])
    assert judge(unknown) == Verdict("payslip_line_kind_conflict")


def test_the_employer_pension_is_the_one_ruled_exception_and_still_lands_as_an_employer_cost() -> None:
    lines = [_line("earning", "100", 1), _line("employer_liability", "7", 10, excluded=True, origin="deduction")]
    assert judge(_slip(lines)) == Verdict(None)


def test_a_net_v1_rounded_to_whole_naira_under_fifty_kobo_passes_and_is_counted() -> None:
    assert judge(_slip([_line("earning", "100", 1)], net="100")).net_rounded is False
    assert judge(_slip([_line("earning", "100.49", 1)], gross="100.49", net="100")) == Verdict(None, net_rounded=True)
    assert judge(_slip([_line("earning", "100.50", 1)], gross="100.50", net="100")).reason == "payslip_net_unexplained"
    assert (
        judge(_slip([_line("earning", "100.49", 1)], gross="100.49", net="100.01")).reason == "payslip_net_unexplained"
    )


def test_the_employer_cost_is_summed_only_when_the_lines_land() -> None:
    lines = [_line("earning", "100", 1), _line("employer_liability", "7", 10, excluded=True, origin="deduction")]
    slip = _slip(lines)
    assert payslip_lines.employer_cost(slip, judge(slip)) == Decimal(7)
    assert payslip_lines.employer_cost(slip, Verdict("payslip_lines_do_not_total")) == Decimal(0)


def test_assignment_overlap_is_inclusive_and_open_ended_windows_work() -> None:
    f = payslip_lines.overlaps
    assert f("2026-01-15", None, "2026-01-01", "2026-01-31")  # a mid-month starter
    assert f("2025-01-01", "2026-01-01", "2026-01-01", "2026-01-31")  # ends on the first day
    assert not f("2026-02-01", None, "2026-01-01", "2026-01-31")
    assert not f("2025-01-01", "2025-12-31", "2026-01-01", "2026-01-31")
    assert not f(None, None, "2026-01-01", "2026-01-31")


# --- the maps -------------------------------------------------------------------------------------

_BASE = (
    "CREATE TABLE public.salary_component (component_id TEXT, organization_id TEXT, abbr TEXT, "
    "depends_on_payment_days INTEGER, component_code TEXT, component_type TEXT, is_statutory INTEGER)",
    "INSERT INTO public.salary_component VALUES ('c-basic','t1','BSC',0,'BASIC','EARNING',0)",
    "INSERT INTO public.salary_component VALUES ('c-pen','t1','PEN',0,'PENSION','DEDUCTION',1)",
    "INSERT INTO public.salary_component VALUES ('c-emp','t1','EMP',0,'PENSION_EMPLOYER','DEDUCTION',0)",
    "INSERT INTO public.salary_component VALUES ('c-odd','t1','ODD',0,'ODD','MYSTERY',0)",
    "CREATE TABLE public.salary_structure_earning (earning_id TEXT, structure_id TEXT, component_id TEXT, "
    "amount REAL, amount_based_on_formula INTEGER, formula TEXT, condition TEXT)",
    "CREATE TABLE public.salary_structure_deduction (deduction_id TEXT, structure_id TEXT, component_id TEXT, "
    "amount REAL, amount_based_on_formula INTEGER, formula TEXT, condition TEXT)",
    "CREATE TABLE public.payroll_entry (entry_id TEXT, status TEXT)",
    "INSERT INTO public.payroll_entry VALUES ('r-posted','POSTED'), ('r-draft','DRAFT')",
    "CREATE TABLE public.salary_slip (slip_id TEXT, organization_id TEXT, employee_id TEXT, structure_id TEXT, "
    "payroll_entry_id TEXT, status TEXT, start_date TEXT, end_date TEXT, payment_days REAL, "
    "total_working_days REAL, gross_pay REAL, total_deduction REAL, net_pay REAL)",
    "CREATE TABLE public.salary_slip_earning (line_id TEXT, slip_id TEXT, component_id TEXT, amount REAL, "
    "display_order INTEGER, statistical_component INTEGER, do_not_include_in_total INTEGER)",
    "CREATE TABLE public.salary_slip_deduction (line_id TEXT, slip_id TEXT, component_id TEXT, amount REAL, "
    "display_order INTEGER, statistical_component INTEGER, do_not_include_in_total INTEGER)",
)


def _slip_row(
    slip_id,
    employee,
    run="r-posted",
    status="POSTED",
    start="2026-01-01",
    end="2026-01-31",
    gross=100,
    ded=0,
    net=100,
    structure="st1",
):
    values = (
        f"'{slip_id}','t1','{employee}','{structure}','{run}','{status}','{start}','{end}',22,22,{gross},{ded},{net}"
    )
    return f"INSERT INTO public.salary_slip VALUES ({values})"  # noqa: S608


def _earning(line_id, slip_id, amount, order=1):
    values = f"'{line_id}','{slip_id}','c-basic',{amount},{order},0,0"
    return f"INSERT INTO public.salary_slip_earning VALUES ({values})"  # noqa: S608


def _lines_world() -> sa.Connection:
    return _conn(
        (
            *_BASE,
            # a: adds up; b: one full-month BASIC line against a prorated gross (ruling P1); c: cancelled;
            # d: in a DRAFT run; e: net rounded; f: no line at all; g: the nine-type shape in miniature
            _slip_row("a", "e1"),
            _earning("la", "a", 100),
            _slip_row("b", "e2", gross=75, net=75),
            _earning("lb", "b", 100),
            _slip_row("c", "e3", status="CANCELLED"),
            _earning("lc", "c", 100),
            _slip_row("d", "e4", run="r-draft"),
            _earning("ld", "d", 100),
            _slip_row("e", "e5", gross=100.4, net=100),
            _earning("le", "e", 100.4),
            _slip_row("f", "e6"),
            _slip_row("g", "e7", gross=100, ded=30, net=70),
            _earning("lg1", "g", 100),
            "INSERT INTO public.salary_slip_deduction VALUES ('lg2','g','c-pen',30,10,0,0)",
            "INSERT INTO public.salary_slip_deduction VALUES ('lg3','g','c-emp',7,20,1,1)",
        )
    )


def test_every_line_lands_as_input_and_a_failing_payslip_refuses_all_its_lines_by_name() -> None:
    src = _lines_world()
    maps = EnrolmentMaps(src, _conn(()))
    line_map = maps.get("payslip_line")
    landing = {"calculation_method": "input"}
    assert line_map == {
        "la": landing,
        "lb": {"_refusal": "payslip_lines_do_not_total"},  # P1: refused, never adjusted
        "lc": {"_refusal": "payslip_not_posted"},
        "ld": {"_refusal": "payslip_run_not_posted"},
        "le": landing,  # v1 rounded the net: the lines land and the payslip is counted
        "lg1": landing,
        "lg2": landing,
        "lg3": landing,  # the employer pension is an employer line, left out of the deductions by its flag
    }
    assert maps.assumptions()["payslip_line"] == {
        "payslip_net_rounded": 1,
        "payslip_totals_kept_lines_refused": 1,
        "payslip_employer_cost_dropped": 0,
        "payslip_without_source_lines": 1,
    }


def test_the_method_does_not_depend_on_any_structure_rule() -> None:
    # formulas v2 cannot read (`base`, `basic * 0.08`) and a component with no rule at all: still `input`
    src = _conn(
        (
            *_BASE,
            "INSERT INTO public.salary_structure_earning VALUES ('e1','st1','c-basic',NULL,1,'base',NULL)",
            "INSERT INTO public.salary_structure_deduction VALUES ('d1','st1','c-pen',NULL,1,'basic * 0.08',NULL)",
            _slip_row("a", "e1", gross=100, ded=8, net=92),
            _earning("la", "a", 100),
            "INSERT INTO public.salary_slip_deduction VALUES ('ld','a','c-pen',8,10,0,0)",
            "INSERT INTO public.salary_slip_deduction VALUES ('le','a','c-emp',5,20,1,1)",
        )
    )
    maps = EnrolmentMaps(src, _conn(()))
    assert maps.get("payslip_line") == {key: {"calculation_method": "input"} for key in ("la", "ld", "le")}
    conversions = maps.get("payroll_rule_conversion")
    assert conversions["d1"] == {"_refusal": "pay_rule_statutory_not_convertible"}  # PENSION is statutory (F-3)
    assert "e1" not in conversions  # `base` is not convertible: the rule, not the line, is the exception


def test_the_component_kind_map_makes_the_employer_pension_an_employer_cost_and_counts_it() -> None:
    maps = EnrolmentMaps(_lines_world(), _conn(()))
    assert maps.get("pay_component_kind") == {
        "c-basic": {"kind": "earning"},
        "c-pen": {"kind": "deduction"},
        "c-emp": {"kind": "employer_liability"},
        "c-odd": {"_refusal": "pay_component_type_unmapped"},
    }
    assert maps.assumptions()["pay_component_kind"] == {"pay_component_employer_cost_from_deduction": 1}


def test_only_posted_and_finalized_runs_migrate() -> None:
    status = MAP_BUILDERS["payroll_run_status_by_legacy"](None, None)
    assert status["POSTED"] == "finalized" and status["FINALIZED"] == "finalized"
    refused = {"_refusal": "payroll_run_status_not_posted"}
    for label in ("APPROVED", "DRAFT", "CANCELLED", "SUBMITTED", "SLIPS_CREATED", "PENDING", "approved", "draft", None):
        assert status.get(label, status["_unmapped"]) == refused, label
    assert status["_unmapped"] == refused


# --- assignments ----------------------------------------------------------------------------------

_DEST = (
    "CREATE TABLE mod_payroll.pay_structure_revisions (id TEXT, structure_id TEXT, version INTEGER)",
    "INSERT INTO mod_payroll.pay_structure_revisions VALUES ('rev1','st1',1), ('rev2','st2',1)",
    "CREATE TABLE mod_payroll.employee_pay_assignments (id TEXT, tenant_id TEXT, employee_ref TEXT, revision_id TEXT, "
    "effective_from TEXT, effective_to TEXT, source_ref TEXT, source_version TEXT, status TEXT, created_at TEXT, "
    "updated_at TEXT)",
    "CREATE TABLE mod_people.employees (id TEXT)",
    "INSERT INTO mod_people.employees VALUES ('e1'), ('e2'), ('e3'), ('e4'), ('e5')",
)


def _assignment(ident, employee, revision, start, end="NULL"):
    end_sql = end if end == "NULL" else f"'{end}'"
    values = f"'{ident}','t1','{employee}','{revision}','{start}',{end_sql},'legacy-erp-import','1','active',NULL,NULL"
    return f"INSERT INTO mod_payroll.employee_pay_assignments VALUES ({values})"  # noqa: S608


def _assignment_world(*extra_dest: str, extra_src: tuple[str, ...] = ()):
    src = _conn(
        (
            *_BASE,
            _slip_row("s-full", "e1"),  # assigned for the whole period
            _slip_row("s-start", "e2"),  # a mid-month starter: assigned from the 15th
            _slip_row("s-two", "e3"),  # two assignments overlap the period
            _slip_row("s-none", "e4"),  # no assignment at all (ruling P2)
            _slip_row("s-other", "e5", structure="st1"),  # an assignment, but on another structure
            *extra_src,
        )
    )
    dst = _conn(
        (
            *_DEST,
            _assignment("a-full", "e1", "rev1", "2025-01-01"),
            _assignment("a-start", "e2", "rev1", "2026-01-15"),
            _assignment("a-two1", "e3", "rev1", "2025-01-01"),
            _assignment("a-two2", "e3", "rev1", "2026-01-10"),
            _assignment("a-other", "e5", "rev2", "2025-01-01"),
            *extra_dest,
        )
    )
    return src, dst


def test_the_assignment_is_the_one_that_overlaps_the_period_on_the_slips_structure() -> None:
    src, dst = _assignment_world()
    calculations = EnrolmentMaps(src, dst).get("payroll_calculation")
    assert calculations["s-full"]["assignment_id"] == "a-full"
    assert calculations["s-start"]["assignment_id"] == "a-start"  # matched by overlap, not by the first day
    assert "s-two" not in calculations  # two overlap: refused, never picked
    assert "s-none" not in calculations  # none: refused
    assert "s-other" not in calculations  # another structure: refused


def test_slips_that_are_not_posted_are_refused_by_name_at_the_calculation_too() -> None:
    src, dst = _assignment_world(
        extra_src=(_slip_row("s-cancelled", "e1", status="CANCELLED"), _slip_row("s-draft", "e1", run="r-draft"))
    )
    calculations = EnrolmentMaps(src, dst).get("payroll_calculation")
    assert calculations["s-cancelled"] == {"_refusal": "payslip_not_posted"}
    assert calculations["s-draft"] == {"_refusal": "payslip_run_not_posted"}


def test_the_employer_liability_is_the_employer_lines_when_the_lines_land_and_zero_otherwise() -> None:
    src, dst = _assignment_world(
        extra_src=(
            _earning("l-full", "s-full", 100),
            "INSERT INTO public.salary_slip_deduction VALUES ('l-emp','s-full','c-emp',7,10,1,1)",
            _earning("l-start", "s-start", 90),  # does not add up to the 100 gross
            "INSERT INTO public.salary_slip_deduction VALUES ('l-emp2','s-start','c-emp',7,10,1,1)",
        )
    )
    calculations = EnrolmentMaps(src, dst).get("payroll_calculation")
    assert calculations["s-full"]["employer_liability_amount"] == Decimal(7)
    assert calculations["s-start"]["employer_liability_amount"] == Decimal(0)  # its lines are refused


# --- the pay-assignment mint (ruling P2) ------------------------------------------------------------


def _rows(dst):
    return dst.execute(
        sa.text(
            "SELECT employee_ref, revision_id, effective_from, effective_to, status, source_ref, source_version "
            "FROM mod_payroll.employee_pay_assignments WHERE source_ref LIKE 'legacy-payslip-history:%'"
        )
    ).all()


def test_a_payslip_with_no_assignment_gets_a_closed_imported_one_and_nothing_else_is_made() -> None:
    src, dst = _assignment_world()
    result = run_mint_step("pay_assignment_history", src, dst, CTX)
    assert result.refused is None and (result.created, result.existing) == (1, 0)
    assert result.details == {"pay_assignment_history_minted": 1, "pay_assignment_history_people": 1}
    assert result.tables == {"mod_payroll.employee_pay_assignments": 1}
    ((employee, revision, start, end, status, source_ref, version),) = _rows(dst)
    assert (employee, revision, start, end) == ("e4", "rev1", "2026-01-01", "2026-01-31")  # only that period
    assert status == "ended"  # v2's payroll reads only `active` assignments: this one can never be used
    assert source_ref == "legacy-payslip-history:s-none" and version == "1"
    # the two-overlap slip, the other-structure slip and the covered slips got nothing
    assert dst.execute(sa.text("SELECT count(*) FROM mod_payroll.employee_pay_assignments")).scalar() == 6


def test_the_mint_is_idempotent_and_the_made_assignment_resolves_the_calculation() -> None:
    src, dst = _assignment_world()
    run_mint_step("pay_assignment_history", src, dst, CTX)
    again = run_mint_step("pay_assignment_history", src, dst, CTX)
    assert (again.created, again.existing) == (0, 1)
    assert len(_rows(dst)) == 1
    maps = EnrolmentMaps(src, dst)
    assert maps.get("payroll_calculation")["s-none"]["assignment_id"] == _rows_id(dst)


def _rows_id(dst):
    return dst.execute(
        sa.text(
            "SELECT id FROM mod_payroll.employee_pay_assignments WHERE source_ref = 'legacy-payslip-history:s-none'"
        )
    ).scalar()


def test_the_calculation_map_runs_the_mint_first_when_minting_is_on() -> None:
    assert MAP_MINTS["payroll_calculation"] == "pay_assignment_history"
    src, dst = _assignment_world()
    maps = EnrolmentMaps(src, dst, mint_context=CTX)
    calculations = maps.get("payroll_calculation")
    assert calculations["s-none"]["assignment_id"] == _rows_id(dst)
    assert [r.step for r in maps.mint_results()] == ["pay_assignment_history"]
    assert maps.assumptions() == {}  # the mint's counts travel on its result, not on a map


def test_a_payslip_that_would_not_land_anyway_is_not_covered() -> None:
    src, dst = _assignment_world(
        extra_src=(
            _slip_row("s-cancelled", "e4", status="CANCELLED", start="2026-02-01", end="2026-02-28"),
            _slip_row("s-draft", "e4", run="r-draft", start="2026-03-01", end="2026-03-31"),
            _slip_row("s-nobody", "e9", start="2026-04-01", end="2026-04-30"),  # an employee that was not imported
        )
    )
    result = run_mint_step("pay_assignment_history", src, dst, CTX)
    assert result.created == 1 and [r[4] for r in _rows(dst)] == ["ended"]
    assert _rows(dst)[0][2:4] == ("2026-01-01", "2026-01-31")


def test_two_payslips_of_one_period_share_one_made_assignment() -> None:
    src, dst = _assignment_world(extra_src=(_slip_row("s-none2", "e4", run="r-posted"),))
    assert run_mint_step("pay_assignment_history", src, dst, CTX).created == 1


def test_a_payslip_of_another_organisation_is_a_blocker_and_no_tenant_is_a_refusal() -> None:
    src, dst = _assignment_world()
    src.execute(sa.text("UPDATE public.salary_slip SET organization_id = 't2' WHERE slip_id = 's-none'"))
    result = run_mint_step("pay_assignment_history", src, dst, CTX)
    assert result.created == 0 and result.blockers == [
        "a payslip belongs to another organisation than the run's tenant"
    ]
    refused = run_mint_step(
        "pay_assignment_history", src, dst, MintContext(tenant_id=None, occurred_at=CTX.occurred_at)
    )
    assert refused.refused is not None and refused.created == 0


# --- the census and the gate ----------------------------------------------------------------------


def _families_of_a_full_run():
    src, dst = _assignment_world(
        extra_src=(
            _slip_row("s-cut", "e1", gross=100.4, net=100, start="2026-02-01", end="2026-02-28"),
            _earning("l-cut", "s-cut", 100.4),
        )
    )
    maps = EnrolmentMaps(src, dst, mint_context=CTX)
    maps.get("pay_component_kind")
    maps.get("payslip_line")
    maps.get("payroll_calculation")
    found = census.collect_assumptions(maps.assumptions(), maps.mint_results())
    families = rejection_gate.collect_families([], {"assumptions": found})
    return found, families


def test_every_counted_condition_reaches_the_census_and_becomes_a_gate_family_that_needs_a_ruling() -> None:
    found, families = _families_of_a_full_run()
    by_code = {(a["code"], a["source_table"], a["destination_table"]): a["count"] for a in found}
    assert by_code == {
        ("pay_component_employer_cost_from_deduction", "public.salary_component", "mod_payroll.pay_components"): 1,
        ("payslip_net_rounded", "public.salary_slip", "mod_payroll.payroll_calculation_lines"): 1,
        ("payslip_without_source_lines", "public.salary_slip", "mod_payroll.payroll_calculation_lines"): 5,
        ("pay_assignment_history_minted", "public.salary_slip", "mod_payroll.employee_pay_assignments"): 1,
        ("pay_assignment_history_people", "public.salary_slip", "mod_payroll.employee_pay_assignments"): 1,
    }
    codes = {key[3] for key in families}
    assert codes == {
        "assumption:pay_component_employer_cost_from_deduction",
        "assumption:payslip_net_rounded",
        "assumption:payslip_without_source_lines",
        "assumption:pay_assignment_history_minted",
        "assumption:pay_assignment_history_people",
    }
    # without a ruling the run cannot be accepted: an unlisted family is a violation
    verdict = rejection_gate.evaluate(
        rejection_gate.AllowList("apply", "rehearsal", "snap", "rev", None, {}, (), "f" * 64),
        families,
        {},
        mode="apply",
        snapshot_sha256="snap",
        candidate_revision="rev",
        purpose="rehearsal",
    )
    assert not verdict["passed"]
    assert {v["code"] for v in verdict["violations"] if v["kind"] == "unlisted_family"} == codes


def test_both_new_maps_are_registered_with_their_real_tables_not_a_placeholder() -> None:
    assert census.MAP_ASSUMPTION_TABLES["pay_component_kind"] == (
        "public.salary_component",
        "mod_payroll.pay_components",
    )
    assert census.MAP_ASSUMPTION_TABLES["payslip_line"][0] == "public.salary_slip"
    assert census.MINT_ASSUMPTION_TABLES["pay_assignment_history"][1] == "mod_payroll.employee_pay_assignments"
    assert "mod_payroll.employee_pay_assignments" in minting.MINT_TARGET_TABLES


def test_a_refusal_of_a_line_is_a_stable_code_the_gate_counts_by_row() -> None:
    for reason in (
        "payslip_lines_do_not_total",
        "payslip_net_unexplained",
        "payslip_line_flag_conflict",
        "payslip_line_kind_conflict",
        "payslip_sequence_collision",
        "payslip_not_posted",
        "payslip_run_not_posted",
        "pay_component_type_unmapped",
        "pay_rule_statutory_not_convertible",
        "payroll_run_status_not_posted",
    ):
        assert census.reason_code(f"transform_queue:{reason}") == f"transform_queue:{reason}"


# --- the wiring -----------------------------------------------------------------------------------


def test_the_pairings_read_the_new_maps_and_no_old_one() -> None:
    by_key = {}
    for p in WAVE2_PAIRINGS:
        by_key.setdefault((p.destination, p.source), p)
    components = by_key[("mod_payroll.pay_components", "public.salary_component")]
    assert components.lookups["kind"] == ("pay_component_kind", "id", "kind")
    assert "kind" not in components.renames and "kind" not in components.fk_rewrites
    for source in ("public.salary_slip_earning", "public.salary_slip_deduction"):
        lines = by_key[("mod_payroll.payroll_calculation_lines", source)]
        assert lines.lookups["calculation_method"] == ("payslip_line", "id", "calculation_method")
    used = {
        name for p in WAVE2_PAIRINGS for name in (*p.fk_rewrites.values(), *(m for m, _k, _f in p.lookups.values()))
    }
    assert not {"payroll_line_method", "pay_component_kind_by_legacy"} & used
    assert not {"payroll_line_method", "pay_component_kind_by_legacy"} & set(MAP_BUILDERS)


def test_a_payslip_that_lost_its_employer_cost_with_its_lines_is_counted() -> None:
    src = _conn(
        (
            *_BASE,
            _slip_row("a", "e1", gross=100, ded=10, net=90),
            _earning("la", "a", 100),
            "INSERT INTO public.salary_slip_deduction VALUES ('ld','a','c-pen',99,10,0,0)",  # does not add up
            "INSERT INTO public.salary_slip_deduction VALUES ('le','a','c-emp',7,20,1,1)",
            _slip_row("b", "e2", gross=100, ded=0, net=100),  # fails too, but held no employer line
            _earning("lb", "b", 90),
        )
    )
    maps = EnrolmentMaps(src, _conn(()))
    assert maps.get("payslip_line")["le"] == {"_refusal": "payslip_lines_do_not_total"}
    counts = maps.assumptions()["payslip_line"]
    assert counts["payslip_totals_kept_lines_refused"] == 2
    assert counts["payslip_employer_cost_dropped"] == 1
    found = census.collect_assumptions(maps.assumptions(), [])
    assert {a["code"]: a["count"] for a in found if "dropped" in a["code"]} == {"payslip_employer_cost_dropped": 1}
    families = rejection_gate.collect_families([], {"assumptions": found})
    assert any(key[3] == "assumption:payslip_employer_cost_dropped" for key in families)


def test_a_statutory_rule_gets_no_basis_rows_because_the_import_refuses_the_rule() -> None:
    src = _conn(
        (
            *_BASE,
            "UPDATE public.salary_component SET abbr = 'PEN' WHERE component_id = 'c-pen'",
            "CREATE TABLE public.salary_structure (structure_id TEXT, organization_id TEXT)",
            "INSERT INTO public.salary_structure VALUES ('st1','t1')",
            # PENSION (statutory) at 8% of BSC, and an ordinary component at 10% of BSC
            "INSERT INTO public.salary_structure_deduction VALUES ('d1','st1','c-pen',NULL,1,'BSC * 0.08',NULL)",
            "INSERT INTO public.salary_structure_earning VALUES ('e1','st1','c-odd',NULL,1,'BSC * 0.1',NULL)",
        )
    )
    dst = _conn(("CREATE TABLE mod_payroll.pay_rule_bases (id TEXT, tenant_id TEXT, rule_id TEXT, component_id TEXT)",))
    result = run_mint_step("pay_rule_bases", src, dst, CTX)
    assert result.created == 1 and result.blockers == []
    assert dst.execute(sa.text("SELECT rule_id FROM mod_payroll.pay_rule_bases")).scalars().all() == ["e1"]


def test_a_statutory_component_without_an_abbreviation_gets_no_basis_rows_either() -> None:
    # importer small fixes 7 (#119 review N-1): the statutory list used to be built only from components that have an
    # abbreviation, so a statutory component without one slipped past the skip while its rule was refused by the map
    src = _conn(
        (
            *_BASE,
            "INSERT INTO public.salary_component VALUES ('c-nhf','t1',NULL,0,'NHF','DEDUCTION',1)",
            "CREATE TABLE public.salary_structure (structure_id TEXT, organization_id TEXT)",
            "INSERT INTO public.salary_structure VALUES ('st1','t1')",
            # NHF (statutory, no abbreviation) at 2.5% of BSC, and an ordinary component at 10% of BSC
            "INSERT INTO public.salary_structure_deduction VALUES ('d1','st1','c-nhf',NULL,1,'BSC * 0.025',NULL)",
            "INSERT INTO public.salary_structure_earning VALUES ('e1','st1','c-odd',NULL,1,'BSC * 0.1',NULL)",
        )
    )
    maps = EnrolmentMaps(src, _conn(()))
    assert maps.get("payroll_rule_conversion")["d1"] == {"_refusal": payslip_lines.REASON_STATUTORY_RULE}
    dst = _conn(("CREATE TABLE mod_payroll.pay_rule_bases (id TEXT, tenant_id TEXT, rule_id TEXT, component_id TEXT)",))
    result = run_mint_step("pay_rule_bases", src, dst, CTX)
    assert result.created == 1 and result.blockers == []
    assert dst.execute(sa.text("SELECT rule_id FROM mod_payroll.pay_rule_bases")).scalars().all() == ["e1"]


def test_the_payroll_columns_without_a_database_check_are_on_the_landed_value_list() -> None:
    # #118's landed-value check: a closed-vocabulary column with no database check lets an unreadable word land
    from dotmac_payroll.models import PayComponent, PayrollCalculationLine, PayStructureRule

    from erp_v2.importer import landed_vocabulary

    declared = {(v.destination_table, v.column): v.allowed for v in landed_vocabulary.landed_vocabulary()}

    def checked_words(table, column: str) -> set[str] | None:
        for constraint in table.constraints:
            text = str(getattr(constraint, "sqltext", ""))
            if text.startswith(f"{column} IN"):
                return {w.strip().strip("'") for w in text[text.index("(") + 1 : text.index(")")].split(",")}
        return None

    # the premise: the lines table has no check on these two columns; the module checks the same words elsewhere
    assert checked_words(PayrollCalculationLine.__table__, "component_kind") is None
    assert checked_words(PayrollCalculationLine.__table__, "calculation_method") is None
    kinds, methods = (
        checked_words(PayComponent.__table__, "kind"),
        checked_words(PayStructureRule.__table__, "calculation_method"),
    )
    assert declared[("mod_payroll.payroll_calculation_lines", "component_kind")] == kinds
    assert declared[("mod_payroll.pay_structure_rules", "component_kind")] == kinds
    assert declared[("mod_payroll.payroll_calculation_lines", "calculation_method")] == methods
    # columns the database already checks are not repeated here
    for table, column in (
        ("mod_payroll.pay_components", "kind"),
        ("mod_payroll.pay_components", "status"),
        ("mod_payroll.pay_structures", "status"),
        ("mod_payroll.employee_pay_assignments", "status"),
        ("mod_payroll.payroll_runs", "status"),
    ):
        assert (table, column) not in declared
    # the real destination metadata carries them (a renamed table or column cannot silently leave the check)
    from erp_v2.importer import cli

    tables = cli._destination_tables()
    for table, column in declared:
        if table.startswith("mod_payroll."):
            assert column in tables[table].c, (table, column)
