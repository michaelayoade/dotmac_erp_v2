"""Closed total v1 -> v2 label maps (importer-fix design PR 1, sections 1.1-1.3).

Every v1 enum label is mapped or a named refusal; NULL and unknown labels are refused; every mapped value is accepted
by the real v2 check constraint of the table it lands in."""

from __future__ import annotations

import re

import pytest
import sqlalchemy as sa

from erp_v2.importer import status_maps as sm
from erp_v2.importer.e2 import E2_PAIRINGS, FLEET_PAIRINGS
from erp_v2.importer.enrolment import MAP_BUILDERS, _legacy_lowercase_status
from erp_v2.importer.executor import TRANSFORM_REFUSAL_KEY, TRANSFORM_UNMAPPED_KEY, execute_transform
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

# Every label of the v1 enums (dotmac_erp app/models), as read for the design (2026-12-18).
V1_LABELS = {
    "applicant_status_by_legacy": {
        "NEW",
        "SCREENING",
        "SHORTLISTED",
        "INTERVIEW_SCHEDULED",
        "INTERVIEW_COMPLETED",
        "SELECTED",
        "OFFER_EXTENDED",
        "OFFER_ACCEPTED",
        "OFFER_DECLINED",
        "HIRED",
        "REJECTED",
        "WITHDRAWN",
    },
    "interview_status_by_legacy": {"SCHEDULED", "RESCHEDULED", "IN_PROGRESS", "COMPLETED", "CANCELLED", "NO_SHOW"},
    "offer_status_by_legacy": {
        "DRAFT",
        "PENDING_APPROVAL",
        "APPROVED",
        "EXTENDED",
        "ACCEPTED",
        "CONVERTED",
        "DECLINED",
        "WITHDRAWN",
        "EXPIRED",
    },
    "case_status_by_legacy": {
        "DRAFT",
        "QUERY_ISSUED",
        "RESPONSE_RECEIVED",
        "UNDER_INVESTIGATION",
        "HEARING_SCHEDULED",
        "HEARING_COMPLETED",
        "DECISION_MADE",
        "APPEAL_FILED",
        "APPEAL_DECIDED",
        "CLOSED",
        "WITHDRAWN",
    },
    "case_severity_by_legacy": {"MINOR", "MODERATE", "MAJOR", "CRITICAL"},
    "requisition_status_by_legacy": {
        "DRAFT",
        "SUBMITTED",
        "BUDGET_VERIFIED",
        "APPROVED",
        "CONVERTED",
        "REJECTED",
        "CANCELLED",
    },
    "requisition_urgency_by_legacy": {"NORMAL", "URGENT", "EMERGENCY"},
    "maintenance_status_by_legacy": {"SCHEDULED", "IN_PROGRESS", "COMPLETED", "CANCELLED"},
    "attendance_request_status_by_legacy": {"DRAFT", "PENDING", "APPROVED", "REJECTED"},
    "asset_state_by_legacy": {
        "NOT_IN_USE",
        "IN_USE",
        "IN_STORE",
        "FAULTY",
        "UNDER_REPAIR",
        "FULLY_DEPRECIATED",
        "RETIRED",
    },
    "asset_event_type_by_legacy": {
        "STATE_CHANGED",
        "LOCATION_CHANGED",
        "ASSIGNED",
        "RETURNED",
        "OWNERSHIP_TRANSFERRED",
        "OWNERSHIP_CHANGED",
    },
}


# closed maps whose answer is read through the per-document draft-first basis, not as a rewrite map of a pairing
DRAFT_FIRST_STATUS_MAPS = frozenset(
    {"requisition_status_by_legacy", "rfq_status_by_legacy", "quotation_status_by_legacy"}
)


def _labels(name: str) -> tuple[set[str], set[str]]:
    _reason, mapped, refused = sm.STATUS_MAP_SPECS[name]
    return set(mapped), set(refused)


def _check_values(table: sa.Table, column: str) -> set[str]:
    """The value set of the table's ``<column> IN (...)`` check constraint."""

    for constraint in table.constraints:
        text = str(getattr(constraint, "sqltext", ""))
        if text.startswith(f"{column} IN"):
            return {item.strip().strip("'") for item in re.search(r"IN \(([^)]*)\)", text).group(1).split(",")}
    raise AssertionError(f"no {column} IN (...) check on {table.name}")


@pytest.mark.parametrize("name", sorted(V1_LABELS))
def test_every_v1_label_is_mapped_or_a_named_refusal(name) -> None:
    mapped, refused = _labels(name)
    assert mapped | refused == V1_LABELS[name]
    assert not mapped & refused
    built = sm.status_map(name)
    reason = sm.STATUS_MAP_SPECS[name][0]
    for label in V1_LABELS[name]:
        entry = built[label]
        if label in mapped:
            assert entry == sm.STATUS_MAP_SPECS[name][1][label]
        elif name == "requisition_status_by_legacy" and label in sm.REQUISITION_SUBMIT_STEP_WORDS:
            assert entry == {sm.REFUSAL_KEY: sm.REQUISITION_SUBMIT_STEP}  # its own name (review M5)
        else:
            assert entry == {sm.REFUSAL_KEY: reason}
    # NULL and any unlisted label are refused by name, never passed through
    assert built[None] == {sm.REFUSAL_KEY: reason}
    assert built[sm.UNMAPPED_KEY] == {sm.REFUSAL_KEY: reason}
    assert reason.endswith("_unmapped")


def test_sentinels_match_the_executor() -> None:
    assert sm.REFUSAL_KEY == TRANSFORM_REFUSAL_KEY
    assert sm.UNMAPPED_KEY == TRANSFORM_UNMAPPED_KEY


def test_ruled_out_labels() -> None:
    assert _labels("applicant_status_by_legacy")[1] == {"SELECTED", "OFFER_ACCEPTED"}
    assert _labels("interview_status_by_legacy")[1] == {"IN_PROGRESS"}
    assert _labels("offer_status_by_legacy")[1] == {"PENDING_APPROVAL", "APPROVED"}
    # SUBMITTED and BUDGET_VERIFIED wait for approval: they need Starter's submit step (review M5)
    assert _labels("requisition_status_by_legacy")[1] == {"CONVERTED", "SUBMITTED", "BUDGET_VERIFIED"}
    # e2_0042 widens ck_hr_cases_severity (ruling M1): MODERATE is mapped, never rewritten to minor or major
    assert _labels("case_severity_by_legacy")[1] == set()
    assert sm.CASE_SEVERITY_MAPPED["MODERATE"] == "moderate"
    assert sm.CASE_SEVERITY_MAPPED["CRITICAL"] == "gross"


def test_ruled_values() -> None:
    applicant = sm.APPLICANT_MAPPED
    assert applicant["NEW"] == "applied" and applicant["SHORTLISTED"] == "screening"
    assert applicant["INTERVIEW_COMPLETED"] == "interview" and applicant["OFFER_DECLINED"] == "withdrawn"
    assert sm.OFFER_MAPPED["CONVERTED"] == "accepted" and sm.INTERVIEW_MAPPED["RESCHEDULED"] == "scheduled"
    assert sm.ATTENDANCE_REQUEST_MAPPED["PENDING"] == "submitted"
    case = sm.CASE_STATUS_MAPPED
    assert case["DRAFT"] == "reported"
    assert {case[s] for s in ("QUERY_ISSUED", "RESPONSE_RECEIVED", "UNDER_INVESTIGATION")} == {"queried"}
    assert {case[s] for s in ("HEARING_SCHEDULED", "HEARING_COMPLETED")} == {"hearing"}
    assert case["DECISION_MADE"] == "decided" and {case[s] for s in ("APPEAL_FILED", "APPEAL_DECIDED")} == {"appealed"}


def test_build_map_refuses_an_overlap() -> None:
    with pytest.raises(ValueError):
        sm.build_map("x_unmapped", {"A": "a"}, ("A",))


def test_mapped_values_pass_the_real_check_constraints() -> None:
    from dotmac_assets.models import Asset

    from erp_v2.fleet import MaintenanceRecord
    from erp_v2.hr.attendance import AttendanceRequest
    from erp_v2.hr.discipline import DisciplinaryCase
    from erp_v2.hr.recruitment import Interview, JobApplicant, JobOffer

    cases = (
        ("applicant_status_by_legacy", JobApplicant.__table__, "status"),
        ("interview_status_by_legacy", Interview.__table__, "status"),
        ("offer_status_by_legacy", JobOffer.__table__, "status"),
        ("case_status_by_legacy", DisciplinaryCase.__table__, "status"),
        ("case_severity_by_legacy", DisciplinaryCase.__table__, "severity"),
        ("maintenance_status_by_legacy", MaintenanceRecord.__table__, "status"),
        ("attendance_request_status_by_legacy", AttendanceRequest.__table__, "status"),
        ("asset_state_by_legacy", Asset.__table__, "state"),
        ("asset_event_state_by_legacy", Asset.__table__, "state"),
    )
    for name, table, column in cases:
        allowed = _check_values(table, column)
        landed = set(sm.STATUS_MAP_SPECS[name][1].values())
        assert landed <= allowed, (name, sorted(landed - allowed))


def test_requisition_values_are_starter_statuses() -> None:
    from dotmac_procurement.contracts import RequisitionStatus

    landed = set(sm.REQUISITION_STATUS_MAPPED.values())
    assert landed <= {member.value for member in RequisitionStatus}
    # v2 `sourced` is not the same fact as v1 CONVERTED
    assert "sourced" not in landed
    assert set(sm.REQUISITION_URGENCY_MAPPED.values()) == {"normal", "urgent", "emergency"}


def test_builders_are_registered_and_return_the_closed_maps() -> None:
    for name in sm.STATUS_MAP_SPECS:
        if name in DRAFT_FIRST_STATUS_MAPS:
            # read only through the draft-first basis of the document (importer/draft_first.py), never as a rewrite
            assert name not in MAP_BUILDERS
            continue
        assert MAP_BUILDERS[name](None, None) == sm.status_map(name)


def test_shared_lowercase_map_is_not_widened() -> None:
    # Six columns share it; a token added for one table would leak into the others.
    tokens = {k for k in _legacy_lowercase_status(None, None) if k.isupper()}
    assert tokens == {
        "DRAFT",
        "SUBMITTED",
        "APPROVED",
        "REJECTED",
        "CANCELLED",
        "IN_PROGRESS",
        "COMPLETED",
        "OPEN",
        "CLOSED",
        "MINOR",
        "MAJOR",
        "GROSS",
        "FINALIZED",
    }
    for pairing in (*E2_PAIRINGS, *FLEET_PAIRINGS, *ALL_WAVE_PAIRINGS):
        if pairing.destination in {
            "hr_job_applicants",
            "hr_interviews",
            "hr_job_offers",
            "hr_disciplinary_cases",
            "hr_attendance_requests",
            "fleet_maintenance_records",
            "mod_procurement.purchase_requisitions",
        }:
            assert "legacy_lowercase_status" not in pairing.fk_rewrites.values(), pairing.destination


def _pairing(destination: str):
    return next(p for p in (*E2_PAIRINGS, *FLEET_PAIRINGS, *ALL_WAVE_PAIRINGS) if p.destination == destination)


def test_pairings_declare_the_ruled_maps() -> None:
    assert _pairing("hr_job_applicants").fk_rewrites == {"status": "applicant_status_by_legacy"}
    interviews = _pairing("hr_interviews")
    assert interviews.fk_rewrites == {"status": "interview_status_by_legacy"}
    assert interviews.lookups == {"round": ("interview_round", "id", "round")}
    assert _pairing("hr_job_offers").fk_rewrites == {"status": "offer_status_by_legacy"}
    cases = _pairing("hr_disciplinary_cases")
    assert cases.fk_rewrites == {"status": "case_status_by_legacy", "severity": "case_severity_by_legacy"}
    assert _pairing("hr_attendance_requests").fk_rewrites == {"status": "attendance_request_status_by_legacy"}
    assert _pairing("fleet_maintenance_records").fk_rewrites == {
        "status": "maintenance_status_by_legacy",
        "maintenance_type": "maintenance_type_by_legacy",
    }
    requisitions = _pairing("mod_procurement.purchase_requisitions")
    assert requisitions.fk_rewrites == {"urgency": "requisition_urgency_by_legacy"}
    assert requisitions.lookups == {"status": ("requisition_basis", "id", "status")}  # draft first (design B-2)


def _land(labels, name="applicant_status_by_legacy"):
    """Run ``labels`` ({source key: v1 label or None}) through the executor with the named closed map."""

    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE app (applicant_id TEXT, status TEXT)"))
        for key, label in labels.items():
            c.execute(sa.text("INSERT INTO app VALUES (:k, :s)"), {"k": key, "s": label})
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE app_out (id TEXT, status TEXT NOT NULL)"))
    spec = build_spec(
        source_table="app",
        destination_table="app_out",
        source_columns=("applicant_id", "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=False, has_default=False),
        ),
        renames={"id": "applicant_id"},
        fk_rewrites={"status": name},
    )
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec, id_maps={name: sm.status_map(name)})
        landed = dict(d_.execute(sa.text("SELECT id, status FROM app_out")).all())
    return report, landed


def test_executor_lands_mapped_labels_and_refuses_the_rest_by_name() -> None:
    report, landed = _land(
        {"a": "NEW", "b": "SHORTLISTED", "c": "SELECTED", "d": "BOGUS", "e": None, "f": "new", "g": "OFFER_ACCEPTED"}
    )
    assert landed == {"a": "applied", "b": "screening"}
    reasons = {e.source_key: e.reason for e in report.exceptions}
    assert reasons == dict.fromkeys("cdefg", "transform_queue:job_applicant_status_unmapped")
    # the label never reaches the receipt
    assert all("BOGUS" not in e.reason and "SELECTED" not in e.reason for e in report.exceptions)
    assert report.read == 7 and report.written == 2 and report.refused == 5


def test_a_map_without_a_null_entry_keeps_the_existing_null_behaviour() -> None:
    # Pre-existing maps carry no None key: NULL still passes through to the database (which owns NOT NULL).
    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE t (t_id TEXT, status TEXT)"))
        c.execute(sa.text("INSERT INTO t VALUES ('k', NULL)"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE t_out (id TEXT, status TEXT)"))
    spec = build_spec(
        source_table="t",
        destination_table="t_out",
        source_columns=("t_id", "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=True, has_default=False),
        ),
        renames={"id": "t_id"},
        fk_rewrites={"status": "legacy_lowercase_status"},
    )
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec, id_maps={"legacy_lowercase_status": {"DRAFT": "draft"}})
        assert report.complete and report.written == 1
