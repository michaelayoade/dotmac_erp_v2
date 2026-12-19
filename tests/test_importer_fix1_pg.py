"""Importer-fix PR 1 on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Lands recruitment (applicants, interviews, offers) and disciplinary cases with a response through the real e2 specs
against the migrated destination, so each mapped value is judged by the real check constraint; proves the source-side
unique winner SQL on a PostgreSQL enum column, and that a bad integer never reaches the receipt text.

Source snapshot setup follows test_importer_legacy_quotes_pg.py: a throwaway schema per run, the pairings' source
rewritten to it (the real CLI does the same in _resolve_sources), a separate source connection whose search_path
carries the schema (enrolment SQL reads bare names), and a unique tenant per run."""

from dataclasses import replace
from datetime import date
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyPerson, PartyType, Tenant
from dotmac_people.models import Employee
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.fleet import MaintenanceRecord
from erp_v2.hr.discipline import CaseResponse, DisciplinaryCase
from erp_v2.hr.recruitment import Interview, JobApplicant, JobOffer
from erp_v2.importer.e2 import E2_PAIRINGS
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.spec import DestinationColumn, UniqueWinner, build_spec
from erp_v2.importer.unique_winner import UniqueWinnerRefused, check_rank_labels, superseded_keys
from erp_v2.importer.wave2 import Pairing
from erp_v2.importer.waves36 import build_specs

OPENING = UUID(int=500)

DEST_TABLES = {
    "hr_job_applicants": JobApplicant.__table__,
    "hr_interviews": Interview.__table__,
    "hr_job_offers": JobOffer.__table__,
    "hr_disciplinary_cases": DisciplinaryCase.__table__,
    "hr_case_responses": CaseResponse.__table__,
}

LEGACY_COLUMNS = {
    "public.job_applicant": (
        "applicant_id",
        "organization_id",
        "application_number",
        "job_opening_id",
        "first_name",
        "last_name",
        "email",
        "applied_on",
        "status",
        "notes",
        "verification_token",
    ),
    "public.interview": (
        "interview_id",
        "organization_id",
        "applicant_id",
        "round",
        "interview_type",
        "scheduled_from",
        "scheduled_to",
        "status",
        "strengths",
    ),
    "public.job_offer": (
        "offer_id",
        "organization_id",
        "offer_number",
        "applicant_id",
        "job_opening_id",
        "offer_date",
        "valid_until",
        "base_salary",
        "currency_code",
        "status",
    ),
    "public.disciplinary_case": (
        "case_id",
        "organization_id",
        "case_number",
        "employee_id",
        "violation_type",
        "severity",
        "subject",
        "reported_date",
        "status",
    ),
    "public.case_response": (
        "response_id",
        "organization_id",
        "case_id",
        "response_text",
        "submitted_at",
    ),
}

# (v1 status, landed v2 status or None when refused)
APPLICANTS = [
    ("NEW", "applied"),
    ("SCREENING", "screening"),
    ("SHORTLISTED", "screening"),
    ("INTERVIEW_SCHEDULED", "interview"),
    ("INTERVIEW_COMPLETED", "interview"),
    ("OFFER_EXTENDED", "offer"),
    ("OFFER_DECLINED", "withdrawn"),
    ("HIRED", "hired"),
    ("REJECTED", "rejected"),
    ("WITHDRAWN", "withdrawn"),
    ("SELECTED", None),
    ("OFFER_ACCEPTED", None),
    ("BOGUS", None),
    (None, None),
]
# (v1 case status, v1 severity, landed status, landed severity); None = refused
CASES = [
    ("DRAFT", "MINOR", "reported", "minor"),
    ("QUERY_ISSUED", "MAJOR", "queried", "major"),
    ("RESPONSE_RECEIVED", "CRITICAL", "queried", "gross"),
    ("HEARING_COMPLETED", "MINOR", "hearing", "minor"),
    ("DECISION_MADE", "MAJOR", "decided", "major"),
    ("APPEAL_FILED", "MAJOR", "appealed", "major"),
    ("CLOSED", "MINOR", "closed", "minor"),
    ("WITHDRAWN", "MINOR", "withdrawn", "minor"),
    ("QUERY_ISSUED", "MODERATE", "queried", "moderate"),  # e2_0042 widens ck_hr_cases_severity (ruling M1)
    ("QUERY_ISSUED", "BOGUS", None, None),
]


def applicant_id(i: int) -> UUID:
    return UUID(int=1000 + i)


def case_id(i: int) -> UUID:
    return UUID(int=3000 + i)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _seed_employee(engine, tenant: UUID) -> UUID:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix1"))
        db.commit()
        party = uuid4()
        db.add(Party(id=party, tenant_id=tenant, party_type=PartyType.person, display_name="Emp"))
        db.flush()
        db.add(PartyPerson(party_id=party, first_name="Ada", last_name="Emp"))
        db.flush()
        employee = Employee(tenant_id=tenant, party_id=party, employee_code="E1", date_of_joining=date(2025, 1, 1))
        db.add(employee)
        db.commit()
        return employee.id


def _create_source(c, schema: str, tenant: UUID, employee: UUID) -> None:
    c.exec_driver_sql(f"CREATE SCHEMA {schema}")
    c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
    c.exec_driver_sql(
        "CREATE TABLE job_applicant (applicant_id uuid, organization_id uuid, application_number text, "
        "job_opening_id uuid, first_name text, last_name text, email text, applied_on date, status text, "
        "notes text, verification_token text)"
    )
    c.exec_driver_sql(
        "CREATE TABLE interview (interview_id uuid, organization_id uuid, applicant_id uuid, round text, "
        "interview_type text, scheduled_from timestamptz, scheduled_to timestamptz, status text, strengths text)"
    )
    c.exec_driver_sql("CREATE TABLE interview_raw (LIKE interview)")
    c.exec_driver_sql(
        "CREATE TABLE job_offer (offer_id uuid, organization_id uuid, offer_number text, applicant_id uuid, "
        "job_opening_id uuid, offer_date date, valid_until date, base_salary numeric, currency_code text, status text)"
    )
    c.exec_driver_sql(
        "CREATE TABLE disciplinary_case (case_id uuid, organization_id uuid, case_number text, employee_id uuid, "
        "violation_type text, severity text, subject text, reported_date date, status text)"
    )
    c.exec_driver_sql(
        "CREATE TABLE case_response (response_id uuid, organization_id uuid, case_id uuid, response_text text, "
        "submitted_at timestamptz)"
    )
    for i, (status, _landed) in enumerate(APPLICANTS):
        c.execute(
            sa.text(
                "INSERT INTO job_applicant VALUES (:i, :t, :n, :o, 'Ada', 'Test', :e, '2026-01-05', :s, NULL, 'tok')"
            ),
            dict(i=applicant_id(i), t=tenant, n=f"APP-{i}", o=OPENING, e=f"a{i}@example.test", s=status),
        )
    # applicant 3 (INTERVIEW_SCHEDULED) has two interviews, so it gets rounds 1 and 2 by scheduled_from; applicant 4
    # has a NO_SHOW (round 1) and an IN_PROGRESS one (refused: v2 has no such state; it still takes round 2).
    interviews = [
        (1, 3, "TECHNICAL_ROUND_1", "2026-03-01", "COMPLETED"),
        (0, 3, "HR_ROUND", "2026-02-01", "COMPLETED"),
        (2, 4, "HR_ROUND", "2026-02-05", "NO_SHOW"),
        (3, 4, "HR_ROUND", "2026-02-06", "IN_PROGRESS"),
    ]
    for n, applicant, label, when, status in interviews:
        c.execute(
            sa.text(
                "INSERT INTO interview VALUES (:i, :t, :a, :r, 'panel', CAST(:w AS timestamptz), "
                "CAST(:w AS timestamptz) + interval '1 hour', :s, NULL)"
            ),
            dict(i=UUID(int=2000 + n), t=tenant, a=applicant_id(applicant), r=label, w=when, s=status),
        )
    for n, applicant, status in ((0, 5, "EXTENDED"), (1, 7, "CONVERTED"), (2, 5, "APPROVED")):
        c.execute(
            sa.text("INSERT INTO job_offer VALUES (:i, :t, :n, :a, :o, '2026-02-01', '2026-03-01', 100000, 'NGN', :s)"),
            dict(i=UUID(int=2500 + n), t=tenant, n=f"OFFER-{n}", a=applicant_id(applicant), o=OPENING, s=status),
        )
    for i, (status, severity, _s, _v) in enumerate(CASES):
        c.execute(
            sa.text(
                "INSERT INTO disciplinary_case VALUES (:i, :t, :n, :e, 'Lateness', :v, 'subject', '2026-02-01', :s)"
            ),
            dict(i=case_id(i), t=tenant, n=f"CASE-{i}", e=employee, v=severity, s=status),
        )
    for n, case in ((0, 2), (1, 9)):  # a response of a landed case, and one of the refused unknown-severity case
        c.execute(
            sa.text("INSERT INTO case_response VALUES (:i, :t, :c, 'my answer', '2026-02-02T10:00:00+00')"),
            dict(i=UUID(int=4000 + n), t=tenant, c=case_id(case)),
        )
    # a raw interview that bypasses the maps: its round is the v1 label text, which an integer column cannot take
    c.execute(
        sa.text(
            "INSERT INTO interview_raw VALUES (:i, :t, :a, 'HR_ROUND', 'panel', now(), now() + interval '1 hour', "
            "'scheduled', NULL)"
        ),
        dict(i=UUID(int=2900), t=tenant, a=applicant_id(0)),
    )


def _land(engine) -> dict:
    tenant = uuid4()
    schema = f"fix1_{uuid4().hex[:12]}"
    employee = _seed_employee(engine, tenant)
    wanted = ("hr_job_applicants", "hr_interviews", "hr_job_offers", "hr_disciplinary_cases", "hr_case_responses")
    pairings = [
        replace(p, source=f"{schema}.{p.source.rpartition('.')[2]}") for p in E2_PAIRINGS if p.destination in wanted
    ]
    raw = Pairing("hr_interviews", f"{schema}.interview_raw")
    columns = {f"{schema}.{name.rpartition('.')[2]}": cols for name, cols in LEGACY_COLUMNS.items()}
    columns[f"{schema}.interview_raw"] = LEGACY_COLUMNS["public.interview"]
    specs, _generated = build_specs([*pairings, raw], columns, DEST_TABLES)
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    ordered = sorted(specs[:-1], key=lambda s: wanted.index(s.destination_table))
    raw_spec = specs[-1]
    with engine.begin() as c:
        c.exec_driver_sql(
            "INSERT INTO hr_job_openings (id, tenant_id, code, title, number_of_positions, status) "
            "VALUES (%s, %s, 'JO1', 'Opening', 1, 'open')",
            (OPENING, tenant),
        )
        _create_source(c, schema, tenant, employee)
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, c)
            reports = {}
            for spec in ordered:
                reports[spec.destination_table] = execute_transform(
                    src, c, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": tenant}
                )
            raw_report = execute_transform(src, c, raw_spec, run_constants={"tenant_id": tenant})
            tid = dict(t=tenant)

            def rows(sql):
                return c.execute(sa.text(sql), tid).all()

            landed = {
                "applicants": dict(rows("SELECT id, status FROM hr_job_applicants WHERE tenant_id = :t")),
                "interviews": {
                    r[0]: (r[1], r[2]) for r in rows("SELECT id, status, round FROM hr_interviews WHERE tenant_id = :t")
                },
                "offers": dict(rows("SELECT id, status FROM hr_job_offers WHERE tenant_id = :t")),
                "cases": {
                    r[0]: (r[1], r[2])
                    for r in rows("SELECT id, status, severity FROM hr_disciplinary_cases WHERE tenant_id = :t")
                },
                "responses": {r[0] for r in rows("SELECT id FROM hr_case_responses WHERE tenant_id = :t")},
            }
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    return {"reports": reports, "raw_report": raw_report, "landed": landed}


@pytest.fixture(scope="module")
def landed_world(engine):
    return _land(engine)


def _reasons(report) -> dict[str, str]:
    return {e.source_key: e.reason for e in report.exceptions}


def test_applicants_land_through_the_real_status_check(landed_world) -> None:
    expected = {applicant_id(i): landed for i, (_status, landed) in enumerate(APPLICANTS) if landed is not None}
    assert landed_world["landed"]["applicants"] == expected
    report = landed_world["reports"]["hr_job_applicants"]
    assert report.read == len(APPLICANTS) and report.written == len(expected)
    refused = {str(applicant_id(i)) for i, (_s, landed) in enumerate(APPLICANTS) if landed is None}
    reasons = _reasons(report)
    assert set(reasons) == refused
    assert set(reasons.values()) == {"transform_queue:job_applicant_status_unmapped"}


def test_interviews_get_sequence_rounds_and_mapped_statuses(landed_world) -> None:
    landed = landed_world["landed"]["interviews"]
    assert landed == {
        UUID(int=2000): ("completed", 1),  # applicant 3, HR_ROUND, earlier
        UUID(int=2001): ("completed", 2),  # applicant 3, TECHNICAL_ROUND_1, later
        UUID(int=2002): ("no_show", 1),  # applicant 4
    }
    reasons = _reasons(landed_world["reports"]["hr_interviews"])
    assert reasons == {str(UUID(int=2003)): "transform_queue:interview_status_unmapped"}


def test_offers_land_with_mapped_statuses_and_approval_states_are_refused(landed_world) -> None:
    assert landed_world["landed"]["offers"] == {UUID(int=2500): "extended", UUID(int=2501): "accepted"}
    assert _reasons(landed_world["reports"]["hr_job_offers"]) == {
        str(UUID(int=2502)): "transform_queue:job_offer_status_unmapped"
    }


def test_cases_land_with_mapped_status_and_severity_moderate_lands_and_unknown_is_refused(landed_world) -> None:
    expected = {case_id(i): (s, v) for i, (_a, _b, s, v) in enumerate(CASES) if s is not None}
    assert landed_world["landed"]["cases"] == expected
    assert _reasons(landed_world["reports"]["hr_disciplinary_cases"]) == {
        str(case_id(9)): "transform_queue:disciplinary_case_severity_unmapped"
    }


def test_a_response_lands_with_its_case_and_the_refused_cases_response_is_named(landed_world) -> None:
    assert landed_world["landed"]["responses"] == {UUID(int=4000)}
    reasons = _reasons(landed_world["reports"]["hr_case_responses"])
    assert list(reasons) == [str(UUID(int=4001))]
    assert reasons[str(UUID(int=4001))].startswith("foreign key parent absent in destination hr_disciplinary_cases")


def test_a_bad_integer_never_appears_in_the_receipt_text(landed_world) -> None:
    report = landed_world["raw_report"]
    (exc,) = report.exceptions
    assert exc.reason.startswith("destination rejected row (")
    assert "SQLSTATE class 22" in exc.reason
    assert "HR_ROUND" not in exc.reason
    assert report.written == 0 and report.refused == 1


# --- the winner SQL on PostgreSQL types ----------------------------------------------------------------------------


def test_superseded_keys_on_a_postgres_enum_and_uuid_columns(engine) -> None:
    schema = f"fix1w_{uuid4().hex[:12]}"
    org, supplier = uuid4(), uuid4()
    ids = {name: uuid4() for name in ("paid", "draft", "posted", "void", "lone", "nullnum_a", "nullnum_b")}
    statuses = ("DRAFT", "SUBMITTED", "POSTED", "PAID", "VOID", "SOMETHING_ELSE")
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        labels = ", ".join(f"'{s}'" for s in statuses)
        c.exec_driver_sql(f"CREATE TYPE {schema}.inv_status AS ENUM ({labels})")
        c.exec_driver_sql(
            f"CREATE TABLE {schema}.inv (invoice_id uuid, organization_id uuid, supplier_id uuid, "
            f"supplier_invoice_number text, status {schema}.inv_status, created_at timestamptz)"
        )
        rows = [
            ("paid", "N1", "PAID", "2026-02-01"),
            ("draft", "N1", "DRAFT", "2026-01-01"),
            ("posted", "N1", "POSTED", "2026-01-15"),
            ("void", "N1", "VOID", "2026-01-01"),
            ("lone", "N2", "DRAFT", "2026-01-01"),
            ("nullnum_a", None, "DRAFT", "2026-01-01"),
            ("nullnum_b", None, "DRAFT", "2026-01-02"),
        ]
        for name, number, status, created in rows:
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.inv VALUES (:i, :o, :s, :n, CAST(:st AS {schema}.inv_status), "  # noqa: S608
                    "CAST(:c AS timestamptz))"
                ),
                dict(i=ids[name], o=org, s=supplier, n=number, st=status, c=created),
            )
    winner = UniqueWinner(
        constraint="uq_supplier_invoices_supplier_document",
        keys=("organization_id", "supplier_id", "supplier_invoice_number"),
        rank=("status", ("PAID", "POSTED", "SUBMITTED", "DRAFT", "VOID")),
        order=("created_at:asc", "invoice_id:asc"),
    )
    spec = build_spec(
        source_table=f"{schema}.inv",
        destination_table="inv_out",
        source_columns=(
            "invoice_id",
            "organization_id",
            "supplier_id",
            "supplier_invoice_number",
            "status",
            "created_at",
        ),
        destination_columns=(DestinationColumn("id", nullable=False, has_default=False),),
        renames={"id": "invoice_id"},
        unique_winner=winner,
    )
    try:
        with engine.connect() as src:
            check_rank_labels(src, spec)  # SOMETHING_ELSE is declared in the enum but unused: no refusal
            losers = superseded_keys(src, spec, "invoice_id")
            assert losers == {str(ids[n]) for n in ("draft", "posted", "void")}
            # a row of an unranked status in a real key group refuses the run, by count only
            src.execute(
                sa.text(
                    f"INSERT INTO {schema}.inv VALUES (:i, :o, :s, 'N1', 'SOMETHING_ELSE', now())"  # noqa: S608
                ),
                dict(i=uuid4(), o=org, s=supplier),
            )
            with pytest.raises(UniqueWinnerRefused) as err:
                check_rank_labels(src, spec)
            assert "SOMETHING_ELSE" not in str(err.value)
            src.rollback()
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_maintenance_statuses_are_accepted_by_the_real_check(engine) -> None:
    """The maintenance check constraint exists on the migrated schema and admits every mapped value."""

    from erp_v2.importer.status_maps import MAINTENANCE_MAPPED

    assert MaintenanceRecord.__tablename__ == "fleet_maintenance_records"
    with engine.connect() as c:
        definition = c.scalar(
            sa.text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_fleet_maintenance_status'")
        )
    assert definition is not None
    for value in MAINTENANCE_MAPPED.values():
        assert f"'{value}'" in definition
