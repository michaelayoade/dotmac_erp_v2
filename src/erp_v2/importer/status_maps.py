"""Closed, total v1 -> v2 label maps (design c0-importer-fix, sections 1.1-1.3).

Pattern of ``legacy_quotes.classify``: every v1 enum label is either mapped or a named refusal, and NULL or an
unknown label is a named refusal, never a pass-through. The refusal reason is ``<table>_<column>_unmapped`` (the
executor renders it as ``transform_queue:<reason>``) and never carries the label itself.

A map is a plain dict the executor reads as an ``fk_rewrites`` map:

- ``label -> v2 value`` for a mapped label;
- ``label -> {"_refusal": reason}`` for a v1 label that is ruled out;
- ``None -> {"_refusal": reason}``: a NULL value is refused (the executor only consults the map for NULL when the map
  has this entry);
- ``"_unmapped" -> {"_refusal": reason}``: the answer for any label not listed.

The tables here are NOT the shared ``legacy_lowercase_status`` map: six columns use that one, and a new token added
there would leak into the others. Only the exact v1 upper-case labels are accepted.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Final

REFUSAL_KEY: Final = "_refusal"  # == executor.TRANSFORM_REFUSAL_KEY
UNMAPPED_KEY: Final = "_unmapped"  # == executor.TRANSFORM_UNMAPPED_KEY


def build_map(reason: str, mapped: Mapping[str, str], refused: Iterable[str] = ()) -> dict[Any, Any]:
    """Closed total map: ``mapped`` labels translate, ``refused`` labels and everything else are named refusals."""

    refusal = {REFUSAL_KEY: reason}
    result: dict[Any, Any] = {label: dict(refusal) for label in refused}
    overlap = set(result) & set(mapped)
    if overlap:
        raise ValueError(f"labels both mapped and refused: {sorted(overlap)}")
    result.update(mapped)
    result[None] = dict(refusal)
    result[UNMAPPED_KEY] = dict(refusal)
    return result


# --- recruitment (ruled: applicants, interviews and offers migrate) ---------------------------------------------

# v1 ApplicantStatus -> hr_job_applicants.status (ck_hr_applicants_status). OFFER_DECLINED -> withdrawn is what the v2
# respond_offer command does. SELECTED and OFFER_ACCEPTED are refused: v2 sets `hired` at acceptance and fills a slot,
# so either choice would state something v1 did not.
APPLICANT_MAPPED: Final[Mapping[str, str]] = {
    "NEW": "applied",
    "SCREENING": "screening",
    "SHORTLISTED": "screening",
    "INTERVIEW_SCHEDULED": "interview",
    "INTERVIEW_COMPLETED": "interview",
    "OFFER_EXTENDED": "offer",
    "OFFER_DECLINED": "withdrawn",
    "HIRED": "hired",
    "REJECTED": "rejected",
    "WITHDRAWN": "withdrawn",
}
APPLICANT_REFUSED: Final = ("SELECTED", "OFFER_ACCEPTED")

# v1 InterviewStatus -> hr_interviews.status (ck_hr_interviews_status). IN_PROGRESS has no v2 state.
INTERVIEW_MAPPED: Final[Mapping[str, str]] = {
    "SCHEDULED": "scheduled",
    "RESCHEDULED": "scheduled",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
    "NO_SHOW": "no_show",
}
INTERVIEW_REFUSED: Final = ("IN_PROGRESS",)

# v1 OfferStatus -> hr_job_offers.status (ck_hr_job_offers_status). The approval states have no v2 equivalent.
OFFER_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "EXTENDED": "extended",
    "DECLINED": "declined",
    "WITHDRAWN": "withdrawn",
    "EXPIRED": "expired",
    "ACCEPTED": "accepted",
    "CONVERTED": "accepted",
}
OFFER_REFUSED: Final = ("PENDING_APPROVAL", "APPROVED")

# --- disciplinary cases (section 1.2) ------------------------------------------------------------------------------

# Each target keeps the same onward moves as the v1 state (v1 discipline_service vs v2 hr/discipline.py).
CASE_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "reported",
    "QUERY_ISSUED": "queried",
    "RESPONSE_RECEIVED": "queried",
    "UNDER_INVESTIGATION": "queried",
    "HEARING_SCHEDULED": "hearing",
    "HEARING_COMPLETED": "hearing",
    "DECISION_MADE": "decided",
    "APPEAL_FILED": "appealed",
    "APPEAL_DECIDED": "appealed",
    "CLOSED": "closed",
    "WITHDRAWN": "withdrawn",
}

# CRITICAL is "Critical/gross misconduct" in v1's own comment. MODERATE has no v2 value until PR 3 widens
# ck_hr_cases_severity (decision M1); until then it is a named refusal, never mapped to minor or major.
CASE_SEVERITY_MAPPED: Final[Mapping[str, str]] = {
    "MINOR": "minor",
    "MAJOR": "major",
    "CRITICAL": "gross",
}
CASE_SEVERITY_REFUSED: Final = ("MODERATE",)

# --- procurement, fleet, attendance (section 1.3) -----------------------------------------------------------------

# v1 RequisitionStatus -> procurement_requisition_status. CONVERTED is refused: v2 `sourced` is not the same fact.
REQUISITION_STATUS_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "SUBMITTED": "submitted",
    "BUDGET_VERIFIED": "budget_verified",
    "APPROVED": "approved",
    "REJECTED": "rejected",
    "CANCELLED": "cancelled",
}
REQUISITION_STATUS_REFUSED: Final = ("CONVERTED",)

# v1 UrgencyLevel; purchase_requisitions.urgency is free text in v2 whose default is "normal".
REQUISITION_URGENCY_MAPPED: Final[Mapping[str, str]] = {
    "NORMAL": "normal",
    "URGENT": "urgent",
    "EMERGENCY": "emergency",
}

# v1 MaintenanceStatus -> ck_fleet_maintenance_status.
MAINTENANCE_MAPPED: Final[Mapping[str, str]] = {
    "SCHEDULED": "scheduled",
    "IN_PROGRESS": "in_progress",
    "COMPLETED": "completed",
    "CANCELLED": "cancelled",
}

# v1 AttendanceRequestStatus -> ck_hr_attendance_requests_status (v2 has no `pending`: it is `submitted`).
ATTENDANCE_REQUEST_MAPPED: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "PENDING": "submitted",
    "APPROVED": "approved",
    "REJECTED": "rejected",
}

# map name (as declared in a pairing's fk_rewrites) -> (refusal reason, mapped labels, ruled-out labels)
STATUS_MAP_SPECS: Final[Mapping[str, tuple[str, Mapping[str, str], tuple[str, ...]]]] = {
    "applicant_status_by_legacy": ("job_applicant_status_unmapped", APPLICANT_MAPPED, APPLICANT_REFUSED),
    "interview_status_by_legacy": ("interview_status_unmapped", INTERVIEW_MAPPED, INTERVIEW_REFUSED),
    "offer_status_by_legacy": ("job_offer_status_unmapped", OFFER_MAPPED, OFFER_REFUSED),
    "case_status_by_legacy": ("disciplinary_case_status_unmapped", CASE_STATUS_MAPPED, ()),
    "case_severity_by_legacy": (
        "disciplinary_case_severity_unmapped",
        CASE_SEVERITY_MAPPED,
        CASE_SEVERITY_REFUSED,
    ),
    "requisition_status_by_legacy": (
        "purchase_requisition_status_unmapped",
        REQUISITION_STATUS_MAPPED,
        REQUISITION_STATUS_REFUSED,
    ),
    "requisition_urgency_by_legacy": ("purchase_requisition_urgency_unmapped", REQUISITION_URGENCY_MAPPED, ()),
    "maintenance_status_by_legacy": ("maintenance_record_status_unmapped", MAINTENANCE_MAPPED, ()),
    "attendance_request_status_by_legacy": (
        "attendance_request_status_unmapped",
        ATTENDANCE_REQUEST_MAPPED,
        (),
    ),
}


def status_map(name: str) -> dict[Any, Any]:
    """The closed total map registered under ``name`` (a fresh dict per call)."""

    reason, mapped, refused = STATUS_MAP_SPECS[name]
    return build_map(reason, mapped, refused)


__all__ = [
    "REFUSAL_KEY",
    "STATUS_MAP_SPECS",
    "UNMAPPED_KEY",
    "build_map",
    "status_map",
]
