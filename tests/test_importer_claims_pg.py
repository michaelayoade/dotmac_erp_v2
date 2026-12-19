# ruff: noqa: S608
"""Claims on real PostgreSQL (hosted fixture; ERP_TEST_POSTGRES_URL): design c0-status-words 3, 7.1.

The real pairings land v1 claims, lines and history through the real schema, so v2's own triggers and constraints judge
them: every claim lands DRAFT with its lines (a claim that has left draft would refuse them), the status walk then
takes it to its final word through the moves the database allows, and a claim that does not land says so by name on
every row that hangs on it. The destination's own refusal of a row (a trigger) is named, never an uncaught error."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Party, PartyType, Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import claims, cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

CLAIMS = "mod_expenses.expense_claims"
LINES = "mod_expenses.expense_claim_lines"
EVENTS = "mod_expenses.expense_lifecycle_events"

COLUMNS = {
    "expense_claim": (
        "claim_id uuid, organization_id uuid, claim_number text, employee_id uuid, claim_date date, purpose text, "
        "total_claimed_amount numeric, total_approved_amount numeric, currency_code text, status text, "
        "source_system text, net_payable_amount numeric, amount_paid numeric, balance_due numeric, "
        "rejection_reason text, approved_on date, status_changed_at timestamptz, notes text, created_at timestamptz"
    ),
    "expense_claim_item": (
        "item_id uuid, organization_id uuid, claim_id uuid, expense_date date, category_id uuid, description text, "
        "claimed_amount numeric, approved_amount numeric, sequence int, created_at timestamptz"
    ),
    "expense_claim_action": (
        "action_id uuid, organization_id uuid, claim_id uuid, action_type text, status text, action_key text, "
        "created_at timestamptz"
    ),
    "expense_claim_approval_step": "claim_id uuid, submission_round int",
    "employee": "employee_id uuid, person_id uuid",
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _specs(schema: str):
    destinations = {CLAIMS: "expense_claim", LINES: "expense_claim_item", EVENTS: "expense_claim_action"}
    pairings = [
        replace(p, source=f"{schema}.{destinations[p.destination]}")
        for p in ALL_WAVE_PAIRINGS
        if p.destination in destinations and p.source == f"public.{destinations[p.destination]}"
    ]
    assert len(pairings) == 3
    legacy_columns = {
        f"{schema}.{table}": tuple(part.split()[0] for part in COLUMNS[table].split(", "))
        for table in ("expense_claim", "expense_claim_item", "expense_claim_action")
    }
    specs, _generated = build_specs(pairings, legacy_columns, cli._destination_tables())
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return {s.destination_table: s for s in specs}


def _setup(engine, schema: str):
    tenant, party, category = uuid4(), uuid4(), uuid4()
    employee = uuid4()
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-claims"))
        db.commit()
        db.add(Party(id=party, tenant_id=tenant, party_type=PartyType.person, display_name="Claimant"))
        db.commit()
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO mod_expenses.expense_categories (id, tenant_id, code, name, requires_receipt) "
                "VALUES (:i, :t, 'TRAVEL', 'Travel', false)"
            ),
            {"i": category, "t": tenant},
        )
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        for table, ddl in COLUMNS.items():
            c.exec_driver_sql(f"CREATE TABLE {schema}.{table} ({ddl})")
        c.execute(sa.text(f"INSERT INTO {schema}.employee VALUES (:e, :p)"), {"e": employee, "p": party})
    return tenant, employee, category


def _claim(engine, schema, tenant, employee, number, status, **kw):
    claim = uuid4()
    row = {
        "i": claim,
        "t": tenant,
        "n": number,
        "e": employee,
        "s": status,
        "origin": kw.get("origin", "local"),
        "net": kw.get("net"),
        "paid": kw.get("paid", 0),
        "bal": kw.get("bal"),
        "why": kw.get("why"),
        "on": kw.get("on"),
        "chg": kw.get("chg"),
        "approved": kw.get("approved"),
    }
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {schema}.expense_claim VALUES (:i, :t, :n, :e, '2026-02-03', 'Trip', 100, :approved, "
                "'NGN', :s, :origin, :net, :paid, :bal, :why, :on, :chg, NULL, '2026-02-03 08:00+00')"
            ),
            row,
        )
    return claim


def _line(engine, schema, tenant, claim, category, sequence, amount, approved=None):
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {schema}.expense_claim_item VALUES (:i, :t, :c, '2026-02-02', :cat, 'Fuel', :a, :ap, "
                ":s, '2026-02-03 08:00+00')"
            ),
            {"i": uuid4(), "t": tenant, "c": claim, "cat": category, "a": amount, "ap": approved, "s": sequence},
        )


def _action(engine, schema, tenant, claim, kind, status="COMPLETED"):
    action = uuid4()
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {schema}.expense_claim_action VALUES (:i, :t, :c, :k, :s, :key, '2026-02-04 09:00+00')"
            ),
            {"i": action, "t": tenant, "c": claim, "k": kind, "s": status, "key": f"k-{action}"},
        )
    return action


def test_claims_land_draft_walk_to_their_words_and_the_rest_are_named(engine) -> None:
    schema = f"claims_{uuid4().hex[:12]}"
    tenant, employee, category = _setup(engine, schema)
    c = lambda *a, **k: _claim(engine, schema, tenant, employee, *a, **k)  # noqa: E731
    draft = c("C-1", "DRAFT")
    owed = c("C-2", "APPROVED", net=100, bal=100, on="2026-03-04", approved=100)
    rejected = c("C-3", "REJECTED", why="no receipt", chg="2026-04-05 09:30+00")
    withdrawn = c("C-4", "APPROVAL_WITHDRAWN", net=50, bal=50, why="wrong amount", chg="2026-05-06 08:00+00")
    cancelled = c("C-5", "CANCELLED", chg="2026-06-07 12:00+00")
    expired = c("C-6", "EXPIRED", chg="2026-07-08 12:00+00")
    paid = c("C-7", "PAID", net=100, paid=100, bal=0)
    sub_draft = c("C-8", "DRAFT", origin="sub")
    settled = c("C-9", "APPROVED", net=100, paid=100, bal=0)
    no_net = c("C-10", "APPROVED")
    submitted = c("C-11", "SUBMITTED")
    odd = c("C-12", "BIZARRE")
    for claim in (
        draft,
        owed,
        rejected,
        withdrawn,
        cancelled,
        expired,
        paid,
        sub_draft,
        settled,
        no_net,
        submitted,
        odd,
    ):
        _line(engine, schema, tenant, claim, category, 0, 60)
        _line(engine, schema, tenant, claim, category, 1, 40)
    # the approved claim's lines carry v1's approved amounts, set while it was landing as a draft
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f"UPDATE {schema}.expense_claim_item SET approved_amount = claimed_amount WHERE claim_id = '{owed}'"
        )
    history = {
        "submit": _action(engine, schema, tenant, owed, "SUBMIT"),
        "approve": _action(engine, schema, tenant, owed, "APPROVE"),
        "post": _action(engine, schema, tenant, owed, "POST_GL"),
        "pay": _action(engine, schema, tenant, owed, "MARK_PAID"),
        "reject": _action(engine, schema, tenant, rejected, "REJECT"),
        "unfinished": _action(engine, schema, tenant, rejected, "SUBMIT", "STARTED"),
        "of_paid": _action(engine, schema, tenant, paid, "SUBMIT"),
    }
    specs = _specs(schema)
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {}
            for name in (CLAIMS, LINES, EVENTS):
                reports[name] = execute_transform(
                    src, dest, specs[name], id_maps=maps.for_spec(specs[name]), run_constants={"tenant_id": tenant}
                )
            by_key = {
                str(v): k
                for k, v in {
                    **{"claim": None},
                    "draft": draft,
                    "owed": owed,
                    "rejected": rejected,
                    "withdrawn": withdrawn,
                    "cancelled": cancelled,
                    "expired": expired,
                    "paid": paid,
                    "sub_draft": sub_draft,
                    "settled": settled,
                    "no_net": no_net,
                    "submitted": submitted,
                    "odd": odd,
                }.items()
                if v
            }
            refused = {by_key[e.source_key]: e.reason for e in reports[CLAIMS].exceptions}
            assert refused == {
                "paid": "transform_queue:claim_paid_state_unavailable",
                "sub_draft": "transform_queue:claim_sub_transport_draft",
                "settled": "transform_queue:claim_paid_state_unavailable",
                "no_net": "transform_queue:claim_net_payable_missing",
                "submitted": "transform_queue:claim_submit_step_needs_receipts",
                "odd": "transform_queue:claim_status_unknown",
            }
            assert (reports[CLAIMS].source_total, reports[CLAIMS].written, reports[CLAIMS].refused) == (12, 6, 6)
            # the lines of the claims that landed are in (2 each); each line of a refused claim says claim_not_landed
            assert reports[LINES].written == 12
            line_reasons = {e.reason for e in reports[LINES].exceptions}
            assert line_reasons == {"transform_queue:claim_not_landed"}
            assert reports[LINES].refused == 12
            # history: finished status steps land; the rest is named
            action_names = {str(v): k for k, v in history.items()}
            event_reasons = {action_names[e.source_key]: e.reason for e in reports[EVENTS].exceptions}
            assert event_reasons == {
                "post": "transform_queue:claim_action_not_status_change",
                "pay": "transform_queue:claim_paid_state_unavailable",
                "unfinished": "transform_queue:claim_action_not_finished",
                "of_paid": "transform_queue:claim_not_landed",
            }
            assert reports[EVENTS].written == 3
            # every claim is DRAFT until the walk
            assert set(
                dest.execute(
                    sa.text(f"SELECT DISTINCT status FROM {CLAIMS} WHERE tenant_id = :t"), {"t": tenant}
                ).scalars()
            ) == {"draft"}
            (outcome,) = run_transitions(src, dest, (specs[CLAIMS],))
        assert outcome.exceptions == []
        landed = {
            r["reference"]: r
            for r in dest.execute(
                sa.text(
                    f"SELECT reference, status, decision_reason, decided_at, cancelled_at, total_approved_amount "
                    f"FROM {CLAIMS} WHERE tenant_id = :t"
                ),
                {"t": tenant},
            ).mappings()
        }
        assert {k: v["status"] for k, v in landed.items()} == {
            "C-1": "draft",
            "C-2": "approved",
            "C-3": "rejected",
            "C-4": "approval_withdrawn",
            "C-5": "cancelled",
            "C-6": "cancelled",
        }
        assert landed["C-3"]["decision_reason"] == "no receipt"
        assert landed["C-3"]["decided_at"] == datetime(2026, 4, 5, 9, 30, tzinfo=UTC)
        assert landed["C-4"]["decision_reason"] == "wrong amount"
        assert landed["C-2"]["decided_at"] == datetime(2026, 3, 4, tzinfo=UTC)
        assert landed["C-5"]["cancelled_at"] == datetime(2026, 6, 7, 12, tzinfo=UTC)
        assert landed["C-6"]["cancelled_at"] == datetime(2026, 7, 8, 12, tzinfo=UTC)
        events = dest.execute(
            sa.text(f"SELECT to_status, actor_reference FROM {EVENTS} WHERE tenant_id = :t ORDER BY to_status"),
            {"t": tenant},
        ).all()
        assert events == [
            ("approved", "not recorded in v1"),
            ("rejected", "not recorded in v1"),
            ("submitted", "not recorded in v1"),
        ]
        # check after the import: no v1 paid claim in a payable state
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            assert claims.paid_claims_in_payable_state(src, dest, tenant.hex) == 0
            # a paid claim that DID reach `approved` (a run that wrote it) is counted
            dest.execute(
                sa.text(
                    f"INSERT INTO {CLAIMS} (id, tenant_id, reference, claimant_party_id, purpose, claim_date, "
                    "currency_code, total_claimed_amount, status) SELECT :i, :t, 'PAID-X', claimant_party_id, 'x', "
                    f"claim_date, 'NGN', 100, 'draft' FROM {CLAIMS} WHERE reference = 'C-1' AND tenant_id = :t"
                ),
                {"i": paid, "t": tenant},
            )
            for step in ("submitted", "approved"):
                dest.execute(sa.text(f"UPDATE {CLAIMS} SET status = :s WHERE id = :i"), {"s": step, "i": paid})
            assert claims.paid_claims_in_payable_state(src, dest, tenant.hex) == 1
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_a_line_added_after_a_claim_left_draft_is_refused_by_the_trigger_and_named(engine) -> None:
    """The reason claims land DRAFT: v2's own trigger refuses a new line once the claim has moved on. A destination
    refusal is a named row exception, not an uncaught error (B-3)."""

    schema = f"claims_{uuid4().hex[:12]}"
    tenant, employee, category = _setup(engine, schema)
    claim = _claim(engine, schema, tenant, employee, "C-1", "APPROVED", net=100, bal=100)
    _line(engine, schema, tenant, claim, category, 0, 100)
    specs = _specs(schema)
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            claim_report = execute_transform(
                src, dest, specs[CLAIMS], id_maps=maps.for_spec(specs[CLAIMS]), run_constants={"tenant_id": tenant}
            )
            run_transitions(src, dest, (specs[CLAIMS],))  # the claim is now approved
            assert claim_report.written == 1
            line_report = execute_transform(
                src, dest, specs[LINES], id_maps=maps.for_spec(specs[LINES]), run_constants={"tenant_id": tenant}
            )
        assert line_report.written == 0
        assert [e.reason for e in line_report.exceptions] == ["destination trigger refused row (SQLSTATE P0001)"]
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
