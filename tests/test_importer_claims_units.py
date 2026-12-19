"""Claims (design c0-status-words 3 and 7.1): the per-claim map, the history steps, the status walk, the pairings."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
import sqlalchemy as sa

from erp_v2.importer import claims, cli
from erp_v2.importer.enrolment import MAP_BUILDERS, unbuilt_maps
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

CLAIMS = "mod_expenses.expense_claims"
LINES = "mod_expenses.expense_claim_lines"
EVENTS = "mod_expenses.expense_lifecycle_events"

LEGACY = {
    "public.expense_claim": (
        "claim_id",
        "organization_id",
        "claim_number",
        "employee_id",
        "claim_date",
        "purpose",
        "total_claimed_amount",
        "total_approved_amount",
        "currency_code",
        "status",
        "source_system",
        "net_payable_amount",
        "amount_paid",
        "balance_due",
        "rejection_reason",
        "approved_on",
        "status_changed_at",
        "notes",
        "created_at",
    ),
    "public.expense_claim_item": (
        "item_id",
        "organization_id",
        "claim_id",
        "expense_date",
        "category_id",
        "description",
        "claimed_amount",
        "approved_amount",
        "sequence",
        "created_at",
    ),
    "public.expense_claim_action": (
        "action_id",
        "organization_id",
        "claim_id",
        "action_type",
        "status",
        "action_key",
        "created_at",
    ),
}

D = Decimal


@pytest.mark.parametrize(
    ("status", "origin", "net", "paid", "balance", "expected"),
    [
        ("DRAFT", "local", None, 0, None, claims.ClaimDecision("draft")),
        ("DRAFT", "sub", None, 0, None, claims.ClaimDecision(refusal="claim_sub_transport_draft")),
        ("SUBMITTED", "local", None, 0, None, claims.ClaimDecision(refusal="claim_submit_step_needs_receipts")),
        ("PENDING_APPROVAL", "local", None, 0, None, claims.ClaimDecision(refusal="claim_submit_step_needs_receipts")),
        ("APPROVED", "local", D(100), D(0), D(100), claims.ClaimDecision("approved")),
        ("APPROVED", "local", D(100), D(30), D(70), claims.ClaimDecision("approved")),
        ("APPROVED", "local", D(100), D(30), None, claims.ClaimDecision("approved")),  # owed worked out from net - paid
        (
            "APPROVED",
            "local",
            D(100),
            D(100),
            D(0),
            claims.ClaimDecision(refusal="claim_paid_state_unavailable", count="claim_approved_settled"),
        ),
        (
            "APPROVED",
            "local",
            D(100),
            D(120),
            D(-20),
            claims.ClaimDecision(refusal="claim_paid_state_unavailable", count="claim_approved_settled"),
        ),
        ("APPROVED", "local", None, D(0), None, claims.ClaimDecision(refusal="claim_net_payable_missing")),
        ("APPROVED", "local", "abc", D(0), None, claims.ClaimDecision(refusal="claim_amount_invalid")),
        ("PAID", "local", D(100), D(100), D(0), claims.ClaimDecision(refusal="claim_paid_state_unavailable")),
        ("REJECTED", "local", None, 0, None, claims.ClaimDecision("rejected")),
        ("CANCELLED", "local", None, 0, None, claims.ClaimDecision("cancelled")),
        ("APPROVAL_WITHDRAWN", "local", None, 0, None, claims.ClaimDecision("approval_withdrawn")),
        ("EXPIRED", "local", None, 0, None, claims.ClaimDecision("cancelled", count="claim_expired_as_cancelled")),
        ("BIZARRE", "local", None, 0, None, claims.ClaimDecision(refusal="claim_status_unknown")),
        (
            "approved",
            "local",
            D(1),
            D(0),
            D(1),
            claims.ClaimDecision(refusal="claim_status_unknown"),
        ),  # no case folding
        (" APPROVED", "local", D(1), D(0), D(1), claims.ClaimDecision(refusal="claim_status_unknown")),  # no trimming
        ("", "local", None, 0, None, claims.ClaimDecision(refusal="claim_status_unknown")),
        (None, "local", None, 0, None, claims.ClaimDecision(refusal="claim_status_unknown")),
    ],
)
def test_the_map_of_design_3_3(status, origin, net, paid, balance, expected) -> None:
    assert claims.decide(status, origin, net, paid, balance) == expected


def test_only_a_sub_draft_is_refused_for_its_origin() -> None:
    # origin never changes any other word
    for status in ("REJECTED", "CANCELLED", "APPROVAL_WITHDRAWN", "EXPIRED"):
        assert claims.decide(status, "sub", None, 0, None).refusal is None


def _source() -> sa.Engine:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE expense_claim (claim_id TEXT, status TEXT, source_system TEXT, net_payable_amount TEXT, "
                "amount_paid TEXT, balance_due TEXT, rejection_reason TEXT, approved_on TEXT, status_changed_at TEXT, "
                "total_claimed_amount NUMERIC DEFAULT 100, total_approved_amount NUMERIC)"
            )
        )
        c.execute(
            sa.text("CREATE TABLE expense_claim_item (claim_id TEXT, claimed_amount NUMERIC, approved_amount NUMERIC)")
        )
        c.execute(
            sa.text(
                "CREATE TABLE expense_claim_action (action_id TEXT, claim_id TEXT, action_type TEXT, status TEXT, "
                "created_at TEXT)"
            )
        )
        c.execute(sa.text("CREATE TABLE expense_claim_approval_step (claim_id TEXT, submission_round INTEGER)"))
        for claim, rnd in (("c-owed", 1), ("c-owed", 2), ("c-rej", 1), ("c-sub", 2)):
            c.execute(sa.text("INSERT INTO expense_claim_approval_step VALUES (:c, :r)"), {"c": claim, "r": rnd})
        rows = [
            ("c-draft", "DRAFT", "local", None, "0", None, None, None, None),
            ("c-subdraft", "DRAFT", "sub", None, "0", None, None, None, None),
            ("c-sub", "SUBMITTED", "local", None, "0", None, None, None, None),
            ("c-owed", "APPROVED", "local", "100", "0", "100", None, "2026-03-04", "2026-03-04T10:00:00"),
            ("c-settled", "APPROVED", "local", "100", "100", "0", None, "2026-03-04", None),
            ("c-nonet", "APPROVED", "local", None, "0", None, None, "2026-03-04", None),
            ("c-paid", "PAID", "local", "100", "100", "0", None, None, None),
            ("c-rej", "REJECTED", "local", None, "0", None, "no receipt", None, "2026-04-05T09:30:00"),
            (
                "c-wd",
                "APPROVAL_WITHDRAWN",
                "local",
                "50",
                "0",
                "50",
                "wrong amount",
                "2026-03-01",
                "2026-05-06 08:00:00",
            ),
            ("c-can", "CANCELLED", "local", None, "0", None, None, None, "2026-06-07T12:00:00"),
            ("c-exp", "EXPIRED", "local", None, "0", None, None, None, "2026-07-08T12:00:00"),
            ("c-odd", "BIZARRE", "local", None, "0", None, None, None, None),
        ]
        for row in rows:
            c.execute(
                sa.text(
                    "INSERT INTO expense_claim (claim_id, status, source_system, net_payable_amount, amount_paid, "
                    "balance_due, rejection_reason, approved_on, status_changed_at) "
                    "VALUES (:a,:b,:c,:d,:e,:f,:g,:h,:i)"
                ),
                dict(zip("abcdefghi", row, strict=True)),
            )
        actions = [
            ("a1", "c-owed", "SUBMIT", "COMPLETED", "2026-02-01T09:00:00"),
            ("a2", "c-owed", "APPROVE", "COMPLETED", "2026-02-02T09:00:00"),
            ("a3", "c-owed", "POST_GL", "COMPLETED", "2026-01-02T00:00:00"),
            ("a4", "c-owed", "LINK_ADVANCE", "COMPLETED", "2026-01-02T00:00:00"),
            ("a5", "c-owed", "CREATE_SUPPLIER_INVOICE", "COMPLETED", "2026-01-02T00:00:00"),
            ("a6", "c-owed", "MARK_PAID", "COMPLETED", "2026-01-02T00:00:00"),
            ("a7", "c-rej", "REJECT", "STARTED", "2026-01-02T00:00:00"),
            ("a8", "c-rej", "SUBMIT", "FAILED", "2026-01-02T00:00:00"),
            ("a9", "c-paid", "SUBMIT", "COMPLETED", "2026-01-02T00:00:00"),
            ("a10", "c-wd", "WITHDRAW_APPROVAL", "COMPLETED", "2026-04-01T08:00:00"),
            ("a11", "c-can", "CANCEL", "COMPLETED", "2026-06-07T11:00:00"),
            ("a12", "c-exp", "EXPIRE", "COMPLETED", "2026-01-01T00:00:00"),
            ("a13", "c-rej", "RESUBMIT", "COMPLETED", "2026-04-06T10:00:00"),
            ("a14", "c-rej", "TELEPORT", "COMPLETED", "2026-01-02T00:00:00"),
            ("a15", "c-gone", "SUBMIT", "COMPLETED", "2026-01-02T00:00:00"),
        ]
        for action in actions:
            c.execute(
                sa.text("INSERT INTO expense_claim_action VALUES (:a,:b,:c,:d,:e)"),
                dict(zip("abcde", action, strict=True)),
            )
    return src


def test_the_basis_lands_every_claim_draft_with_its_facts_and_names_every_refusal() -> None:
    with _source().connect() as src:
        mapping, counts = claims.claim_status_basis(src)
    refused = {k: v["_refusal"] for k, v in mapping.items() if "_refusal" in v}
    assert refused == {
        "c-subdraft": "claim_sub_transport_draft",
        "c-sub": "claim_submit_step_needs_receipts",
        "c-settled": "claim_paid_state_unavailable",
        "c-nonet": "claim_net_payable_missing",
        "c-paid": "claim_paid_state_unavailable",
        "c-odd": "claim_status_unknown",
    }
    landed = {k: v for k, v in mapping.items() if "_refusal" not in v}
    assert set(landed) == {"c-draft", "c-owed", "c-rej", "c-wd", "c-can", "c-exp"}
    assert {k: (v["status"], v["final"]) for k, v in landed.items()} == {
        "c-draft": ("draft", "draft"),
        "c-owed": ("draft", "approved"),
        "c-rej": ("draft", "rejected"),
        "c-wd": ("draft", "approval_withdrawn"),
        "c-can": ("draft", "cancelled"),
        "c-exp": ("draft", "cancelled"),
    }
    # the dropped facts: the reason of a rejection or a withdrawal, the decision date, the cancellation date
    assert landed["c-rej"]["decision_reason"] == "no receipt"
    assert landed["c-rej"]["decided_at"] == datetime(2026, 4, 5, 9, 30, tzinfo=UTC)
    assert landed["c-wd"]["decision_reason"] == "wrong amount"
    assert landed["c-wd"]["decided_at"] == datetime(2026, 5, 6, 8, 0, tzinfo=UTC)
    assert landed["c-owed"]["decided_at"] == datetime(2026, 3, 4, tzinfo=UTC)  # a date only: start of that day
    assert landed["c-owed"]["decision_reason"] is None and landed["c-owed"]["cancelled_at"] is None
    assert landed["c-can"]["cancelled_at"] == datetime(2026, 6, 7, 12, 0, tzinfo=UTC)
    assert landed["c-exp"]["cancelled_at"] == datetime(2026, 7, 8, 12, 0, tzinfo=UTC)
    assert landed["c-draft"]["decided_at"] is None and landed["c-draft"]["cancelled_at"] is None
    assert counts == {
        "claim_expired_as_cancelled": 1,
        "claim_approved_settled": 1,
        "claim_step_time_first_attempt": 1,  # c-owed was sent twice; c-sub is refused and not counted
    }


def test_an_expired_claim_refused_for_its_amount_is_not_counted_as_landed() -> None:
    engine = _source()
    with engine.begin() as src:
        src.execute(sa.text("UPDATE expense_claim SET total_claimed_amount = 0 WHERE claim_id = 'c-exp'"))
    with engine.connect() as src:
        mapping, counts = claims.claim_status_basis(src)
    assert mapping["c-exp"]["_refusal"] == "claim_amount_outside_limits"
    assert counts["claim_expired_as_cancelled"] == 0


def test_what_hangs_on_a_claim_is_refused_as_not_landed() -> None:
    with _source().connect() as src:
        landed = claims.claim_landed(src)
        actions = claims.claim_action_basis(src)
    assert landed["c-owed"] == "c-owed"
    for refused in ("c-subdraft", "c-sub", "c-settled", "c-nonet", "c-paid", "c-odd"):
        assert landed[refused] == {"_refusal": "claim_not_landed"}, refused
    assert actions == {
        "a1": {"to_status": "submitted", "occurred_at": "2026-02-01T09:00:00"},  # not the final word: created_at
        "a2": {"to_status": "approved", "occurred_at": datetime(2026, 3, 4, tzinfo=UTC)},  # the claim's decision date
        "a3": {"_refusal": "claim_action_not_status_change"},
        "a4": {"_refusal": "claim_action_not_status_change"},
        "a5": {"_refusal": "claim_action_not_status_change"},
        "a6": {"_refusal": "claim_paid_state_unavailable"},
        "a7": {"_refusal": "claim_action_not_finished"},
        "a8": {"_refusal": "claim_action_not_finished"},
        "a9": {"_refusal": "claim_not_landed"},  # the claim itself is refused (paid)
        "a10": {"to_status": "approval_withdrawn", "occurred_at": datetime(2026, 5, 6, 8, 0, tzinfo=UTC)},
        "a11": {"to_status": "cancelled", "occurred_at": "2026-06-07T11:00:00"},  # same day: created_at has the time
        "a12": {"to_status": "cancelled", "occurred_at": datetime(2026, 7, 8, 12, 0, tzinfo=UTC)},
        "a13": {"to_status": "draft", "occurred_at": "2026-04-06T10:00:00"},
        "a14": {"_refusal": "claim_action_unknown"},
        "a15": {"_refusal": "claim_not_landed"},  # no such claim
    }


def test_the_pairings_use_the_maps_and_leave_the_link_empty() -> None:
    pairings = tuple(p for p in ALL_WAVE_PAIRINGS if p.destination in (CLAIMS, LINES, EVENTS))
    specs, _ = build_specs(pairings, LEGACY, cli._destination_tables())
    by_dest = {s.destination_table: s for s in specs}
    claim = by_dest[CLAIMS]
    assert set(claim.lookups) == {"status", "decision_reason", "decided_at", "cancelled_at"}
    assert all(name == claims.STATUS_MAP and key == "id" for name, key, _f in claim.lookups.values())
    assert "status" not in claim.column_map and "request_id" not in claim.column_map
    assert claim.missing_required == ()
    assert by_dest[LINES].fk_rewrites == {"claim_id": claims.LANDED_MAP}
    assert by_dest[LINES].missing_required == ()
    events = by_dest[EVENTS]
    assert events.lookups == {
        "to_status": (claims.ACTION_MAP, "id", "to_status"),
        "occurred_at": (claims.ACTION_MAP, "id", "occurred_at"),
    }
    assert events.constants == {"actor_reference": "not recorded in v1"}
    assert events.missing_required == ()
    assert "request_id" not in events.column_map
    assert not unbuilt_maps(specs)
    assert {claims.STATUS_MAP, claims.LANDED_MAP, claims.ACTION_MAP} <= MAP_BUILDERS.keys()


def test_the_status_walk_follows_the_map_not_the_v1_word() -> None:
    src = _source()
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_expenses"))
        c.execute(sa.text("CREATE TABLE mod_expenses.expense_claims (id TEXT PRIMARY KEY, status TEXT)"))
        for key in ("c-draft", "c-owed", "c-rej", "c-wd", "c-can", "c-exp"):
            c.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES (:k, 'draft')"), {"k": key})
    spec = build_spec(
        source_table="expense_claim",
        destination_table=CLAIMS,
        source_columns=("claim_id", "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=False, has_default=False),
        ),
        renames={"id": "claim_id"},
        constants={"status": "draft"},
    )
    with src.connect() as s, dst.begin() as d:
        (outcome,) = run_transitions(s, d, (spec,))
    assert outcome.exceptions == []  # refused claims never landed: they are not walked, and not named twice
    assert outcome.transitioned == {
        "submitted": 3,
        "approved": 2,
        "rejected": 1,
        "approval_withdrawn": 1,
        "cancelled": 2,
    }
    with dst.connect() as d:
        states = dict(d.execute(sa.text("SELECT id, status FROM mod_expenses.expense_claims")).all())
    assert states == {
        "c-draft": "draft",
        "c-owed": "approved",
        "c-rej": "rejected",
        "c-wd": "approval_withdrawn",
        "c-can": "cancelled",
        "c-exp": "cancelled",
    }


def test_the_paid_claim_check_counts_a_settled_claim_in_a_payable_state() -> None:
    src = _source()
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_expenses"))
        c.execute(
            sa.text("CREATE TABLE mod_expenses.expense_claims (id TEXT PRIMARY KEY, status TEXT, tenant_id TEXT)")
        )
        c.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES ('c-owed', 'approved', 't')"))
    with src.connect() as s, dst.connect() as d:
        assert claims.paid_claims_in_payable_state(s, d, "t") == 0  # an owed claim is rightly payable
        d.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES ('c-paid', 'approved', 't')"))
        d.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES ('c-settled', 'approved', 't')"))
        d.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES ('c-other', 'approved', 't')"))
        assert claims.paid_claims_in_payable_state(s, d, "t") == 2  # paid, and approved with nothing left to pay
        assert claims.paid_claims_in_payable_state(s, d, "other-tenant") == 0
