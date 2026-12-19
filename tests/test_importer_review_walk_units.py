"""Review round (c0-pr-claims-orders-review M1, M2): the walk is proved, and the paid check reads raw v1 facts."""

from __future__ import annotations

import sqlalchemy as sa
from test_importer_claims_units import _source

from erp_v2.importer import census, claims, cli
from erp_v2.importer.executor import TransformReport
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.transitions import run_transitions


def _spec(source_table: str, destination: str, key: str):
    return build_spec(
        source_table=source_table,
        destination_table=destination,
        source_columns=(key, "status"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("status", nullable=False, has_default=False),
        ),
        renames={"id": key},
        constants={"status": "draft"},
    )


def _skip_update_trigger(schema: str, table: str, bad_id: str) -> str:
    """A trigger that skips one update without raising (the silent failure the review proved)."""

    name = table.split(".")[1]
    when = f"WHEN OLD.id = '{bad_id}'"
    return f"CREATE TRIGGER {schema}.skip_one BEFORE UPDATE ON {name} {when} BEGIN SELECT RAISE(IGNORE); END"


def test_a_requisition_whose_update_is_silently_skipped_is_named_walk_incomplete() -> None:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE purchase_requisition (requisition_id TEXT, status TEXT)"))
        for key in ("r1", "r2", "r3"):
            c.execute(sa.text("INSERT INTO purchase_requisition VALUES (:k, 'APPROVED')"), {"k": key})
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_procurement"))
        c.execute(sa.text("CREATE TABLE mod_procurement.purchase_requisitions (id TEXT PRIMARY KEY, status TEXT)"))
        for key in ("r1", "r2"):  # r3 is absent: refused by name at landing, never named twice
            c.execute(sa.text("INSERT INTO mod_procurement.purchase_requisitions VALUES (:k, 'draft')"), {"k": key})
        c.execute(sa.text(_skip_update_trigger("mod_procurement", "mod_procurement.purchase_requisitions", "r2")))
    spec = _spec("purchase_requisition", "mod_procurement.purchase_requisitions", "requisition_id")
    with src.connect() as s, dst.begin() as d:
        (outcome,) = run_transitions(s, d, (spec,))
    assert outcome.transitioned == {"approved": 1}
    assert [(e.source_key, e.reason) for e in outcome.exceptions] == [("r2", "walk_incomplete")]
    assert outcome.walk_incomplete == 1


def test_a_claim_whose_update_is_silently_skipped_is_named_walk_incomplete() -> None:
    src = _source()
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_expenses"))
        c.execute(sa.text("CREATE TABLE mod_expenses.expense_claims (id TEXT PRIMARY KEY, status TEXT)"))
        for key in ("c-draft", "c-owed", "c-can"):
            c.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES (:k, 'draft')"), {"k": key})
        c.execute(sa.text(_skip_update_trigger("mod_expenses", "mod_expenses.expense_claims", "c-can")))
    with src.connect() as s, dst.begin() as d:
        (outcome,) = run_transitions(s, d, (_spec("expense_claim", claims.CLAIM_TABLE, "claim_id"),))
    assert [(e.source_key, e.reason) for e in outcome.exceptions] == [("c-can", "walk_incomplete")]
    assert outcome.walk_incomplete == 1


def test_a_clean_walk_names_nothing_and_a_dry_run_is_not_checked() -> None:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE purchase_requisition (requisition_id TEXT, status TEXT)"))
        c.execute(sa.text("INSERT INTO purchase_requisition VALUES ('r1', 'APPROVED')"))
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_procurement"))
        c.execute(sa.text("CREATE TABLE mod_procurement.purchase_requisitions (id TEXT PRIMARY KEY, status TEXT)"))
        c.execute(sa.text("INSERT INTO mod_procurement.purchase_requisitions VALUES ('r1', 'draft')"))
    spec = _spec("purchase_requisition", "mod_procurement.purchase_requisitions", "requisition_id")
    with src.connect() as s, dst.begin() as d:
        (outcome,) = run_transitions(s, d, (spec,))
        (dry,) = run_transitions(s, d, (spec,), dry_run=True)
    assert outcome.exceptions == [] and outcome.walk_incomplete == 0
    assert dry.walk_incomplete is None
    assert cli._walk_incomplete([outcome]) == 0 and cli._walk_incomplete([dry]) is None
    assert cli._walk_incomplete([]) == 0


def _census(**kwargs):
    return census.build_table_census(
        apply=True,
        snapshot={"src.t": 1},
        reports=[TransformReport(source_table="src.t", destination_table="dst.t", read=1, written=1, source_total=1)],
        skipped=(),
        generated_destinations=(),
        destination_before={"dst.t": 0},
        destination_after={"dst.t": 1},
        named_tables={},
        landed_values={"checked": [], "unreadable": [], "unavailable": []},
        **kwargs,
    )


def test_the_census_is_never_proven_without_a_clean_walk_and_a_clean_paid_check() -> None:
    assert _census(paid_claims_payable=0, walk_incomplete=0)["proven"] is True
    for walk, paid in ((None, 0), (1, 0), (0, None), (0, 1)):
        section = _census(paid_claims_payable=paid, walk_incomplete=walk)
        assert section["proven"] is False, (walk, paid)
    assert _census()["proven"] is False  # nothing passed means nothing checked
    section = _census(paid_claims_payable=0, walk_incomplete=2)
    assert section["failures"]["walk_incomplete"] == 2


def test_the_paid_check_reads_the_raw_facts_not_the_decision(monkeypatch) -> None:
    src = _source()
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(sa.text("ATTACH ':memory:' AS mod_expenses"))
        c.execute(
            sa.text("CREATE TABLE mod_expenses.expense_claims (id TEXT PRIMARY KEY, status TEXT, tenant_id TEXT)")
        )
        for key in ("c-paid", "c-settled", "c-owed"):
            c.execute(sa.text("INSERT INTO mod_expenses.expense_claims VALUES (:k, 'approved', 't')"), {"k": key})
    # the day paid claims get a v2 word the refusal goes away: the check must still find them landed approved
    real = claims.decide
    monkeypatch.setattr(
        claims,
        "decide",
        lambda status, *a: claims.ClaimDecision("approved") if status == "PAID" else real(status, *a),
    )
    with src.connect() as s, dst.connect() as d:
        assert claims.paid_claims_in_payable_state(s, d, "t") == 2


def test_a_paid_check_that_cannot_run_is_none_not_zero() -> None:
    src = _source()
    dst = sa.create_engine("sqlite://")  # no claims table at all: the query fails
    spec = _spec("expense_claim", claims.CLAIM_TABLE, "claim_id")
    with src.connect() as s, dst.connect() as d:
        assert cli._paid_claims_payable(s, d, (spec,), "t") is None
        assert cli._paid_claims_payable(s, d, (), "t") == 0


def _amount_source(claims_rows, items) -> sa.Engine:
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE expense_claim (claim_id TEXT, status TEXT, source_system TEXT, net_payable_amount TEXT, "
                "amount_paid TEXT, balance_due TEXT, rejection_reason TEXT, approved_on TEXT, status_changed_at TEXT, "
                "total_claimed_amount NUMERIC, total_approved_amount NUMERIC)"
            )
        )
        c.execute(
            sa.text("CREATE TABLE expense_claim_item (claim_id TEXT, claimed_amount NUMERIC, approved_amount NUMERIC)")
        )
        c.execute(sa.text("CREATE TABLE expense_claim_approval_step (claim_id TEXT, submission_round INTEGER)"))
        c.execute(
            sa.text(
                "CREATE TABLE expense_claim_action (action_id TEXT, claim_id TEXT, action_type TEXT, status TEXT, "
                "created_at TEXT)"
            )
        )
        for row in claims_rows:
            c.execute(
                sa.text(
                    "INSERT INTO expense_claim (claim_id, status, source_system, total_claimed_amount, "
                    "total_approved_amount) VALUES (:a, 'DRAFT', 'local', :b, :c)"
                ),
                dict(zip("abc", row, strict=True)),
            )
        for item in items:
            c.execute(
                sa.text("INSERT INTO expense_claim_item VALUES (:a, :b, :c)"), dict(zip("abc", item, strict=True))
            )
    return src


def test_a_claim_with_an_amount_v2_refuses_is_refused_whole_with_its_children() -> None:
    src = _amount_source(
        [
            ("ok", 100, None),
            ("zero-total", 0, None),
            ("neg-approved", 100, -1),
            ("zero-line", 100, None),
            ("over-line", 100, None),
            ("neg-line-approved", 100, None),
            ("ok-line-approved", 100, 50),
        ],
        [
            ("ok", 100, None),
            ("zero-line", 0, None),
            ("over-line", 100, 150),
            ("neg-line-approved", 100, -5),
            ("ok-line-approved", 100, 100),
        ],
    )
    with src.connect() as conn:
        mapping, _ = claims.claim_status_basis(conn)
        landed = claims.claim_landed(conn)
    refused = {k: v["_refusal"] for k, v in mapping.items() if "_refusal" in v}
    assert refused == {
        "zero-total": "claim_amount_outside_limits",
        "neg-approved": "claim_amount_outside_limits",
        "zero-line": "claim_line_amount_outside_limits",
        "over-line": "claim_line_amount_outside_limits",
        "neg-line-approved": "claim_line_amount_outside_limits",
    }
    assert landed["ok"] == "ok" and landed["ok-line-approved"] == "ok-line-approved"
    for key in refused:
        assert landed[key] == {"_refusal": "claim_not_landed"}  # its lines, and through them its history


def test_a_second_decision_carries_the_date_of_the_second_not_the_first() -> None:
    src = _amount_source([], [])
    with src.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO expense_claim (claim_id, status, source_system, total_claimed_amount, status_changed_at) "
                "VALUES ('c1', 'REJECTED', 'local', 100, '2026-05-20T09:00:00')"
            )
        )
        c.execute(
            sa.text(
                "INSERT INTO expense_claim_action VALUES ('a1', 'c1', 'SUBMIT', 'COMPLETED', '2026-03-01T09:00:00')"
            )
        )
        c.execute(
            sa.text(
                "INSERT INTO expense_claim_action VALUES ('a2', 'c1', 'REJECT', 'COMPLETED', '2026-03-02T09:00:00')"
            )
        )
    with src.connect() as conn:
        steps = claims.claim_action_basis(conn)
    assert steps["a1"]["occurred_at"] == "2026-03-01T09:00:00"  # not the final word: the action row's own time
    assert steps["a2"]["occurred_at"].isoformat() == "2026-05-20T09:00:00+00:00"  # the rejection the claim ended on


def test_a_temporary_refusal_cannot_be_ruled_for_production() -> None:
    """Review S1: the refusals that wait for a Starter release hold for a rehearsal only."""

    import pytest
    from test_importer_rejection_gate import _document, _entry, _parse

    from erp_v2.importer import rejection_gate as gate

    for reason in (
        "claim_paid_state_unavailable",
        "claim_submit_step_needs_receipts",
        "order_outside_source_unavailable",
        "order_submit_step_unavailable",
        "requisition_submit_step_unavailable",
    ):
        code = f"transform_queue:{reason}"
        assert code in gate.REHEARSAL_ONLY_CODES
        with pytest.raises(gate.AllowListError, match="temporary refusal"):
            _parse(_document(_entry(code, column="*", rule="all_source_rows", keys=["a"], scope="production")))
        # even a rehearsal list may not claim it holds for production
        with pytest.raises(gate.AllowListError, match="temporary refusal"):
            _parse(
                _document(
                    _entry(code, column="*", rule="all_source_rows", keys=["a"], scope="production"),
                    purpose="rehearsal",
                )
            )
    # a rehearsal-scope entry for it is fine in a rehearsal list; a permanent refusal is unaffected
    ok = _parse(
        _document(
            _entry(
                "transform_queue:claim_paid_state_unavailable",
                column="*",
                rule="all_source_rows",
                keys=["a"],
                scope="rehearsal",
            ),
            purpose="rehearsal",
        )
    )
    assert ok.families[0].scope == "rehearsal"
