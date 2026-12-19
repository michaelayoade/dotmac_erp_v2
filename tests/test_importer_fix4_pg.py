"""Importer fix 4 (payslip lines) on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Lands components, structures, assignments, runs, payslips and payslip lines through the REAL wave-2 pairings against
the migrated destination, so every value is judged by the real constraints and the real foreign keys:

* one payslip with all nine v1 component types lands with its lines: each kind's sum equals its total field, the
  employer pension is an employer cost and not a deduction, and every line is ``input`` with its legacy evidence;
* a payslip with no assignment gets a closed, imported one (ruling P2); a mid-month starter matches by overlap;
* a payslip whose single line does not fit its prorated gross (ruling P1) keeps its totals and has its line refused by
  name; a run that is not POSTED and a cancelled payslip are named refusals;
* nothing posts: no liability, no journal, and every account reference on a line is empty.

Source setup follows test_importer_fix3_pg.py: a throwaway schema per run, the pairings' sources rewritten to it, a
source connection whose search_path carries the schema, and a unique tenant per run. Every NOT NULL destination column
of each landed table is supplied by the pairing (see the comments on each source table)."""

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyPerson, PartyType, Tenant
from dotmac_payroll.models import (
    EmployeePayAssignment,
    PayComponent,
    PayrollCalculation,
    PayrollCalculationLine,
    PayrollRun,
    PayStructure,
)
from dotmac_people.models import Employee
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.landed_vocabulary import check_landed_values, landed_vocabulary
from erp_v2.importer.minting import MintContext
from erp_v2.importer.payroll_reconciliation import reconcile_payroll
from erp_v2.importer.wave2 import WAVE2_PAIRINGS
from erp_v2.importer.waves36 import build_specs

DESTINATIONS = (
    "mod_payroll.pay_components",
    "mod_payroll.pay_structures",
    "mod_payroll.employee_pay_assignments",
    "mod_payroll.payroll_runs",
    "mod_payroll.payroll_calculations",
    "mod_payroll.payroll_calculation_lines",
)
DEST_TABLES = {
    "mod_payroll.pay_components": PayComponent.__table__,
    "mod_payroll.pay_structures": PayStructure.__table__,
    "mod_payroll.employee_pay_assignments": EmployeePayAssignment.__table__,
    "mod_payroll.payroll_runs": PayrollRun.__table__,
    "mod_payroll.payroll_calculations": PayrollCalculation.__table__,
    "mod_payroll.payroll_calculation_lines": PayrollCalculationLine.__table__,
}
# The source columns each pairing reads. NOT NULL destination columns without a server default and where they come
# from: pay_components id/tenant_id/component_code/name/kind(map)/status(map of v1 is_active); pay_structures also
# currency_code and minor_units (run constant); assignments employee_ref/revision_id/effective_from/source_ref/
# source_version/status; runs run_ref/period_*/currency_code/minor_units/status/created_by_id (run constants)/
# created_at; calculations run_id/employee_ref/assignment_id/revision_id/revision_version/proration_factor/four
# amounts/calculated_at; lines tenant_id (run constant)/calculation_id/component_*/sequence/method/amount/evidence_ref.
COLUMNS = {
    "salary_component": (
        "component_id",
        "organization_id",
        "component_code",
        "component_name",
        "abbr",
        "component_type",
        "description",
        "expense_account_id",
        "liability_account_id",
        "is_statutory",
        "depends_on_payment_days",
        "is_active",
    ),
    "salary_structure": (
        "structure_id",
        "organization_id",
        "structure_code",
        "structure_name",
        "currency_code",
        "created_at",
        "is_active",
    ),
    "salary_structure_assignment": (
        "assignment_id",
        "organization_id",
        "employee_id",
        "structure_id",
        "from_date",
        "to_date",
    ),
    "payroll_entry": (
        "entry_id",
        "organization_id",
        "entry_number",
        "start_date",
        "end_date",
        "currency_code",
        "status",
        "created_at",
        "employee_count",
        "journal_entry_id",
        "total_gross_pay",
        "total_deductions",
        "total_net_pay",
    ),
    "salary_slip": (
        "slip_id",
        "organization_id",
        "employee_id",
        "structure_id",
        "payroll_entry_id",
        "status",
        "start_date",
        "end_date",
        "payment_days",
        "total_working_days",
        "gross_pay",
        "total_deduction",
        "net_pay",
        "created_at",
        "currency_code",
        "amount_paid",
    ),
    "salary_slip_earning": (
        "line_id",
        "slip_id",
        "component_id",
        "component_name",
        "amount",
        "year_to_date",
        "statistical_component",
        "do_not_include_in_total",
        "display_order",
    ),
    "salary_slip_deduction": (
        "line_id",
        "slip_id",
        "component_id",
        "component_name",
        "amount",
        "year_to_date",
        "statistical_component",
        "do_not_include_in_total",
        "display_order",
    ),
}
DDL = (
    "CREATE TABLE salary_component (component_id uuid, organization_id uuid, component_code text, "
    "component_name text, abbr text, component_type text, description text, expense_account_id uuid, "
    "liability_account_id uuid, is_statutory boolean, depends_on_payment_days boolean, is_active boolean)",
    "CREATE TABLE salary_structure (structure_id uuid, organization_id uuid, structure_code text, "
    "structure_name text, currency_code text, created_at timestamptz, is_active boolean)",
    "CREATE TABLE salary_structure_assignment (assignment_id uuid, organization_id uuid, employee_id uuid, "
    "structure_id uuid, from_date date, to_date date)",
    "CREATE TABLE payroll_entry (entry_id uuid, organization_id uuid, entry_number text, start_date date, "
    "end_date date, currency_code text, status text, created_at timestamptz, employee_count integer, "
    "journal_entry_id uuid, total_gross_pay numeric(18,2), total_deductions numeric(18,2), "
    "total_net_pay numeric(18,2))",
    "CREATE TABLE salary_slip (slip_id uuid, organization_id uuid, employee_id uuid, structure_id uuid, "
    "payroll_entry_id uuid, status text, start_date date, end_date date, payment_days numeric, "
    "total_working_days numeric, gross_pay numeric(18,2), total_deduction numeric(18,2), net_pay numeric(18,2), "
    "created_at timestamptz, currency_code text, amount_paid numeric(18,2))",
    "CREATE TABLE journal_entry_line (journal_entry_id uuid, debit_amount numeric(18,2))",
    "CREATE TABLE salary_slip_earning (line_id uuid, slip_id uuid, component_id uuid, component_name text, "
    "amount numeric(18,2), year_to_date numeric(18,2), statistical_component boolean, "
    "do_not_include_in_total boolean, display_order integer)",
    "CREATE TABLE salary_slip_deduction (line_id uuid, slip_id uuid, component_id uuid, component_name text, "
    "amount numeric(18,2), year_to_date numeric(18,2), statistical_component boolean, "
    "do_not_include_in_total boolean, display_order integer)",
)

# v1 component code -> (v1 type, kind v2 must hold)
COMPONENTS = {
    "BASIC": ("EARNING", "earning"),
    "HOUSING": ("EARNING", "earning"),
    "TRANSPORT": ("EARNING", "earning"),
    "OTHER": ("EARNING", "earning"),
    "PAYE": ("DEDUCTION", "deduction"),
    "PENSION": ("DEDUCTION", "deduction"),
    "NHF": ("DEDUCTION", "deduction"),
    "LOAN_REPAYMENT": ("DEDUCTION", "deduction"),
    "PENSION_EMPLOYER": ("DEDUCTION", "employer_liability"),  # v1 types it DEDUCTION; v2 holds an employer cost
}
OWED_TABLES = (
    "mod_payroll.payroll_liabilities",
    "mod_payroll.payroll_liability_settlements",
    "erp_payroll_payout_batches",
    "erp_payroll_payout_lines",
    "mod_accounting.journal_entries",
    "mod_accounting.journal_lines",
    "outbox_events",
)
JAN = (date(2026, 1, 1), date(2026, 1, 31))
FEB = (date(2026, 2, 1), date(2026, 2, 28))
NOW = datetime(2026, 12, 19, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_tenant_and_employees(engine, tenant: UUID, names: tuple[str, ...]) -> dict[str, UUID]:
    employees: dict[str, UUID] = {}
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix4"))
        db.commit()
        for name in names:
            party = uuid4()
            db.add(Party(id=party, tenant_id=tenant, party_type=PartyType.person, display_name=name))
            db.flush()
            db.add(PartyPerson(party_id=party, first_name=name, last_name="Emp"))
            db.flush()
            employee = Employee(tenant_id=tenant, party_id=party, employee_code=name, date_of_joining=date(2025, 1, 1))
            db.add(employee)
            db.flush()
            employees[name] = employee.id
        db.commit()
    return employees


def _land(engine) -> dict:
    tenant, schema = uuid4(), f"fix4_{uuid4().hex[:12]}"
    employees = _seed_tenant_and_employees(engine, tenant, ("E1", "E2", "E3", "E4", "E5", "E6", "E7"))
    comp = {code: uuid4() for code in COMPONENTS}
    structure = uuid4()
    runs = {"jan": uuid4(), "feb": uuid4()}
    slip = {n: uuid4() for n in ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8")}
    line_ids: dict[str, UUID] = {}

    def line_id(name: str) -> UUID:
        line_ids[name] = uuid4()
        return line_ids[name]

    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for statement in DDL:
            c.exec_driver_sql(statement)
        for code, (ctype, _kind) in COMPONENTS.items():
            c.execute(
                sa.text(
                    "INSERT INTO salary_component VALUES (:i, :t, :c, :n, :c, :y, NULL, NULL, NULL, :s, false, :a)"
                ),
                {
                    "i": comp[code],
                    "t": tenant,
                    "c": code,
                    "n": code.title(),
                    "y": ctype,
                    "s": ctype == "DEDUCTION",
                    "a": None if code == "OTHER" else True,  # a NULL flag lands retired (importer small fixes 7, N-1)
                },
            )
        c.execute(
            sa.text("INSERT INTO salary_structure VALUES (:i, :t, 'STD', 'Standard', 'NGN', :n, NULL)"),
            {"i": structure, "t": tenant, "n": NOW},
        )
        # E1 full assignment, E2 a mid-month starter (assigned from 15 January), E3 none (ruling P2), E4/E5/E6 full
        for name, start in (
            ("E1", date(2025, 1, 1)),
            ("E2", date(2026, 1, 15)),
            ("E4", date(2025, 1, 1)),
            ("E5", date(2025, 1, 1)),
            ("E6", date(2025, 1, 1)),
            ("E7", date(2025, 1, 1)),
        ):
            c.execute(
                sa.text("INSERT INTO salary_structure_assignment VALUES (:i, :t, :e, :s, :f, NULL)"),
                {"i": uuid4(), "t": tenant, "e": employees[name], "s": structure, "f": start},
            )
        totals = {"jan": [0, Decimal(0), Decimal(0), Decimal(0)], "feb": [0, Decimal(0), Decimal(0), Decimal(0)]}

        def add_slip(key, who, run, status, gross, deduction, net) -> None:
            period = JAN if run == "jan" else FEB
            for position, amount in enumerate((1, gross, deduction, net)):  # the run header totals every slip it holds
                totals[run][position] += Decimal(amount)
            c.execute(
                sa.text(
                    "INSERT INTO salary_slip VALUES "
                    "(:i, :t, :e, :s, :r, :st, :f, :te, 22, 22, :g, :d, :n, :c, 'NGN', 0)"
                ),
                {
                    "i": slip[key],
                    "t": tenant,
                    "e": employees[who],
                    "s": structure,
                    "r": runs[run],
                    "st": status,
                    "f": period[0],
                    "te": period[1],
                    "g": Decimal(gross),
                    "d": Decimal(deduction),
                    "n": Decimal(net),
                    "c": NOW,
                },
            )

        def add_line(table, name, slip_key, code, amount, sequence, excluded=False) -> None:
            c.execute(
                sa.text(f"INSERT INTO {table} VALUES (:i, :s, :c, :n, :a, 0, :x, :x, :q)"),  # noqa: S608
                {
                    "i": line_id(name),
                    "s": slip[slip_key],
                    "c": comp[code],
                    "n": code.title(),
                    "a": Decimal(amount),
                    "x": excluded,
                    "q": sequence,
                },
            )

        # s1: all nine component types; gross and deductions add up exactly; the employer pension is flagged v1-style
        add_slip("s1", "E1", "jan", "POSTED", "67500.50", "13687.51", "53812.99")
        for sequence, (code, amount) in enumerate(
            (("BASIC", "50000.00"), ("HOUSING", "10000.00"), ("TRANSPORT", "5000.00"), ("OTHER", "2500.50")), start=1
        ):
            add_line("salary_slip_earning", f"s1_{code}", "s1", code, amount, sequence)
        for sequence, (code, amount) in zip(
            (10, 20, 30, 40),
            (("PAYE", "6000.00"), ("PENSION", "5000.00"), ("NHF", "1687.51"), ("LOAN_REPAYMENT", "1000.00")),
            strict=True,
        ):
            add_line("salary_slip_deduction", f"s1_{code}", "s1", code, amount, sequence)
        add_line("salary_slip_deduction", "s1_PENSION_EMPLOYER", "s1", "PENSION_EMPLOYER", "6000.00", 50, excluded=True)
        # s2: the mid-month starter; s3: no assignment in v1 (P2); s4: v1 rounded the net to whole naira
        add_slip("s2", "E2", "jan", "POSTED", "30000.00", "0.00", "30000.00")
        add_line("salary_slip_earning", "s2_BASIC", "s2", "BASIC", "30000.00", 1)
        add_slip("s3", "E3", "jan", "PAID", "20000.00", "0.00", "20000.00")
        add_line("salary_slip_earning", "s3_BASIC", "s3", "BASIC", "20000.00", 1)
        add_slip("s4", "E4", "jan", "POSTED", "10000.40", "0.00", "10000.00")
        add_line("salary_slip_earning", "s4_BASIC", "s4", "BASIC", "10000.40", 1)
        # s5 (ruling P1): its one BASIC line holds the full month, the gross is prorated: line refused, totals land
        add_slip("s5", "E5", "jan", "POSTED", "30000.00", "0.00", "30000.00")
        add_line("salary_slip_earning", "s5_BASIC", "s5", "BASIC", "40000.00", 1)
        # s6: its run is a DRAFT; s7: a cancelled payslip
        add_slip("s6", "E1", "feb", "POSTED", "1000.00", "0.00", "1000.00")
        add_line("salary_slip_earning", "s6_BASIC", "s6", "BASIC", "1000.00", 1)
        add_slip("s7", "E6", "jan", "CANCELLED", "1000.00", "0.00", "1000.00")
        add_line("salary_slip_earning", "s7_BASIC", "s7", "BASIC", "1000.00", 1)
        # s8: both tables and an employer line, and the lines do not add up (deduction 100 against 90 recorded): every
        # line is refused, the totals land, and the employer cost it held is counted
        add_slip("s8", "E7", "jan", "POSTED", "1000.00", "90.00", "910.00")
        add_line("salary_slip_earning", "s8_BASIC", "s8", "BASIC", "1000.00", 1)
        add_line("salary_slip_deduction", "s8_PAYE", "s8", "PAYE", "100.00", 10)
        add_line("salary_slip_deduction", "s8_PENSION_EMPLOYER", "s8", "PENSION_EMPLOYER", "50.00", 20, excluded=True)
        journal = uuid4()  # the January run's v1 journal: its debits equal the gross of every payslip of the run
        for amount in (totals["jan"][1] - Decimal("1000"), Decimal("1000")):
            c.execute(sa.text("INSERT INTO journal_entry_line VALUES (:j, :a)"), {"j": journal, "a": amount})
        for key, (period, status) in {"jan": (JAN, "POSTED"), "feb": (FEB, "DRAFT")}.items():
            count, gross_total, deduction_total, net_total = totals[key]
            c.execute(
                sa.text("INSERT INTO payroll_entry VALUES (:i, :t, :n, :s, :e, 'NGN', :st, :c, :k, :j, :g, :d, :nt)"),
                {
                    "i": runs[key],
                    "t": tenant,
                    "n": f"RUN-{key}",
                    "s": period[0],
                    "e": period[1],
                    "st": status,
                    "c": NOW,
                    "k": int(count),
                    "j": journal if key == "jan" else None,
                    "g": gross_total,
                    "d": deduction_total,
                    "nt": net_total,
                },
            )

    pairings = [
        replace(p, source=f"{schema}.{p.source.rpartition('.')[2]}")
        for p in WAVE2_PAIRINGS
        if p.destination in DESTINATIONS and p.source is not None
    ]
    columns = {f"{schema}.{name}": cols for name, cols in COLUMNS.items()}
    specs, _generated = build_specs(pairings, columns, DEST_TABLES)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    ordered = []
    for destination in DESTINATIONS:  # parents first; both line specs share one destination
        ordered.extend(s for s in specs if s.destination_table == destination)
    ctx = MintContext(
        tenant_id=tenant,
        actor_id=str(uuid4()),
        occurred_at=NOW,
        payroll_net_payable_account_ref="acct-net-payable",
    )
    constants = {"tenant_id": tenant, "minor_units": 2, "created_by_id": uuid4()}
    out: dict = {"employees": employees, "slip": slip, "line_ids": line_ids, "comp": comp, "tenant": tenant}
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, c, mint_context=ctx)
            reports = []
            for spec in ordered:
                reports.append(
                    (
                        spec,
                        execute_transform(src, c, spec, id_maps=maps.for_spec(spec), run_constants=constants),
                    )
                )
            out["reports"] = reports
            out["assumptions"] = maps.assumptions()
            out["mints"] = {m.step: m for m in maps.mint_results()}
            tid = {"t": tenant}

            def rows(sql):
                return c.execute(sa.text(sql), tid).all()

            out["components"] = dict(
                rows("SELECT component_code, kind FROM mod_payroll.pay_components WHERE tenant_id = :t")
            )
            out["component_status"] = dict(
                rows("SELECT component_code, status FROM mod_payroll.pay_components WHERE tenant_id = :t")
            )
            out["structure_status"] = [
                r[0] for r in rows("SELECT status FROM mod_payroll.pay_structures WHERE tenant_id = :t")
            ]
            out["runs"] = dict(rows("SELECT run_ref, status FROM mod_payroll.payroll_runs WHERE tenant_id = :t"))
            out["calculations"] = {
                r[0]: r[1:]
                for r in rows(
                    "SELECT id, gross_amount, deduction_amount, net_amount, employer_liability_amount, assignment_id "
                    "FROM mod_payroll.payroll_calculations WHERE tenant_id = :t"
                )
            }
            out["lines"] = rows(
                "SELECT calculation_id, component_code, component_kind, calculation_method, amount, evidence_ref, "
                "expense_account_ref, liability_account_ref, liability_destination_ref, sequence "
                "FROM mod_payroll.payroll_calculation_lines WHERE tenant_id = :t"
            )
            out["assignments"] = rows(
                "SELECT id, employee_ref, effective_from, effective_to, status, source_ref "
                "FROM mod_payroll.employee_pay_assignments WHERE tenant_id = :t"
            )
            # every table a posting, a liability, a payout or an event would write to: exact counts for the tenant
            out["owed"] = {
                table: c.execute(sa.text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), tid).scalar_one()  # noqa: S608
                for table in OWED_TABLES
            }
            # #118's landed-value check over the line columns the database does not check itself
            lines_vocabulary = tuple(
                v for v in landed_vocabulary() if v.destination_table == "mod_payroll.payroll_calculation_lines"
            )
            out["landed_values"] = check_landed_values(c, DEST_TABLES, tenant.hex, lines_vocabulary)
            # the payroll reconciliation, on PostgreSQL, over what just landed (design 3.5; review M-3)
            out["reconciliation"] = reconcile_payroll(src, c, tenant_extent=(tenant,), source_schema=schema)
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    return out


@pytest.fixture(scope="module")
def world(engine):
    return _land(engine)


def _report(world, destination: str, source_table: str | None = None):
    for spec, report in world["reports"]:
        if spec.destination_table == destination and (source_table is None or spec.source_table.endswith(source_table)):
            return report
    raise AssertionError(destination)


def _reasons(report) -> dict[str, str]:
    return {e.source_key: e.reason for e in report.exceptions}


def test_every_spec_ran_and_the_components_hold_the_employer_pension_as_an_employer_cost(world) -> None:
    assert world["components"] == {code: kind for code, (_t, kind) in COMPONENTS.items()}
    assert world["components"]["PENSION_EMPLOYER"] == "employer_liability"
    # a NULL active flag is off in v1: the component and the structure land retired, and OTHER's payslip line (below)
    # still lands, because nothing is refused
    assert world["component_status"] == {code: "retired" if code == "OTHER" else "active" for code in COMPONENTS}
    assert world["structure_status"] == ["retired"]
    assert _report(world, "mod_payroll.pay_components").exceptions == []
    assert world["assumptions"]["pay_component_kind"] == {"pay_component_employer_cost_from_deduction": 1}


def test_a_run_that_is_not_posted_is_a_named_refusal(world) -> None:
    assert world["runs"] == {"RUN-jan": "finalized"}
    runs = _report(world, "mod_payroll.payroll_runs")
    assert set(_reasons(runs).values()) == {"transform_queue:payroll_run_status_not_posted"}


def test_payslips_land_with_their_totals_and_the_refused_ones_are_named(world) -> None:
    slip = world["slip"]
    landed = {k for k, v in slip.items() if v.hex in {str(x).replace("-", "") for x in world["calculations"]}}
    assert landed == {"s1", "s2", "s3", "s4", "s5", "s8"}  # s5 and s8 keep their totals, their lines are refused
    reasons = _reasons(_report(world, "mod_payroll.payroll_calculations"))
    assert reasons[str(slip["s6"])] == "transform_queue:payslip_run_not_posted"
    assert reasons[str(slip["s7"])] == "transform_queue:payslip_not_posted"
    assert set(reasons) == {str(slip["s6"]), str(slip["s7"])}


def test_one_payslip_with_all_nine_component_types_adds_up_by_kind(world) -> None:
    s1 = world["slip"]["s1"]
    lines = [r for r in world["lines"] if UUID(str(r[0])) == s1]
    assert len(lines) == 9
    by_kind: dict[str, Decimal] = {}
    for _calc, _code, kind, _method, amount, *_rest in lines:
        by_kind[kind] = by_kind.get(kind, Decimal(0)) + amount
    calc = next(v for k, v in world["calculations"].items() if UUID(str(k)) == s1)
    gross, deduction, net, employer, _assignment = calc
    assert by_kind == {"earning": gross, "deduction": deduction, "employer_liability": employer}
    assert (gross, deduction, net, employer) == (
        Decimal("67500.50"),
        Decimal("13687.51"),
        Decimal("53812.99"),
        Decimal("6000.00"),
    )
    # every line, not only the sums: component, amount and order exactly as v1 recorded them
    assert sorted((r[1], r[4], r[9]) for r in lines) == sorted(
        [
            ("BASIC", Decimal("50000.00"), 1),
            ("HOUSING", Decimal("10000.00"), 2),
            ("TRANSPORT", Decimal("5000.00"), 3),
            ("OTHER", Decimal("2500.50"), 4),
            ("PAYE", Decimal("6000.00"), 10),
            ("PENSION", Decimal("5000.00"), 20),
            ("NHF", Decimal("1687.51"), 30),
            ("LOAN_REPAYMENT", Decimal("1000.00"), 40),
            ("PENSION_EMPLOYER", Decimal("6000.00"), 50),
        ]
    )
    employer_lines = [r for r in lines if r[1] == "PENSION_EMPLOYER"]
    assert [r[2] for r in employer_lines] == ["employer_liability"]  # an employer cost, never a staff deduction
    assert sorted(r[1] for r in lines if r[2] == "deduction") == ["LOAN_REPAYMENT", "NHF", "PAYE", "PENSION"]


def test_every_landed_line_is_input_with_its_evidence_and_no_account_reference(world) -> None:
    assert world["lines"], "no lines landed"
    for _calc, _code, _kind, method, _amount, evidence, expense, liability, destination, _seq in world["lines"]:
        assert method == "input"
        assert evidence.startswith("legacy:") and "salary_slip_" in evidence
        assert (expense, liability, destination) == (None, None, None)  # never filled from today's component settings


def test_the_prorated_payslip_keeps_its_totals_and_its_single_line_is_refused_by_name(world) -> None:
    s5 = world["slip"]["s5"]
    assert not [r for r in world["lines"] if UUID(str(r[0])) == s5]
    calc = next(v for k, v in world["calculations"].items() if UUID(str(k)) == s5)
    assert calc[:3] == (Decimal("30000.00"), Decimal("0.00"), Decimal("30000.00"))
    reasons = {}
    for spec, report in world["reports"]:
        if spec.destination_table == "mod_payroll.payroll_calculation_lines":
            reasons.update(_reasons(report))
    line = str(world["line_ids"]["s5_BASIC"])
    assert reasons[line] == "transform_queue:payslip_lines_do_not_total"
    assert reasons[str(world["line_ids"]["s6_BASIC"])] == "transform_queue:payslip_run_not_posted"
    assert reasons[str(world["line_ids"]["s7_BASIC"])] == "transform_queue:payslip_not_posted"
    # s8 has lines in both tables and an employer line: ALL three are refused, none lands
    s8_lines = [str(world["line_ids"][f"s8_{name}"]) for name in ("BASIC", "PAYE", "PENSION_EMPLOYER")]
    assert {reasons[k] for k in s8_lines} == {"transform_queue:payslip_lines_do_not_total"}
    assert not [r for r in world["lines"] if UUID(str(r[0])) == world["slip"]["s8"]]
    calc8 = next(v for k, v in world["calculations"].items() if UUID(str(k)) == world["slip"]["s8"])
    assert calc8[:4] == (Decimal("1000.00"), Decimal("90.00"), Decimal("910.00"), Decimal("0.000000"))  # totals kept
    assert set(reasons) == {line, *s8_lines, str(world["line_ids"]["s6_BASIC"]), str(world["line_ids"]["s7_BASIC"])}
    counts = world["assumptions"]["payslip_line"]
    assert counts == {
        "payslip_net_rounded": 1,  # s4
        "payslip_totals_kept_lines_refused": 2,  # s5, s8
        "payslip_employer_cost_dropped": 1,  # s8 held an employer line that now reads 0
        "payslip_without_source_lines": 0,
    }


def test_the_payslip_v1_rounded_keeps_its_recorded_net(world) -> None:
    s4 = world["slip"]["s4"]
    calc = next(v for k, v in world["calculations"].items() if UUID(str(k)) == s4)
    assert calc[:3] == (Decimal("10000.40"), Decimal("0.00"), Decimal("10000.00"))  # net as paid, not recomputed
    assert [r[4] for r in world["lines"] if UUID(str(r[0])) == s4] == [Decimal("10000.40")]


def test_a_payslip_without_an_assignment_gets_a_closed_imported_one_and_the_starter_matches_by_overlap(world) -> None:
    mint = world["mints"]["pay_assignment_history"]
    assert mint.refused is None and mint.created == 1
    assert mint.details == {"pay_assignment_history_minted": 1, "pay_assignment_history_people": 1}
    assert mint.tables == {"mod_payroll.employee_pay_assignments": 1}
    ended = [a for a in world["assignments"] if a[4] == "ended"]
    assert len(ended) == 1
    _id, employee_ref, effective_from, effective_to, _status, source_ref = ended[0]
    assert UUID(str(employee_ref)) == world["employees"]["E3"]
    assert (effective_from, effective_to) == JAN  # only the payslip's period
    assert source_ref == f"legacy-payslip-history:{world['slip']['s3'].hex}"
    # seven assignments: six imported (active) and the one made
    assert sorted(a[4] for a in world["assignments"]) == ["active"] * 6 + ["ended"]
    by_slip = {UUID(str(k)): v for k, v in world["calculations"].items()}
    assert by_slip[world["slip"]["s3"]][4] == ended[0][0]  # the payslip is tied to the made assignment
    starter_assignment = {UUID(str(a[1])): a[0] for a in world["assignments"] if a[4] == "active"}[
        world["employees"]["E2"]
    ]
    assert by_slip[world["slip"]["s2"]][4] == starter_assignment  # assigned from 15 January, matched by overlap


def test_nothing_is_posted_or_owed(world) -> None:
    # exact zero in every table a posting, a liability, a payout or an event would write to, for the landed tenant
    assert world["owed"] == dict.fromkeys(OWED_TABLES, 0)


def test_the_payroll_reconciliation_runs_on_postgresql_over_the_landed_data(world) -> None:
    result = world["reconciliation"]
    counts = dict(result.counts)
    kinds = {f.kind for f in result.findings}
    assert (counts["source_runs"], counts["target_runs"], counts["source_slips"]) == (2, 1, 8)
    assert (counts["target_calculations"], counts["matched_calculations"]) == (6, 6)
    # 18 source lines: 12 landed, 6 refused by name (s5, s6, s7 and the three of s8)
    assert (counts["matched_earning_lines"], counts["matched_deduction_lines"]) == (7, 5)
    assert counts["missing_target_line"] == 6
    # the lines that landed agree with v1 on every field, amount and kind
    for clean in (
        "line_amount_mismatch",
        "line_field_mismatch",
        "component_field_mismatch",
        "line_component_snapshot_mismatch",
        "calculation_amount_mismatch",
        "employee_identity_mismatch",
        "run_journal_gross_mismatch",
        "source_run_total_mismatch",
        "source_run_slip_count_mismatch",
        "ytd_preservation_gap",
        "extra_target_run",
        "extra_target_calculation",
        "extra_target_line",
    ):
        assert clean not in kinds, clean
    # the employer pension of s1 is preserved as an employer cost; only the refused employer line of s8 is a gap
    assert counts["source_line_flag_preservation_gap"] == 2
    # known by design: the payslips whose lines were refused, v1's rounded net, the Feb run (not posted, no journal)
    assert counts["target_calculation_without_lines"] == 2
    assert counts["source_slip_arithmetic_mismatch"] == 1
    assert {
        "target_line_total_mismatch",
        "run_without_linked_journal",
        "unmapped_source_run_status",
        "missing_target_run",
        "historical_obligation_evidence_unknown",
        "missing_target_liability_evidence",
    } <= kinds


def test_every_landed_line_holds_a_kind_and_a_method_the_payroll_module_reads(world) -> None:
    check = world["landed_values"]
    assert check["unreadable"] == [] and check["unavailable"] == []
    assert {(c["column"], c["rows"], c["unreadable_rows"]) for c in check["checked"]} == {
        ("component_kind", 12, 0),
        ("calculation_method", 12, 0),
    }
