"""Orders, RFQs, quotations, evaluations, requisitions and disposals (design c0-status-words 4, 5, 6, B-2, B-4)."""

from __future__ import annotations

from datetime import date

import pytest
import sqlalchemy as sa

from erp_v2.importer import cli, disposals, draft_first, orders, status_maps
from erp_v2.importer.enrolment import MAP_BUILDERS, unbuilt_maps
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

REFUSAL = status_maps.REFUSAL_KEY


def _entry(name: str, label):
    closed = status_maps.status_map(name)
    return closed.get(label, closed[status_maps.UNMAPPED_KEY]) if label is not None else closed[None]


@pytest.mark.parametrize(
    ("name", "mapped"),
    [
        (
            "rfq_status_by_legacy",
            {
                "DRAFT": "draft",
                "PUBLISHED": "published",
                "CLOSED": "closed",
                "EVALUATED": "evaluated",
                "AWARDED": "awarded",
                "CANCELLED": "cancelled",
            },
        ),
        (
            "rfq_method_by_legacy",
            {"DIRECT": "direct", "SELECTIVE": "selective", "OPEN_COMPETITIVE": "open_competitive"},
        ),
        (
            "quotation_status_by_legacy",
            {
                "RECEIVED": "submitted",
                "UNDER_EVALUATION": "under_evaluation",
                "ACCEPTED": "selected",
                "REJECTED": "rejected",
            },
        ),
        ("evaluation_status_by_legacy", {"COMPLETED": "completed", "APPROVED": "approved"}),
        (
            "asset_disposal_method_by_legacy",
            {
                "SALE": "sale",
                "DONATION": "donation",
                "THEFT": "theft",
                "TRADE_IN": "trade_in",
                "TRANSFER": "transfer",
                "SCRAPPING": "scrap",
                "INSURANCE_CLAIM": "insurance",
            },
        ),
    ],
)
def test_the_closed_maps_of_design_5_and_6(name, mapped) -> None:
    for label, word in mapped.items():
        assert _entry(name, label) == word
    # an unknown, lower-case, padded or empty word, and NULL, are refused by name: nothing passes through
    reason = status_maps.STATUS_MAP_SPECS[name][0]
    for label in ("BIZARRE", "draft", " DRAFT", "", None, "Sale"):
        entry = _entry(name, label)
        assert isinstance(entry, dict) and entry[REFUSAL].endswith("_unmapped") and entry[REFUSAL] == reason


def test_an_unfinished_evaluation_has_its_own_name() -> None:
    for label in ("DRAFT", "IN_PROGRESS"):
        assert _entry("evaluation_status_by_legacy", label) == {REFUSAL: "evaluation_not_finished"}


def test_words_are_the_ones_v2_checks_accept() -> None:
    from dotmac_assets.contracts import DisposalMethod
    from dotmac_procurement.contracts import BidStatus, SourcingMethod, SourcingStatus

    assert set(status_maps.RFQ_STATUS_MAPPED.values()) == {m.value for m in SourcingStatus}
    assert set(status_maps.RFQ_METHOD_MAPPED.values()) == {m.value for m in SourcingMethod}
    assert set(status_maps.QUOTATION_STATUS_MAPPED.values()) <= {m.value for m in BidStatus}
    assert set(status_maps.DISPOSAL_METHOD_MAPPED.values()) == {m.value for m in DisposalMethod}


def _source() -> sa.Engine:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE purchase_requisition (requisition_id TEXT, status TEXT)"))
        for key, status in (
            ("r-draft", "DRAFT"),
            ("r-appr", "APPROVED"),
            ("r-conv", "CONVERTED"),
            ("r-odd", "odd"),
            ("r-sub", "SUBMITTED"),
            ("r-bud", "BUDGET_VERIFIED"),
        ):
            c.execute(sa.text("INSERT INTO purchase_requisition VALUES (:k, :s)"), {"k": key, "s": status})
        c.execute(sa.text("CREATE TABLE purchase_order (po_id TEXT, status TEXT)"))
        c.execute(
            sa.text("CREATE TABLE purchase_order_line (po_id TEXT, quantity_ordered TEXT, quantity_received TEXT)")
        )
    return src


def test_a_requisition_lands_draft_with_its_final_word_and_a_refusal_has_a_name() -> None:
    with _source().connect() as src:
        basis = draft_first.basis(src, draft_first.REQUISITIONS)
        landed = draft_first.landed(src, draft_first.REQUISITIONS)
        final = draft_first.final_statuses(src, draft_first.REQUISITIONS)
    assert basis["r-draft"] == {"status": "draft", "final": "draft"}
    assert basis["r-appr"] == {"status": "draft", "final": "approved"}
    assert basis["r-conv"] == {REFUSAL: "purchase_requisition_status_unmapped"}
    assert basis["r-odd"] == {REFUSAL: "purchase_requisition_status_unmapped"}
    # waiting for approval needs Starter's submit step (review M5): a name of its own, and its lines say not landed
    assert basis["r-sub"] == basis["r-bud"] == {REFUSAL: "requisition_submit_step_unavailable"}
    assert landed["r-sub"] == {REFUSAL: "requisition_not_landed"}
    assert landed["r-appr"] == "r-appr"
    assert landed["r-conv"] == {REFUSAL: "requisition_not_landed"}
    assert final == {"r-draft": "draft", "r-appr": "approved"}  # a refused document is never walked


@pytest.mark.parametrize(
    ("status", "lines", "expected"),
    [
        ("DRAFT", [], ("draft", None)),
        ("PENDING_APPROVAL", [], ("pending_approval", None)),
        ("APPROVED", [("5", "0")], ("approved", None)),
        ("CANCELLED", [], ("cancelled", None)),
        ("CLOSED", [("5", "2")], ("closed", None)),
        ("SUPERSEDED", [], (None, "order_superseded_no_v2_state")),
        ("BIZARRE", [], (None, "order_status_unknown")),
        ("draft", [], (None, "order_status_unknown")),
        (None, [], (None, "order_status_unknown")),
        ("RECEIVED", [("5", "5"), ("2", "2")], ("received", None)),
        ("RECEIVED", [("5", "5"), ("2", "1")], (None, "order_receipt_mismatch")),
        ("RECEIVED", [], (None, "order_receipt_mismatch")),
        ("PARTIALLY_RECEIVED", [("5", "2"), ("2", "0")], ("partially_received", None)),
        ("PARTIALLY_RECEIVED", [("5", "5")], (None, "order_receipt_mismatch")),  # everything in: that is RECEIVED
        ("PARTIALLY_RECEIVED", [("5", "0")], (None, "order_receipt_mismatch")),  # nothing in
        ("RECEIVED", [("5", "x")], (None, "order_line_quantity_invalid")),
    ],
)
def test_the_order_words_of_design_4_1(status, lines, expected) -> None:
    assert orders.decide(status, lines, outside_source=True, submit_step=True) == expected


def test_every_order_is_refused_by_name_until_the_outside_source_exists() -> None:
    assert orders.OUTSIDE_SOURCE_AVAILABLE is False
    for status in ("DRAFT", "PENDING_APPROVAL", "APPROVED", "CANCELLED", "CLOSED"):
        assert orders.decide(status, []) == (None, "order_outside_source_unavailable")
    # a word v2 cannot hold keeps its own name (the word is judged before the source)
    assert orders.decide("SUPERSEDED", []) == (None, "order_superseded_no_v2_state")
    assert orders.decide("BIZARRE", []) == (None, "order_status_unknown")
    with _source().connect() as src:
        src.execute(sa.text("INSERT INTO purchase_order VALUES ('o1', 'APPROVED'), ('o2', 'SUPERSEDED')"))
        basis = draft_first.basis(src, draft_first.ORDERS)
        landed = draft_first.landed(src, draft_first.ORDERS)
    assert basis == {
        "o1": {REFUSAL: "order_outside_source_unavailable"},
        "o2": {REFUSAL: "order_superseded_no_v2_state"},
    }
    assert landed == {"o1": {REFUSAL: "order_not_landed"}, "o2": {REFUSAL: "order_not_landed"}}


def test_the_source_switch_alone_never_lands_an_order_that_passed_submission(monkeypatch) -> None:
    """Review M6: the outside source alone must not land an order that passed submission by one direct update."""

    monkeypatch.setattr(orders, "OUTSIDE_SOURCE_AVAILABLE", True)
    assert orders.SUBMIT_STEP_AVAILABLE is False
    for status in ("PENDING_APPROVAL", "APPROVED", "CLOSED"):
        assert orders.decide(status, []) == (None, "order_submit_step_unavailable"), status
    assert orders.decide("RECEIVED", [("5", "5")]) == (None, "order_submit_step_unavailable")
    assert orders.decide("PARTIALLY_RECEIVED", [("5", "2")]) == (None, "order_submit_step_unavailable")
    assert orders.decide("DRAFT", []) == ("draft", None)
    assert orders.decide("CANCELLED", []) == ("cancelled", None)
    # a word v2 cannot hold, or lines that disagree, still keep their own names
    assert orders.decide("RECEIVED", [("5", "1")]) == (None, "order_receipt_mismatch")
    assert orders.decide("SUPERSEDED", []) == (None, "order_superseded_no_v2_state")


def test_with_both_switches_an_order_lands_draft_and_walks(monkeypatch) -> None:
    monkeypatch.setattr(orders, "OUTSIDE_SOURCE_AVAILABLE", True)
    monkeypatch.setattr(orders, "SUBMIT_STEP_AVAILABLE", True)
    with _source().connect() as src:
        src.execute(sa.text("INSERT INTO purchase_order VALUES ('o1', 'APPROVED'), ('o2', 'CLOSED')"))
        assert draft_first.final_statuses(src, draft_first.ORDERS) == {"o1": "approved", "o2": "closed"}
        assert draft_first.basis(src, draft_first.ORDERS)["o1"] == {"status": "draft", "final": "approved"}


def _disposal_source(rows) -> sa.Engine:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE asset_disposal (disposal_id TEXT, asset_id TEXT, disposal_date TEXT, "
                "approved_by_user_id TEXT, approved_at TEXT, disposal_reason TEXT, created_at TEXT)"
            )
        )
        for row in rows:
            c.execute(
                sa.text("INSERT INTO asset_disposal VALUES (:a, :b, :c, :d, :e, :f, :g)"),
                dict(zip("abcdefg", (*row, "2026-02-27T10:00:00") if len(row) == 6 else row, strict=True)),
            )
    return src


def test_a_disposal_with_no_request_date_is_refused_by_name() -> None:
    with _disposal_source([("d1", "a1", "2026-03-04", None, None, "worn out", None)]).connect() as src:
        assert disposals.basis(src) == {"d1": {REFUSAL: "disposal_request_date_missing"}}


def test_a_disposal_is_completed_only_when_v1_approved_it() -> None:
    rows = [
        ("d-done", "a1", "2026-03-04", "u1", "2026-03-03T10:00:00", "worn out"),
        ("d-req", "a2", "2026-03-04", None, None, "worn out"),
        ("d-half", "a3", "2026-03-04", "u1", None, "worn out"),
        ("d-half2", "a4", "2026-03-04", None, "2026-03-03T10:00:00", "worn out"),
        ("d-blank", "a5", "2026-03-04", None, None, "  "),
        ("d-none", "a6", "2026-03-04", None, None, None),
        ("d-dup1", "a7", "2026-03-04", None, None, "x"),
        ("d-dup2", "a7", "2026-03-05", None, None, "y"),
        ("d-one-open-one-done", "a8", "2026-03-04", None, None, "x"),
        ("d-done-too", "a8", "2026-03-05", "u1", "2026-03-04T10:00:00", "y"),
    ]
    with _disposal_source(rows).connect() as src:
        basis = disposals.basis(src)
    # the request was made on created_at (review M7), not on the day of disposal
    feb = date(2026, 2, 27)
    assert basis["d-done"] == {"status": "completed", "disposed_on": "2026-03-04", "requested_on": feb}
    assert basis["d-req"] == {"status": "requested", "disposed_on": None, "requested_on": feb}  # no date of disposal
    assert basis["d-half"] == {REFUSAL: "disposal_approval_incomplete"}
    assert basis["d-half2"] == {REFUSAL: "disposal_approval_incomplete"}
    assert basis["d-blank"] == {REFUSAL: "disposal_reason_missing"}
    assert basis["d-none"] == {REFUSAL: "disposal_reason_missing"}
    # two open requests for one asset: both refused (choosing one would be a guess)
    assert basis["d-dup1"] == basis["d-dup2"] == {REFUSAL: "disposal_open_request_duplicate"}
    # a completed disposal does not make a request a duplicate
    assert basis["d-one-open-one-done"] == {"status": "requested", "disposed_on": None, "requested_on": feb}
    assert basis["d-done-too"]["status"] == "completed"


LEGACY = {
    "public.purchase_requisition": (
        "requisition_id requisition_number requisition_date requester_id status urgency justification "
        "total_estimated_amount currency_code created_by_user_id"
    ).split(),
    "public.purchase_requisition_line": (
        "line_id requisition_id line_number description quantity uom estimated_unit_price estimated_amount"
    ).split(),
    "public.request_for_quotation": (
        "rfq_id rfq_number title rfq_date closing_date status procurement_method evaluation_criteria "
        "estimated_value currency_code created_by_user_id"
    ).split(),
    "public.rfq_invitation": "invitation_id rfq_id supplier_id invited_at".split(),
    "public.quotation_response": (
        "response_id rfq_id supplier_id response_number total_amount currency_code status received_at"
    ).split(),
    "public.bid_evaluation": (
        "evaluation_id rfq_id evaluation_date status recommended_response_id evaluated_by_user_id"
    ).split(),
    "public.purchase_order": (
        "po_id organization_id supplier_id po_number po_date currency_code subtotal tax_amount total_amount status "
        "terms_and_conditions created_by_user_id"
    ).split(),
    "public.purchase_order_line": (
        "line_id po_id line_number item_id description quantity_ordered quantity_received unit_price line_amount "
        "tax_amount"
    ).split(),
    "public.asset_disposal": (
        "disposal_id asset_id disposal_date disposal_type disposal_reason created_by_user_id approved_by_user_id "
        "approved_at"
    ).split(),
}


def _specs():
    pairings = tuple(p for p in ALL_WAVE_PAIRINGS if p.source in LEGACY)
    specs, _ = build_specs(pairings, LEGACY, cli._destination_tables())
    return {s.destination_table: s for s in specs}


def test_the_pairings_read_the_basis_maps_and_every_map_has_a_builder() -> None:
    by = _specs()
    for family in draft_first.FAMILIES.values():
        spec = by[family.destination]
        assert spec.lookups["status"] == (family.basis_map, "id", "status"), family.destination
        assert "status" not in spec.column_map
    assert by["mod_procurement.purchase_requisition_lines"].fk_rewrites == {"requisition_id": "requisition_landed"}
    assert by["mod_procurement.sourcing_invitations"].fk_rewrites == {"event_id": "rfq_landed"}
    assert by["mod_procurement.bid_submissions"].fk_rewrites == {"event_id": "rfq_landed"}
    assert by["mod_procurement.purchase_order_lines"].fk_rewrites == {"order_id": "order_landed"}
    assert by["mod_procurement.sourcing_events"].fk_rewrites == {"method": "rfq_method_by_legacy"}
    assert by["mod_procurement.bid_evaluations"].fk_rewrites["status"] == "evaluation_status_by_legacy"
    # the creator of an order is v1's own creator, not the import account
    assert by["mod_procurement.purchase_orders"].column_map["created_by_ref"] == "created_by_user_id"
    # a requisition's creator is v1's creator too, not the import account (review M8)
    assert by["mod_procurement.purchase_requisitions"].column_map["created_by_ref"] == "created_by_user_id"
    assert "created_by_ref" not in by["mod_procurement.purchase_requisitions"].run_supplied
    disposal = by["mod_assets.asset_disposals"]
    assert disposal.constants == {} and "disposed_on" not in disposal.column_map
    assert disposal.lookups == {
        "status": ("asset_disposal_basis", "id", "status"),
        "disposed_on": ("asset_disposal_basis", "id", "disposed_on"),
        "requested_on": ("asset_disposal_basis", "id", "requested_on"),
    }
    assert "requested_on" not in disposal.column_map
    assert disposal.fk_rewrites == {"method": "asset_disposal_method_by_legacy"}
    assert not unbuilt_maps(tuple(by.values()))
    assert {f.basis_map for f in draft_first.FAMILIES.values()} <= MAP_BUILDERS.keys()


def test_a_procurement_document_walks_one_step_from_draft() -> None:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE purchase_requisition (requisition_id TEXT, status TEXT)"))
        for key, status in (("r1", "DRAFT"), ("r2", "APPROVED"), ("r3", "CANCELLED"), ("r4", "CONVERTED")):
            c.execute(sa.text("INSERT INTO purchase_requisition VALUES (:k, :s)"), {"k": key, "s": status})
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_procurement"))
        c.execute(sa.text("CREATE TABLE mod_procurement.purchase_requisitions (id TEXT PRIMARY KEY, status TEXT)"))
        for key in ("r1", "r2", "r3"):
            c.execute(sa.text("INSERT INTO mod_procurement.purchase_requisitions VALUES (:k, 'draft')"), {"k": key})
    spec = build_spec(
        source_table="purchase_requisition",
        destination_table="mod_procurement.purchase_requisitions",
        source_columns=("requisition_id", "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=False, has_default=False),
        ),
        renames={"id": "requisition_id"},
        constants={"status": "draft"},
    )
    with src.connect() as s, dst.begin() as d:
        (outcome,) = run_transitions(s, d, (spec,))
    assert outcome.exceptions == []
    assert outcome.transitioned == {"approved": 1, "cancelled": 1}
    with dst.connect() as d:
        assert dict(d.execute(sa.text("SELECT id, status FROM mod_procurement.purchase_requisitions")).all()) == {
            "r1": "draft",
            "r2": "approved",
            "r3": "cancelled",
        }
