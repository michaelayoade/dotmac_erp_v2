"""F6.5 acceptance cases on real PostgreSQL (hosted CI only, ERP_TEST_POSTGRES_URL) with the real billing lane.

Test-only fault injection (added here, not in product code): a DEFERRED constraint trigger on the ERP admissions table
that raises (a definite rollback) or terminates its own backend (a lost connection) AT COMMIT, for one partition of
one world only (its WHEN clause names that world's partition key). The 3-partition world stands in for the 20/2,565
scale: the gate is `gate_after=2`, the failing partition is the 3rd (the "20th" of the plan).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from dotmac_billing import get_opening_window, get_opening_window_seal, opening_lane
from dotmac_billing.errors import BillingRuleViolation
from sqlalchemy.orm import Session
from test_ar_opening_pg import (  # noqa: F401  (fixtures and helpers of the real-lane module)
    FENCE,
    NOW,
    _app_admin_provision_grants,
    _authority,
    _plan,
    _world,
)
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import ar_opening_pause as pause
from erp_v2.importer.ar_opening_cli import OperatorRefusal, admit_holds, apply_opening


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


TRIGGER_FN = "erp_test_fail_at_commit"
FAIL_FN = "RAISE EXCEPTION 'injected commit failure' USING ERRCODE = 'P0001';"
KILL_FN = "PERFORM pg_terminate_backend(pg_backend_pid());"


def _policy(budget=36000.0, **kw):
    return pause.BudgetPolicy(budget, 0, 34.0, gate_after=2, **kw)


def _apply(engine, w, plan, oid, tmp_path: Path, name: str, budget, prior=(), **extra):
    return apply_opening(
        engine,
        assembly=w.asm,
        authority=_authority(w, oid),
        plan=plan,
        approved_plan_sha256=plan["plan_sha256"],
        occurred_at=NOW,
        applied_by="tester",
        coupled_watermark=FENCE,
        dual_control=True,
        env={"ERP_AR_OPENING_APPLY": "1"},
        budget=budget,
        progress=pause.ProgressLog(tmp_path / f"{name}.progress"),
        prior_progress=tuple(prior),
        run_id=name,
        **extra,
    )


def _inject(engine, partition_key: str, body: str) -> None:
    with engine.begin() as c:
        c.exec_driver_sql(
            f"CREATE OR REPLACE FUNCTION public.{TRIGGER_FN}() RETURNS trigger LANGUAGE plpgsql "
            f"AS $$ BEGIN {body} RETURN NEW; END $$"
        )
        c.exec_driver_sql(
            "CREATE CONSTRAINT TRIGGER erp_test_fail_commit AFTER INSERT ON public.erp_ar_opening_admissions "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
            f"WHEN (NEW.source_account_key = '{partition_key}') EXECUTE FUNCTION public.{TRIGGER_FN}()"
        )


def _remove(engine) -> None:
    with engine.begin() as c:
        c.exec_driver_sql("DROP TRIGGER IF EXISTS erp_test_fail_commit ON public.erp_ar_opening_admissions")


def _db(engine, w, plan):
    """What the DATABASE says: admissions for (window, plan), the window, its seal, and the F7 check."""
    with Session(engine) as db, db.begin():
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(w.tenant)})
        window = get_opening_window(db, scope=w.scope)
        admitted = pause.count_admissions(db, w.tenant, pause.window_id_for(plan["plan_sha256"]), plan["plan_sha256"])
        sealed = get_opening_window_seal(db, scope=w.scope) is not None
        problems = pause.f7_problems(
            db,
            scope=w.scope,
            plan_sha256=plan["plan_sha256"],
            plan_accounts=sorted(plan["command_digests"]),
            manifest_fingerprint=plan["manifest_fingerprint"],
            plan_variances=plan["variances"],
            plan_command_digests=plan["command_digests"],
        )
    return window, admitted, sealed, problems


def test_acceptance_1_pg_a_commit_failure_on_the_last_partition_counts_only_the_committed_then_resumes_to_sealed(
    engine, tmp_path
):
    w = _world(engine)
    plan, oid = _plan(engine, w)
    last = w.asm.partitions()[-1].source_account_key
    _inject(engine, last, FAIL_FN)
    try:
        with pytest.raises(OperatorRefusal) as raised:
            _apply(engine, w, plan, oid, tmp_path, "r1", _policy())
    finally:
        _remove(engine)
    receipt = raised.value.receipt
    assert receipt["outcome"] == "refused" and receipt["sealed"] is False
    assert len(receipt["admitted"]) == 2 and receipt["in_flight"]["status"] == "rolled_back"
    assert receipt["in_flight"]["partition"] == last
    window, admitted, sealed, problems = _db(engine, w, plan)
    assert window is not None and admitted == 2 and sealed is False  # provisioned, UNSEALED, DB count = receipt count
    assert "window_unsealed" in problems and problems  # the F7 check refuses

    done = _apply(engine, w, plan, oid, tmp_path, "r2", _policy(), prior=[tmp_path / "r1.progress"])
    # H-0: the two committed partitions are verified against the live a17 admissions and SKIPPED, not replayed
    # (a rebuilt command is refused by Billing as a different request on the same key).
    assert done["outcome"] == "sealed" and done["skipped_admitted"] == 2 and len(done["admitted"]) == 1
    assert [p["reason"] for p in receipt["projections"]] == ["gate"]  # run 1 fired once, before the 3rd admission
    assert [p["reason"] for p in done["projections"]] == ["start", "pre_seal"]  # every run decides again at its start
    window, admitted, sealed, problems = _db(engine, w, plan)
    assert (
        admitted == 3 and sealed is True and problems == []
    )  # one-to-one plan / ERP / live Billing, digest recomputed


def test_acceptance_1_pg_variant_a_backend_lost_during_commit_is_uncertain_and_the_db_decides(engine, tmp_path):
    w = _world(engine)
    plan, oid = _plan(engine, w)
    last = w.asm.partitions()[-1].source_account_key
    _inject(engine, last, KILL_FN)
    try:
        with pytest.raises(OperatorRefusal) as raised:
            _apply(engine, w, plan, oid, tmp_path, "r1", _policy())
    finally:
        _remove(engine)
    receipt = raised.value.receipt
    assert receipt["outcome"] == "commit_uncertain" and receipt["in_flight"]["status"] == "unknown"
    assert len(receipt["admitted"]) == 2 and receipt["sealed"] is False  # the uncertain partition is NOT counted
    _window, admitted, sealed, problems = _db(engine, w, plan)
    assert admitted == 2 and sealed is False and problems  # the DB says: it did not commit
    again = _apply(engine, w, plan, oid, tmp_path, "r2", _policy(), prior=[tmp_path / "r1.progress"])
    assert again["outcome"] == "sealed" and _db(engine, w, plan)[1:] == (3, True, [])


def test_acceptance_2_pg_a_hold_is_sticky_across_a_restart_until_a_go_bound_override(engine, tmp_path):
    w = _world(engine)
    plan, oid = _plan(engine, w)
    held = _apply(engine, w, plan, oid, tmp_path, "r1", _policy(1.0))  # injected over-budget projection
    assert held["outcome"] == "budget_hold" and held["sealed"] is False and len(held["admitted"]) == 2
    _window, admitted, sealed, problems = _db(engine, w, plan)
    assert admitted == 2 and sealed is False and problems  # F7 refuses an unsealed window
    with pytest.raises(OperatorRefusal, match="budget_hold_recorded"):  # restart: refused, zero new admissions
        _apply(engine, w, plan, oid, tmp_path, "r2", _policy(), prior=[tmp_path / "r1.progress"])
    assert _db(engine, w, plan)[1] == 2
    go = _policy(override_approval_id="dotmac-debt-register v9")
    done = _apply(engine, w, plan, oid, tmp_path, "r3", go, prior=[tmp_path / "r1.progress"])
    assert done["outcome"] == "sealed" and done["override_approval_id"] == "dotmac-debt-register v9"
    assert _db(engine, w, plan)[1:] == (3, True, [])


def test_l5_pg_a_hold_seals_out_then_billing_a17_admits_it_post_seal_and_f7_waits(engine, tmp_path, monkeypatch):
    """Real a17: the partition whose import is refused as an operational hold is left out of the seal (typed reason on
    the sealed hold list), the seal takes the clean set, F7 waits, and billing's POST-SEAL hold admission resolves it.
    The import refusal is injected at the lane call (a real non-pristine account needs state this fixture lacks)."""

    w = _world(engine)
    plan, oid = _plan(engine, w, dual="off")  # hold admission needs no Approvals adapter only under dual_control off
    held = w.asm.partitions()[-1]
    real = opening_lane.import_opening_lane_partition

    def refusing(db, *, scope, command, authority):
        if command.partition.source_account_key == held.source_account_key:
            raise BillingRuleViolation("opening_target_not_pristine", "injected operational hold")
        return real(db, scope=scope, command=command, authority=authority)

    monkeypatch.setattr(opening_lane, "import_opening_lane_partition", refusing)
    log1 = tmp_path / "r1.progress"
    budget = pause.BudgetPolicy(36000.0, 1, 34.0, gate_after=2)
    common = {
        "assembly": w.asm,
        "authority": _authority(w, oid, "off"),
        "plan": plan,
        "approved_plan_sha256": plan["plan_sha256"],
        "occurred_at": NOW,
        "env": {"ERP_AR_OPENING_APPLY": "1"},
        "budget": budget,
    }
    sealed = apply_opening(
        engine,
        applied_by="tester",
        coupled_watermark=FENCE,
        dual_control=False,
        progress=pause.ProgressLog(log1),
        run_id="r1",
        **common,
    )
    assert sealed["outcome"] == "sealed_holds_pending" and [h["partition"] for h in sealed["held"]] == [
        held.source_account_key
    ]
    _window, admitted, is_sealed, problems = _db(engine, w, plan)
    assert admitted == 2 and is_sealed is True and problems == ["held_unresolved:1"]  # originals only; F7 waits

    disposition = {str(held.account_id): {"disposition_ref": "reviewed-1", "disposition_digest": "sha256:" + "ab" * 32}}
    hold_args = {**common, "dispositions": disposition, "maker_ref": "maker-1", "prior_progress": (log1,)}
    with pytest.raises(OperatorRefusal, match="writer_privileges_not_exact"):  # the closed writer set is NOT widened
        admit_holds(engine, progress=pause.ProgressLog(tmp_path / "h0.progress"), run_id="h0", **hold_args)
    # TEST-ONLY grant: the reviewed widening of the writer (opening_hold_admissions) is not part of this change.
    writer = "erp_billing_opening_writer"
    with engine.begin() as c:
        c.exec_driver_sql(f"GRANT SELECT, INSERT ON mod_billing.opening_hold_admissions TO {writer}")
    try:
        done = admit_holds(
            engine,
            progress=pause.ProgressLog(tmp_path / "h1.progress"),
            run_id="h1",
            **{**hold_args, "prior_progress": (log1, tmp_path / "h0.progress")},
        )
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"REVOKE SELECT, INSERT ON mod_billing.opening_hold_admissions FROM {writer}")
    assert done["outcome"] == "holds_resolved" and len(done["hold_admitted"]) == 1
    _window, admitted, is_sealed, problems = _db(engine, w, plan)
    assert admitted == 2 and is_sealed is True and problems == []  # still 2 originals; the hold is counted apart
    with Session(engine) as db, db.begin():
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(w.tenant)})
        state = pause.hold_state(db, scope=w.scope)
    assert state["listed"] == state["admitted"] == {str(held.account_id)}
