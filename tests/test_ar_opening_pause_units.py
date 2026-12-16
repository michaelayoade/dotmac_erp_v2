"""F6.5 pause fixes without a database: budget gate, committed-only evidence, exit codes, progress log, reconcile.

The apply is driven through the same recorder harness as `test_ar_opening_apply_scope` (billing calls replaced, the
loop's sessions COMMIT on a clean exit and can fail AT the commit). Documentation-range values only. The real-PG
acceptance cases are in `test_ar_opening_pause_pg.py`.

Scale: the gate is N=20 NEW committed partitions as specified; the fake plans have 30 partitions.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
import sqlalchemy as sa
from dotmac_billing import opening_admission_population_digest, opening_lane
from dotmac_billing.errors import BillingConflict, BillingRuleViolation
from dotmac_billing.opening_window_contracts import OpeningWindowAdmissionV1
from dotmac_kernel.cache import TenantScope
from test_ar_opening_apply_scope import KillSwitch, Seams

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer import ar_opening_pause as pause

KEYS30 = tuple(f"p{i:02d}" for i in range(30))
WARM, COLD = 8.5, 30.0


class Orig(Exception):
    def __init__(self, sqlstate: str | None):
        super().__init__("db")
        self.sqlstate = sqlstate


def definite_rollback() -> BaseException:  # a deferred constraint raised at COMMIT: the DB reported it
    return sa.exc.IntegrityError("COMMIT", None, Orig("P0001"))


def lost_connection() -> BaseException:  # the backend was terminated during COMMIT: fate unknown
    return sa.exc.OperationalError("COMMIT", None, Orig("57P01"))


class Timed(Seams):
    """Every NEW import advances a fake clock: the first of a run is the cold start."""

    def __init__(self, monkeypatch, **kw):
        self.t = 0.0
        self.cold = True
        self.durations: dict[str, float] = {}  # partition key -> seconds, overriding the cold/warm default
        super().__init__(monkeypatch, keys=KEYS30, **kw)

    def clock(self) -> float:
        return self.t

    def _import(self, db, *, scope, command, authority):
        key = command.partition.source_account_key
        self.t += self.durations.get(key, COLD if self.cold else WARM)
        self.cold = False
        return super()._import(db, scope=scope, command=command, authority=authority)

    hold_seconds = 40.0  # one post-seal hold admission costs this much on the fake clock

    def _admit_hold(self, db, *, scope, command, authority):
        self.t += self.hold_seconds
        return super()._admit_hold(db, scope=scope, command=command, authority=authority)

    def run_holds(self, log: Path, *, budget, prior=(), run_id="h1", **extra):
        return self.admit(
            budget=budget,
            progress=pause.ProgressLog(log),
            prior_progress=tuple(prior),
            run_id=run_id,
            clock=self.clock,
            **extra,
        )

    def run(self, log: Path, *, budget, prior=(), run_id="r1", progress=None, **extra):
        self.cold = True
        return self.apply(
            budget=budget,
            progress=progress or pause.ProgressLog(log),
            prior_progress=tuple(prior),
            run_id=run_id,
            clock=self.clock,
            **extra,
        )

    def imports(self) -> list[str]:
        return [e for e in self.events if e.startswith("import:")]


def policy(budget=36000.0, **kw):
    if budget > pause.MAX_BUDGET_SECONDS:  # above the 10 h ruling only with a go-bound id (a test-fixture id here)
        kw.setdefault("override_approval_id", "test-fixture")
    return pause.BudgetPolicy(budget_seconds=budget, held_count=0, held_cost_seconds=34.0, **kw)


def small(budget, **kw):
    """A policy with the hard floors (780 s seal, 34 s held) and no held partitions."""
    return pause.BudgetPolicy(budget, 0, 34.0, **kw)


def lines(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def partitions_logged(path: Path) -> list[dict]:
    return [r for r in lines(path) if r.get("kind") == "partition"]


def decisions(path: Path) -> list[dict]:
    return [r for r in lines(path) if r.get("kind") == "decision"]


class DiesAfterCommit(pause.ProgressLog):
    """The process dies AFTER the partition committed and BEFORE its progress line (88 F-1)."""

    def __init__(self, path: Path, partition: str):
        super().__init__(path)
        self.partition = partition

    def append(self, entry):
        if entry.get("kind") == "partition" and entry["partition"] == self.partition:
            raise KillSwitch
        super().append(entry)


# --- the projection: the c0 checkpoint-03/04 worked numbers and the 88 corrections -----------------------------------


def _samples(cold, warm, n=20, run="r"):
    return [pause.Sample(run, f"a{i}", cold if i == 0 else warm, 1) for i in range(n)]


def test_projection_reproduces_the_checkpoint_03_pass_and_stop_cases() -> None:
    pol = pause.BudgetPolicy(budget_seconds=36000, held_count=100, held_cost_seconds=34)
    ok = pause.project(_samples(30, 8.5), remaining_units=2545, policy=pol)
    assert ok["total_seconds"] == pytest.approx(26004.0) and ok["over_budget"] is False
    stop = pause.project(_samples(45, 12.5), remaining_units=2545, policy=pol)
    assert stop["total_seconds"] == pytest.approx(36275.0) and stop["over_budget"] is True


def test_the_88_start_of_run_2_total_after_a_crash_at_20_has_no_replay_term() -> None:
    """88 worked example: 19 logged (d1 = 40, then 11.4), #20 committed but unlogged, run 2 not started yet. The
    committed partitions are SKIPPED on the resume, so the 228 s replay estimate of the 88 table is gone."""

    pol = pause.BudgetPolicy(budget_seconds=36000, held_count=100, held_cost_seconds=34)
    out = pause.project(
        _samples(40, 11.4, n=19, run="r1"), remaining_units=2545, policy=pol, current_run="r2", unlogged_units=1
    )
    assert out["measured_seconds"] == pytest.approx(245.2)
    assert out["unlogged_estimate_seconds"] == pytest.approx(11.4)  # bounded at the max steady rate
    assert out["future_cold_start_estimate_seconds"] == pytest.approx(40.0)
    assert out["total_seconds"] == pytest.approx(33717.6 - 228.0) and out["over_budget"] is False
    assert "future_replay_estimate_seconds" not in out


def test_a_run_that_has_paid_its_cold_start_adds_no_future_cold_start() -> None:
    out = pause.project(_samples(30, 8.5, n=20, run="r"), remaining_units=10, policy=small(1e9 / 1e6), current_run="r")
    assert out["future_cold_start_estimate_seconds"] == 0.0


def test_below_ten_steady_samples_the_rate_is_the_max_observed_not_the_median() -> None:
    pol = policy(1e9)
    rows = [pause.Sample("r", "a0", 30, 1)] + [
        pause.Sample("r", f"a{i}", w, 1) for i, w in ((1, 8.0), (2, 9.0), (3, 20.0))
    ]
    out = pause.project(rows, remaining_units=10, policy=pol)
    assert out["rate_basis"] == "max_observed" and out["steady_seconds_per_unit"] == 20.0
    many = _samples(30, 8.5, n=12)
    assert pause.project(many, remaining_units=10, policy=pol)["rate_basis"] == "median"


def test_f6_setup_is_reported_separately_with_both_budget_outcomes() -> None:
    pol = pause.BudgetPolicy(budget_seconds=1100, held_count=0, held_cost_seconds=34.0)
    out = pause.project(_samples(30, 8.5, n=20), remaining_units=10, policy=pol, setup_seconds=[100.0])
    assert out["setup_seconds"] == 100.0
    assert out["total_seconds_excluding_setup"] == pytest.approx(191.5 + 85 + 780)
    assert out["total_seconds_including_setup"] == pytest.approx(out["total_seconds_excluding_setup"] + 100)
    assert out["over_budget_excluding_setup"] is False and out["over_budget_including_setup"] is True
    # ruling F-6: setup COUNTS toward the budget; it is the only behaviour, not a setting
    assert out["over_budget"] is True and out["over_budget"] == out["over_budget_including_setup"]
    assert not hasattr(pause, "SETUP_COUNTS_AGAINST_BUDGET")
    assert "held_seconds" in out["estimates"]  # the 34 s held cost is reported as an ESTIMATE


def test_projection_scales_by_work_units_not_partition_count() -> None:
    pol = policy(1e9)
    rows = [pause.Sample("r", "a0", 10, 1)] + [pause.Sample("r", f"a{i}", 8.0, 4) for i in range(1, 6)]
    out = pause.project(rows, remaining_units=100, policy=pol)
    assert out["steady_seconds_per_unit"] == pytest.approx(2.0) and out["remaining_seconds"] == pytest.approx(200.0)


def test_no_timing_at_all_cannot_project() -> None:
    with pytest.raises(ValueError, match="no_new_partition_timing"):
        pause.project([], remaining_units=1, policy=policy())


@pytest.mark.parametrize(
    "kw",
    [
        {"budget_seconds": 0},
        {"budget_seconds": float("nan")},
        {"budget_seconds": float("inf")},
        {"budget_seconds": True},
        {"budget_seconds": 36000.5},  # above the 10 h ruling with no go-bound override approval
        {"held_cost_seconds": -1},
        {"held_cost_seconds": 33.9},  # hard floor: the CI upper bound until measured on the host
        {"held_count": -1},
        {"held_count": 1.5},
        {"seal_floor_seconds": -1},
        {"seal_floor_seconds": 779.0},  # hard floor: the #1234 full-size seal estimate
    ],
)
def test_the_typed_budget_inputs_are_validated_and_the_floors_cannot_be_lowered(kw) -> None:
    base = {"budget_seconds": 1000.0, "held_count": 0, "held_cost_seconds": 34.0}
    if kw == {"budget_seconds": 36000.5}:
        with pytest.raises(ValueError, match="needs_override"):
            pause.BudgetPolicy(**{**base, **kw})
        # the same value WITH the go-bound override id is the only way above the ruling
        assert pause.BudgetPolicy(**{**base, **kw, "override_approval_id": "dotmac-debt-register v1"})
        return
    with pytest.raises(ValueError):
        pause.BudgetPolicy(**{**base, **kw})
    with pytest.raises(ValueError):  # an override id never lowers a floor or repairs an invalid input
        pause.BudgetPolicy(**{**base, **kw, "override_approval_id": "dotmac-debt-register v1"})


def test_commit_failures_are_classified_rolled_back_only_when_the_database_said_so() -> None:
    assert pause.commit_status(definite_rollback()) == "rolled_back"
    assert pause.commit_status(sa.exc.OperationalError("c", None, Orig("40001"))) == "rolled_back"
    assert pause.commit_status(lost_connection()) == "unknown"
    assert pause.commit_status(sa.exc.OperationalError("c", None, Orig("08006"))) == "unknown"
    assert pause.commit_status(sa.exc.OperationalError("c", None, Orig(None))) == "unknown"
    assert pause.commit_status(sa.exc.OperationalError("c", None, Orig("23505"), connection_invalidated=True)) == (
        "unknown"
    )
    assert pause.commit_status(RuntimeError("anything else at the commit")) == "unknown"


# --- the in-process gate ------------------------------------------------------------------------------------------


def test_inside_the_budget_the_run_continues_in_one_process_and_records_each_decision(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    log = tmp_path / "r1.progress"
    receipt = s.run(log, budget=policy(36000))
    assert receipt["outcome"] == "sealed" and receipt["sealed"] is True and s.seals == 1
    assert [p["reason"] for p in receipt["projections"]] == ["gate", "pre_seal"]
    assert receipt["projections"][0]["committed_total"] == 20  # fired ONCE, before the 21st admission
    assert [d["outcome"] for d in decisions(log)] == ["continue", "continue"]  # durable, fsync'd lines
    assert s.scope.entered == 1  # no exit, no resume, no second cold start
    assert receipt["budget"]["budget_seconds"] == 36000 and receipt["budget"]["held_cost_seconds"] == 34.0
    assert receipt["budget"]["seal_floor_seconds"] == 780.0 and receipt["budget"]["held_count"] == 0
    assert receipt["budget"]["budget_sha256"] == policy(36000).sha256()
    assert receipt["skipped_admitted"] == 0


def test_over_budget_at_the_gate_pauses_unsealed_with_the_projection_and_a_progress_line_per_commit(
    monkeypatch, tmp_path
):
    s = Timed(monkeypatch)
    log = tmp_path / "r1.progress"
    receipt = s.run(log, budget=policy(500.0))  # 191.5 measured + 85 remaining + 780 seal floor > 500
    assert receipt["outcome"] == "budget_hold" and receipt["sealed"] is False
    assert "seal" not in s.events and s.seals == 0 and s.scope.exits == [None]  # scope closed cleanly, no seal
    assert len(receipt["admitted"]) == 20 and len(s.committed) == 20 and receipt["in_flight"] is None
    assert receipt["hold"]["committed_total"] == 20 and receipt["hold"]["budget_seconds"] == 500.0
    # the run has already paid its cold start (T-1): no future cold start in the total
    assert receipt["hold"]["projected_seconds"] == pytest.approx(191.5 + 10 * WARM + 780.0)
    rows = partitions_logged(log)
    assert len(rows) == 20 and all("replayed" not in r for r in rows)
    assert rows[0]["duration_seconds"] == COLD and rows[1]["duration_seconds"] == WARM
    assert {"partition", "account_id", "receipt_id", "start_monotonic", "end_monotonic", "units", "run"} <= set(rows[0])
    assert [d["outcome"] for d in decisions(log)] == ["budget_hold"]


def test_f1_crash_after_commit_20_before_its_log_line_is_decided_before_any_new_admission(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    log1 = tmp_path / "r1.progress"
    with pytest.raises(KillSwitch):
        s.run(log1, budget=policy(36000), progress=DiesAfterCommit(log1, "p19"))
    assert len(s.committed) == 20 and len(partitions_logged(log1)) == 19  # DB = 20, log = 19, no decision recorded
    assert decisions(log1) == []

    imports_before = len(s.imports())
    tight = s.run(tmp_path / "r2.progress", budget=policy(500.0), prior=[log1], run_id="r2")
    assert tight["outcome"] == "budget_hold" and tight["start_count"] == 20  # rebuilt from the DB by window + plan
    assert tight["projections"][0]["reason"] == "start" and tight["projections"][0]["unlogged_estimate_seconds"] > 0
    assert len(s.imports()) == imports_before and tight["admitted"] == [] and len(s.committed) == 20  # ZERO new


def test_the_same_crash_with_a_normal_budget_decides_at_the_start_skips_and_seals(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    log1 = tmp_path / "r1.progress"
    with pytest.raises(KillSwitch):
        s.run(log1, budget=policy(36000), progress=DiesAfterCommit(log1, "p19"))
    done = s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[log1], run_id="r2")
    assert done["outcome"] == "sealed" and [p["reason"] for p in done["projections"]] == ["start", "pre_seal"]
    assert done["skipped_admitted"] == 20 and [a["partition"] for a in done["admitted"]] == list(KEYS30[20:])
    assert len(s.committed) == 30 and len(set(s.applied)) == 30


def test_h2_a_stale_continue_is_never_trusted_every_run_decides_again_at_its_start(monkeypatch, tmp_path):
    s = Timed(monkeypatch, fail_on="p24")
    s.durations = {k: 400.0 for k in KEYS30}  # slow, but inside the budget at run 1's gate: a `continue`
    log1 = tmp_path / "r1.progress"
    with pytest.raises(cli.OperatorRefusal):
        s.run(log1, budget=policy(36000))
    assert [d["outcome"] for d in decisions(log1)] == ["continue"]
    s.fail_on = None
    imports_before = len(s.imports())
    # a tighter go: the SAME evidence no longer fits, and the earlier `continue` must not carry the resume past it
    held = s.run(tmp_path / "r2.progress", budget=small(12000.0), prior=[log1], run_id="r2")
    assert held["outcome"] == "budget_hold" and held["projections"][0]["reason"] == "start"
    assert held["admitted"] == [] and len(s.imports()) == imports_before  # decided BEFORE any new admission


def test_f2_a_recorded_hold_makes_a_same_plan_restart_refuse_before_any_write(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    log1 = tmp_path / "r1.progress"
    assert s.run(log1, budget=policy(500.0))["outcome"] == "budget_hold"
    events_before, committed_before = list(s.events), dict(s.committed)
    with pytest.raises(cli.OperatorRefusal, match="budget_hold_recorded") as raised:
        s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[log1], run_id="r2")  # a raised budget is no key
    assert raised.value.receipt["outcome"] == "refused" and raised.value.receipt["admitted"] == []
    assert s.events == events_before and s.committed == committed_before  # no provision, no import, no scope entry


def test_f2_only_a_go_bound_override_releases_a_hold_it_is_bound_into_the_receipt_and_is_one_shot(
    monkeypatch, tmp_path
):
    s = Timed(monkeypatch)
    log1, log2, log3 = (tmp_path / f"r{i}.progress" for i in (1, 2, 3))
    s.run(log1, budget=policy(500.0))
    go = policy(36000, override_approval_id="dotmac-debt-register v9")
    released = s.run(log2, budget=go, prior=[log1], run_id="r2")
    assert released["outcome"] == "sealed" and released["override_approval_id"] == "dotmac-debt-register v9"
    kinds = [(d["outcome"], d.get("approval_id")) for d in decisions(log2)]
    assert kinds[0] == ("override", "dotmac-debt-register v9") and [k[0] for k in kinds[1:]] == ["continue", "continue"]
    with pytest.raises(cli.OperatorRefusal, match="override_approval_id_reused"):  # the id is consumed
        Timed(monkeypatch).run(log3, budget=go, prior=[log1, log2], run_id="r3")


def test_the_gate_does_not_fire_before_n_and_a_short_plan_is_still_checked_before_the_seal(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    pol = small(1.0, gate_after=31)  # P = 30 < N: the N-gate can never fire
    receipt = s.run(tmp_path / "r1.progress", budget=pol)
    assert [p["reason"] for p in receipt["projections"]] == ["pre_seal"]  # F-4: mandatory check before the seal
    assert receipt["outcome"] == "budget_hold" and s.seals == 0 and len(s.committed) == 30  # all in, never sealed
    ok = Timed(monkeypatch).run(tmp_path / "ok.progress", budget=small(36000, gate_after=31))
    assert ok["outcome"] == "sealed" and [p["reason"] for p in ok["projections"]] == ["pre_seal"]


def test_f4_a_short_final_segment_that_turns_slow_is_caught_before_the_seal(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p24")
    log1 = tmp_path / "r1.progress"
    with pytest.raises(cli.OperatorRefusal):
        s.run(log1, budget=policy(36000))
    s.fail_on = None
    s.durations = {k: 500.0 for k in KEYS30[26:]}  # the last 4 partitions are slow: not enough for a reproject
    held = s.run(tmp_path / "r2.progress", budget=small(2500.0, reproject_every=100), prior=[log1], run_id="r2")
    assert [p["reason"] for p in held["projections"]] == ["start", "pre_seal"]
    assert held["outcome"] == "budget_hold" and held["projections"][0]["over_budget"] is False and s.seals == 0


def test_f6_setup_is_logged_and_reported_separately_and_can_alone_flip_the_hold(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    log = tmp_path / "r1.progress"
    receipt = s.run(log, budget=policy(1100.0), run_started=-100.0)  # 100 s of load + re-plan before the first write
    assert receipt["setup_seconds"] == 100.0
    assert [r["seconds"] for r in lines(log) if r["kind"] == "setup_done"] == [100.0]
    first = receipt["projections"][0]
    assert first["over_budget_excluding_setup"] is False and first["over_budget_including_setup"] is True
    assert receipt["outcome"] == "budget_hold"  # setup counts toward the budget (ruling F-6)


def test_a_resume_re_projects_continuously_every_n_new_commits(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p24")
    with pytest.raises(cli.OperatorRefusal):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    s.fail_on = None
    ok = s.run(
        tmp_path / "r2.progress", budget=small(36000, reproject_every=2), prior=[tmp_path / "r1.progress"], run_id="r2"
    )
    assert [p["reason"] for p in ok["projections"]] == ["start", "reproject", "reproject", "pre_seal"]


# --- H-0: a committed partition is verified against live Billing, then SKIPPED, never replayed ----------------------


def test_h0_a_resume_never_re_presents_a_committed_partition_to_billing(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p05")
    with pytest.raises(cli.OperatorRefusal):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    first = [k for k in s.calls]
    s.fail_on = None
    done = s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[tmp_path / "r1.progress"], run_id="r2")
    assert done["outcome"] == "sealed" and done["skipped_admitted"] == 5
    assert [a["partition"] for a in done["admitted"]] == list(KEYS30[5:])
    assert not set(first) & set(s.calls[len(first) :])  # no key the first run used was presented again
    assert len(s.calls) == 30 and len(set(s.calls)) == 30


def _tamper(**fields):
    return lambda x: SimpleNamespace(**{**vars(x), **fields})


@pytest.mark.parametrize(
    ("label", "tamper"),
    [
        ("digest", _tamper(request_digest="ee" * 32)),
        ("identity", _tamper(request_identity="erp-ar-opening:other:x")),
        ("receipt", _tamper(receipt_id=UUID(int=5))),
        ("window", _tamper(window_id=UUID(int=6))),
        ("scope", _tamper(scope=SimpleNamespace(tenant_id=UUID(int=7)))),
    ],
)
def test_h0_a_live_billing_admission_that_is_not_the_erp_one_refuses_and_is_never_skipped(
    monkeypatch, tmp_path, label, tamper
) -> None:
    s = Timed(monkeypatch, fail_on="p05")
    with pytest.raises(cli.OperatorRefusal):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    s.fail_on = None
    s.live_override = [tamper]
    imports_before = len(s.imports())
    with pytest.raises(cli.OperatorRefusal, match="committed_admission_mismatch") as raised:
        s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[tmp_path / "r1.progress"], run_id="r2")
    assert raised.value.receipt["outcome"] == "refused" and len(s.imports()) == imports_before


def test_h0_verify_committed_refuses_a_missing_or_an_extra_live_admission() -> None:
    account = str(uuid5(NAMESPACE_URL, "a"))
    row = {"account": account, "receipt_id": str(UUID(int=1)), "command_digest": DIGEST}
    live = SimpleNamespace(
        scope=TENANT_SCOPE,
        window_id=WINDOW,
        receipt_id=UUID(int=1),
        billing_account_id=UUID(account),
        request_identity=f"erp-ar-opening:{PLAN[:16]}:{account}",
        request_digest=DIGEST,
    )
    kw = {"scope": TENANT_SCOPE, "window_id": WINDOW, "plan_sha256": PLAN}
    assert pause.verify_committed({account: row}, [live], **kw) == []
    assert pause.verify_committed({account: row}, [], **kw) == ["erp_admission_without_billing_admission"]
    assert pause.verify_committed({}, [live], **kw) == ["billing_admission_without_erp_admission"]


# --- no false completion: committed-only admitted[], in_flight, exit codes ---


def test_acceptance_1_a_commit_failure_at_partition_20_counts_only_the_19_committed(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    s.commit_error = ("p19", definite_rollback())
    log1 = tmp_path / "r1.progress"
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.run(log1, budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "refused" and raised.value.reason == "apply_failed:IntegrityError"
    assert len(receipt["admitted"]) == 19 and [a["partition"] for a in receipt["admitted"]] == list(KEYS30[:19])
    assert receipt["in_flight"]["partition"] == "p19" and receipt["in_flight"]["status"] == "rolled_back"
    assert len(partitions_logged(log1)) == 19 and len(s.committed) == 19  # the DB agrees: 19
    assert receipt["sealed"] is False and "seal" not in s.events  # provisioned, never sealed

    s.commit_error = None  # the trigger is removed: re-run the SAME plan into a NEW receipt
    done = s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[log1], run_id="r2")
    assert done["outcome"] == "sealed" and s.seals == 1 and done["start_count"] == 19 and done["skipped_admitted"] == 19
    assert [a["partition"] for a in done["admitted"]] == list(KEYS30[19:]) and len(s.committed) == 30
    assert [p["reason"] for p in done["projections"]] == ["start", "gate", "pre_seal"]
    assert done["projections"][1]["committed_total"] == 20  # the N-gate fires once, before the 21st admission
    assert len(set(s.applied)) == 30 and all(v == 1 for v in s.applied.values())  # no duplicate billing receipt


def test_acceptance_1_variant_a_lost_connection_at_commit_is_uncertain_and_reconciled_before_retry(
    monkeypatch, tmp_path
):
    s = Timed(monkeypatch)
    s.commit_error = ("p19", lost_connection())
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "commit_uncertain" and raised.value.reason == "commit_uncertain:OperationalError"
    assert receipt["in_flight"]["status"] == "unknown" and len(receipt["admitted"]) == 19  # NOT counted
    assert receipt["sealed"] is False
    # the DB alone decides: here the commit did not happen; the retry rebuilds progress from the DB (19) and goes on
    s.commit_error = None
    retry = s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[tmp_path / "r1.progress"], run_id="r2")
    assert retry["start_count"] == 19 and retry["outcome"] == "sealed"


def test_a_failure_before_the_commit_is_a_definite_rollback_and_never_in_admitted(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p03")
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "refused" and receipt["in_flight"]["status"] == "rolled_back"
    assert receipt["in_flight"]["partition"] == "p03"
    assert [a["partition"] for a in receipt["admitted"]] == list(KEYS30[:3])


def test_on_conflict_do_nothing_hit_is_compared_with_the_persisted_row_and_a_mismatch_never_counts(
    monkeypatch, tmp_path
):
    s = Timed(monkeypatch)
    log = tmp_path / "r1.progress"
    wrong = {
        "account": "x",
        "receipt_id": "someone-elses",
        "command_digest": "ee" * 32,
        "window_id": "w",
        "plan_sha256": "p",
    }
    s.persist_override["p05"] = wrong
    with pytest.raises(cli.OperatorRefusal, match="admission_conflict_differs_from_expected") as raised:
        s.run(log, budget=policy(36000))
    receipt = raised.value.receipt
    assert [a["partition"] for a in receipt["admitted"]] == list(KEYS30[:5])  # p05 is NOT progress
    assert receipt["in_flight"]["partition"] == "p05" and receipt["in_flight"]["status"] == "rolled_back"
    assert len(partitions_logged(log)) == 5 and len(s.committed) == 5 and receipt["outcome"] == "refused"


def test_an_exact_retry_skips_the_committed_rows_untouched_and_adds_no_second_admission(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p05")
    with pytest.raises(cli.OperatorRefusal):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    rows_before = {a: dict(r) for a, r in s.last.items() if a in s.committed}
    s.fail_on = None
    done = s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[tmp_path / "r1.progress"], run_id="r2")
    assert done["skipped_admitted"] == 5 and len(done["admitted"]) == 25
    assert all(s.last[a] == r for a, r in rows_before.items())  # the persisted rows are untouched
    assert len(s.committed) == 30 == len({a["receipt_id"] for a in done["admitted"]}) + 5


def test_an_admission_row_outside_the_approved_plan_refuses_the_run_at_start(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    s.committed["99999999-0000-0000-0000-000000000000"] = "ghost"
    s.last["99999999-0000-0000-0000-000000000000"] = {"account": "99999999-0000-0000-0000-000000000000"}
    with pytest.raises(cli.OperatorRefusal, match="admission_outside_the_approved_plan"):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    assert not s.imports()


def test_h1_more_than_one_committed_account_in_no_log_refuses_one_is_tolerated(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, fail_on="p24")
    with pytest.raises(cli.OperatorRefusal):
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    s.fail_on = None
    before = len(s.imports())
    with pytest.raises(cli.OperatorRefusal, match="prior_progress_missing"):  # the evidence was moved or lost
        s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[], run_id="r2")
    assert len(s.imports()) == before  # nothing admitted without the evidence


def test_n1_partition_1_committed_but_unlogged_does_not_deadlock_the_resume(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    log1 = tmp_path / "r1.progress"
    with pytest.raises(KillSwitch):  # partition 1 COMMITTED, the process died before its log line
        s.run(log1, budget=policy(36000), progress=DiesAfterCommit(log1, "p00"))
    assert len(s.committed) == 1 and partitions_logged(log1) == []
    log2 = tmp_path / "r2.progress"
    done = s.run(log2, budget=policy(36000), prior=[log1], run_id="r2")
    assert done["start_count"] == 1 and done["outcome"] == "sealed" and done["skipped_admitted"] == 1
    assert [p["reason"] for p in done["projections"]] == ["gate", "pre_seal"]  # no `start` decision without evidence
    assert [d["outcome"] for d in decisions(log2)] == ["continue", "continue"]  # and no hold was recorded
    assert done["projections"][0]["committed_total"] == 20  # the N-gate decided once the run had its own samples


def test_n1_a_start_with_no_evidence_does_not_consume_an_override_or_hold(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    log1 = tmp_path / "r1.progress"
    with pytest.raises(KillSwitch):
        s.run(log1, budget=policy(36000), progress=DiesAfterCommit(log1, "p00"))
    held = s.run(tmp_path / "r2.progress", budget=small(500.0), prior=[log1], run_id="r2")
    assert held["outcome"] == "budget_hold" and held["projections"][0]["reason"] == "gate"  # decided on real samples
    assert held["hold"]["committed_total"] == 20


def test_n2_an_error_in_the_post_seal_verification_is_seal_unverified_exit_5_not_refused(monkeypatch, tmp_path):
    s = Timed(monkeypatch)

    def lost(*a, **k):
        raise lost_connection()

    monkeypatch.setattr(pause, "f7_problems", lost)
    with pytest.raises(cli.OperatorRefusal, match="post_seal_verification_failed") as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "seal_unverified" and receipt["sealed"] is True
    assert receipt["f7_problems"] == ["verification_failed:OperationalError"]
    assert pause.EXIT_CODES[receipt["outcome"]] == 5


def test_h1_the_sidecar_is_one_per_run_o_excl_and_every_existing_one_is_discovered(tmp_path) -> None:
    path = tmp_path / "r1.json.progress"
    pause.ProgressLog(path).close()
    with pytest.raises(FileExistsError):  # a reused receipt path cannot append to, or hide, an earlier run
        pause.ProgressLog(path)
    pause.ProgressLog(tmp_path / "r0.json.progress").close()
    assert [p.name for p in pause.discover_progress(tmp_path)] == ["r0.json.progress", "r1.json.progress"]


def test_h1_a_reused_receipt_path_refuses_before_anything_else(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    (tmp_path / "receipt.json.progress").write_text('{"kind": "decision"}\n')  # an earlier run left its sidecar
    assert cli.main(_argv(tmp_path, *BUDGET)) == 2
    assert json.loads((tmp_path / "receipt.json").read_text())["refusal"] == "progress_sidecar_exists"


def test_f7_a_seal_that_disagrees_with_the_admissions_aborts_and_is_not_reported_sealed(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch)
    monkeypatch.setattr(pause, "count_admissions", lambda *a: 29)  # the DB says 29, the plan and the seal say 30
    with pytest.raises(cli.OperatorRefusal, match="seal_population_differs_from_admissions_or_plan") as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    assert raised.value.receipt["sealed"] is False and raised.value.receipt["outcome"] == "refused"
    assert raised.value.receipt["in_flight"]["phase"] == "seal"


def test_l4_a_committed_seal_the_db_check_rejects_is_seal_unverified_exit_5_never_refused(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    s.f7 = ["seal_population_digest_differs_from_live_admissions"]
    with pytest.raises(cli.OperatorRefusal, match="post_seal_verification_failed") as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "seal_unverified" and receipt["sealed"] is True and receipt["f7_problems"] == s.f7
    assert pause.EXIT_CODES["seal_unverified"] == 5


def test_f7_a_lost_connection_at_the_seal_commit_is_uncertain_not_sealed_and_a_rerun_is_refused(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    s.seal_commit_error = lost_connection()
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "commit_uncertain" and raised.value.reason == "commit_uncertain:OperationalError"
    assert receipt["sealed"] is False and "seal_population_digest" not in receipt  # nothing claimed before the commit
    assert receipt["in_flight"] == {
        "phase": "seal",
        "started_at": receipt["in_flight"]["started_at"],
        "status": "unknown",
    }
    # Reconcile first: the DB shows the window SEALED (the commit had reached the server). The retry does NOT touch
    # the 30 partitions; it is refused and the operator reads `status --require-f7` instead.
    imports_before = len(s.imports())
    s.seal_commit_error = None
    with pytest.raises(cli.OperatorRefusal, match="window_already_sealed_run_status"):
        s.run(tmp_path / "r2.progress", budget=policy(36000), prior=[tmp_path / "r1.progress"], run_id="r2")
    assert len(s.imports()) == imports_before


def test_acceptance_2_hold_then_refused_restart_then_released_kill_then_a_normal_run_seals_once(monkeypatch, tmp_path):
    s = Timed(monkeypatch)
    log1, log2, log3 = (tmp_path / f"r{i}.progress" for i in (1, 2, 3))
    run1 = s.run(log1, budget=policy(500.0))  # injected over-budget projection
    assert run1["outcome"] == "budget_hold" and len(s.committed) == 20 and s.seals == 0

    with pytest.raises(cli.OperatorRefusal, match="budget_hold_recorded"):  # run 2 WITHOUT a go: zero new admissions
        s.run(tmp_path / "r1b.progress", budget=policy(36000), prior=[log1], run_id="r1b")
    assert len(s.committed) == 20

    s.kill_on = "p24"  # run 2 WITH the go-bound override: SIGKILLed while importing partition 25 (1-based)
    go = policy(36000, override_approval_id="dotmac-debt-register v9")
    with pytest.raises(KillSwitch):
        s.run(log2, budget=go, prior=[log1], run_id="r2")
    rows2 = partitions_logged(log2)
    assert [r["partition"] for r in rows2] == list(KEYS30[20:24])  # 21-24 new; the 20 committed were SKIPPED
    assert len(s.committed) == 24 and s.seals == 0  # partition 25 rolled back, the window is unsealed
    assert set(s.committed) == {r["account_id"] for r in partitions_logged(log1) + rows2}  # reconcile: DB = log

    s.kill_on = None  # run 3, normal budget, fed by the evidence of runs 1 and 2
    run3 = s.run(log3, budget=policy(36000), prior=[log1, log2], run_id="r3")
    assert run3["start_count"] == 24 and [p["reason"] for p in run3["projections"]] == ["start", "pre_seal"]
    assert run3["skipped_admitted"] == 24 and [a["partition"] for a in run3["admitted"]] == list(KEYS30[24:])
    assert run3["outcome"] == "sealed" and s.seals == 1 and run3["seal_population_count"] == 30
    assert len(s.committed) == 30 and len(set(s.applied)) == 30  # imports 25..P exactly once


def test_the_budget_evidence_sums_the_work_of_every_run_including_extra_cold_starts(tmp_path) -> None:
    plan = "ab" * 32
    rows = []
    for run, n in (("r1", 20), ("r2", 4)):
        for i in range(n):
            rows.append(
                {
                    "run": run,
                    "plan_sha256": plan,
                    "account_id": f"{run}-{i}",
                    "duration_seconds": WARM,
                    "units": {"lines": 1, "receipts": 0},
                }
            )
    other_plan = dict(rows[0], plan_sha256="cd" * 32)  # another plan's evidence is never mixed in
    log = tmp_path / "prior.progress"
    log.write_text("\n".join(json.dumps(r) for r in [*rows, other_plan]) + "\n{torn")
    entries = pause.read_progress([log], plan)
    assert len(entries) == 24  # the torn tail and the other plan are ignored
    out = pause.project(pause.samples_from(entries), remaining_units=0, policy=policy(1e9))
    assert out["measured_seconds"] == pytest.approx(24 * WARM)


def test_decision_state_orders_by_timestamp_and_an_override_releases_only_an_earlier_hold() -> None:
    hold = {"kind": "decision", "outcome": "budget_hold", "ts": "2026-12-15T10:00:00"}
    override = {"kind": "decision", "outcome": "override", "ts": "2026-12-15T11:00:00"}
    cont = {"kind": "decision", "outcome": "continue", "ts": "2026-12-15T12:00:00"}
    again = {"kind": "decision", "outcome": "budget_hold", "ts": "2026-12-15T13:00:00"}
    assert pause.decision_state([override, hold]) == {"hold": False, "decided": False, "count": 2}
    assert pause.decision_state([hold])["hold"] is True
    assert pause.decision_state([cont, hold, override])["decided"] is True  # sorted: hold, override, continue
    assert pause.decision_state([hold, override, cont, again])["hold"] is True  # a later hold is sticky again


# --- exit codes and printed words ---------------------------------------------------------------------------------


def _argv(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "apply",
        "--manifest",
        str(tmp_path / "m.json"),
        "--snapshot-file",
        str(tmp_path / "s"),
        "--receipt",
        str(tmp_path / "receipt.json"),
        "--cutoff",
        "2026-11-20T00:00:00+00:00",
        "--captured-at",
        "2026-11-20T00:00:00+00:00",
        "--occurred-at",
        "2026-11-20T00:00:00+00:00",
        "--migration-authority-ref",
        "ref",
        "--source-authority-ref",
        "src",
        "--coupled-watermark",
        "fence",
        "--approved-plan-sha256",
        "a" * 64,
        *extra,
    ]


BUDGET_SHA = pause.budget_sha256(budget_seconds=36000.0, held_count=0, held_cost_seconds=34.0, seal_floor_seconds=780.0)
BUDGET = [
    "--budget-seconds",
    "36000",
    "--held-count",
    "0",
    "--held-cost-seconds",
    "34",
    "--approved-budget-sha256",
    BUDGET_SHA,
]


@pytest.mark.parametrize(
    ("outcome", "code", "word"),
    [
        ("sealed", 0, "sealed"),
        ("budget_hold", 4, "paused (UNSEALED)"),
        ("refused", 2, "refused"),
        ("commit_uncertain", 5, "UNCERTAIN: reconcile"),
        ("seal_unverified", 5, "SEALED but UNVERIFIED: run status"),
        ("sealed_holds_pending", 8, "sealed, HOLDS PENDING: run admit-holds"),
        ("holds_resolved", 0, "holds resolved"),
        ("hold_unresolvable", 9, "HOLD CANNOT BE ADMITTED (account has activity): F7 will not pass"),
    ],
)
def test_each_outcome_has_its_own_exit_code_and_word_and_apply_never_prints_done(
    monkeypatch, tmp_path, capsys, outcome, code, word
) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", lambda args: {"kind": "ar-opening-apply", "outcome": outcome, "sealed": False})
    assert cli.main(_argv(tmp_path, *BUDGET)) == code
    printed = capsys.readouterr().out
    assert word in printed and "done" not in printed
    assert json.loads((tmp_path / "receipt.json").read_text())["outcome"] == outcome


def test_an_apply_that_returns_without_an_outcome_is_never_exit_zero(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", lambda args: {"kind": "ar-opening-apply", "sealed": True})
    assert cli.main(_argv(tmp_path, *BUDGET)) == 2


def test_a_refusal_carrying_a_commit_uncertain_receipt_exits_5_with_the_partial_receipt(
    monkeypatch, tmp_path, capsys
) -> None:
    def boom(args):
        raise cli.OperatorRefusal("commit_uncertain:OperationalError", {"outcome": "commit_uncertain", "admitted": []})

    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", boom)
    assert cli.main(_argv(tmp_path, *BUDGET)) == 5
    body = json.loads((tmp_path / "receipt.json").read_text())
    assert body["outcome"] == "commit_uncertain" and body["partial_receipt"]["admitted"] == []
    assert "UNCERTAIN: reconcile" in capsys.readouterr().out


def test_apply_refuses_without_the_typed_budget_inputs_before_touching_a_database(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    called = []
    monkeypatch.setattr(cli, "_run", lambda args: called.append(1) or {"outcome": "sealed"})
    assert cli.main(_argv(tmp_path)) == 2 and called == []
    assert json.loads((tmp_path / "receipt.json").read_text())["refusal"] == "budget_args_required"


def test_f3_the_budget_is_bound_to_the_approved_sha_a_flag_cannot_raise_it(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    called = []
    monkeypatch.setattr(cli, "_run", lambda args: called.append(1) or {"outcome": "sealed"})
    raised = ["--budget-seconds", "72000", "--held-count", "0", "--held-cost-seconds", "34"]  # above the 10 h ruling
    assert cli.main(_argv(tmp_path, *raised, "--approved-budget-sha256", BUDGET_SHA)) == 2
    assert (
        json.loads((tmp_path / "receipt.json").read_text())["refusal"] == "budget_above_ruling_needs_override_approval"
    )
    (tmp_path / "receipt.json").unlink()
    lowered = ["--budget-seconds", "35999", "--held-count", "0", "--held-cost-seconds", "34"]  # not the approved one
    assert cli.main(_argv(tmp_path, *lowered, "--approved-budget-sha256", BUDGET_SHA)) == 2
    assert json.loads((tmp_path / "receipt.json").read_text())["refusal"] == "budget_differs_from_approved"
    (tmp_path / "receipt.json").unlink()
    assert cli.main(_argv(tmp_path, *lowered)) == 2  # no approved sha at all
    assert json.loads((tmp_path / "receipt.json").read_text())["refusal"] == "approved_budget_sha_required"
    assert called == []


def test_f3_only_the_override_id_with_its_own_approved_sha_runs_above_the_ruling(monkeypatch, tmp_path) -> None:
    args = cli.build_parser().parse_args(
        _argv(
            Path("/nonexistent"),
            "--budget-seconds",
            "72000",
            "--held-count",
            "0",
            "--held-cost-seconds",
            "34",
            "--override-approval-id",
            "dotmac-debt-register v9",
        )
    )
    token = pause.budget_sha256(budget_seconds=72000.0, held_count=0, held_cost_seconds=34.0, seal_floor_seconds=780.0)
    args.approved_budget_sha256 = token
    assert cli._budget_policy(args).override_approval_id == "dotmac-debt-register v9"


def test_the_plan_prints_the_budget_token_the_apply_must_reproduce() -> None:
    args = cli.build_parser().parse_args(_argv(Path("/nonexistent"), *BUDGET))
    assert cli._budget_policy(args, bound=False).receipt()["budget_sha256"] == BUDGET_SHA


def test_r1_only_apply_carries_an_outcome_the_other_commands_refusals_are_unchanged(monkeypatch, tmp_path) -> None:
    def refuse(args):
        raise cli.OperatorRefusal("ar_currency_relabel_invalid:x:not_found")

    def boom(args):
        raise KeyError("super-secret-value")

    for command in ("census", "plan"):
        for fn, want in (
            (refuse, {"refusal": "ar_currency_relabel_invalid:x:not_found"}),
            (boom, {"refusal": "ar_opening_command_refused", "error_type": "KeyError"}),
        ):
            monkeypatch.setattr(cli, "_run", fn)
            argv = _argv(tmp_path, "--approved-plan-sha256", "a" * 64)
            argv[0] = command
            assert cli.main(argv) == 2
            assert json.loads((tmp_path / "receipt.json").read_text()) == want  # no `outcome`, byte for byte
            (tmp_path / "receipt.json").unlink()
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", boom)
    assert cli.main(_argv(tmp_path, *BUDGET)) == 2
    assert json.loads((tmp_path / "receipt.json").read_text())["outcome"] == "refused"


def test_m3_the_cli_refuses_a_lowered_seal_floor_or_held_cost_and_a_reused_override_is_documented_one_shot(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", lambda args: {"outcome": "sealed"})
    for extra, reason in (
        (["--seal-floor-seconds", "100"], "seal_floor_below_hard_floor"),
        (["--held-cost-seconds", "10"], "held_cost_below_hard_floor"),
    ):
        argv = [a for a in _argv(tmp_path, *BUDGET)]
        argv += extra
        assert cli.main(argv) == 2
        assert json.loads((tmp_path / "receipt.json").read_text())["refusal"] == reason
        (tmp_path / "receipt.json").unlink()


def test_a_kill_leaves_the_single_shot_receipt_empty_and_the_progress_log_is_the_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")

    def killed(args):
        raise KillSwitch

    monkeypatch.setattr(cli, "_run", killed)
    with pytest.raises(KillSwitch):
        cli.main(_argv(tmp_path, *BUDGET))
    assert (tmp_path / "receipt.json").read_text() == ""  # created O_EXCL, never written: evidence is incomplete


def test_the_budget_arguments_are_typed_and_the_seal_floor_defaults_to_780() -> None:
    args = cli.build_parser().parse_args(_argv(Path("/nonexistent"), *BUDGET))
    assert (args.budget_seconds, args.held_count, args.held_cost_seconds, args.seal_floor_seconds) == (
        36000.0,
        0,
        34.0,
        780.0,
    )
    for bad in (["--budget-seconds", "nan"], ["--held-count", "-1"], ["--held-cost-seconds", "inf"]):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(_argv(Path("/nonexistent"), *bad))


# --- the progress log ---------------------------------------------------------------------------------------------


def test_the_progress_log_is_private_one_per_process_and_survives_a_real_sigkill(tmp_path) -> None:
    code = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "from erp_v2.importer.ar_opening_pause import ProgressLog\n"
        "log = ProgressLog(Path(sys.argv[1]))\n"
        "for i in range(3):\n"
        "    log.append({'partition': f'p{i}'})\n"
        "os.kill(os.getpid(), signal.SIGKILL)\n"
    )
    src = str(Path(pause.__file__).resolve().parents[2])  # .../src
    env = {**os.environ, "PYTHONPATH": src}
    first = tmp_path / "run1.json.progress"
    proc = subprocess.run([sys.executable, "-c", code, str(first)], check=False, env=env)  # noqa: S603
    assert proc.returncode == -signal.SIGKILL
    assert [r["partition"] for r in lines(first)] == ["p0", "p1", "p2"]  # every line was fsync'd before the kill
    assert oct(first.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(
        FileExistsError
    ):  # O_EXCL: the resume must NOT reopen (append to, or hide) the killed run's file
        pause.ProgressLog(first)
    second = pause.ProgressLog(tmp_path / "run2.json.progress")  # the resume uses a NEW receipt / sidecar path
    second.append({"partition": "p3"})
    second.close()
    assert [r["partition"] for r in lines(first)] == ["p0", "p1", "p2"]  # the killed run's evidence is untouched
    assert [p.name for p in pause.discover_progress(tmp_path)] == ["run1.json.progress", "run2.json.progress"]


def test_the_progress_log_refuses_a_symlink(tmp_path) -> None:
    target = tmp_path / "t"
    target.write_text("")
    link = tmp_path / "l.progress"
    os.symlink(target, link)
    with pytest.raises(OSError):
        pause.ProgressLog(link)


# --- reconcile and the DB-only F7 check ---------------------------------------------------------------------------

TENANT_SCOPE = TenantScope(UUID("00000000-0000-0000-0000-0000000000aa"))
PLAN = "ab" * 32
WINDOW = pause.window_id_for(PLAN)
DIGEST = "dd" * 32
FINGERPRINT = "cd" * 32


def _accounts(n=3):
    return [str(uuid5(NAMESPACE_URL, f"acct:{i}")) for i in range(n)]


def _erp_row(account, receipt=None, digest=DIGEST):
    return {
        "account": account,
        "receipt_id": receipt or str(uuid5(NAMESPACE_URL, f"rec:{account}")),
        "command_digest": digest,
        "window_id": str(WINDOW),
        "plan_sha256": PLAN,
    }


def _live(account, receipt=None, scope=TENANT_SCOPE, window=WINDOW, digest=DIGEST, identity=None):
    return OpeningWindowAdmissionV1(
        scope,
        window,
        UUID(receipt or str(uuid5(NAMESPACE_URL, f"rec:{account}"))),
        UUID(account),
        identity or f"erp-ar-opening:{PLAN[:16]}:{account}",
        digest,
        FINGERPRINT,
    )


class F7World:
    """The real `f7_problems` over faked billing reads: ERP rows, LIVE billing admissions, the seal, holds."""

    def __init__(self, monkeypatch, n=3):
        self.accounts = _accounts(n)
        self.erp = {a: _erp_row(a) for a in self.accounts}
        self.live = tuple(_live(a) for a in self.accounts)
        self.sealed = True
        self.holds: tuple = ()
        self.hold_admissions: tuple = ()
        self.refused_v6: list[dict] = []  # the mapper's REFUSED V6 rows (C3/C4)
        self.evidence_override: dict[str, dict] | None = None  # None = the honest evidence of the hold admissions
        self.seal_digest: str | None = None  # None = the honest digest of the live rows
        self.seal_count: int | None = None
        import dotmac_billing
        from dotmac_billing import opening_window_queries as owq

        mp = monkeypatch
        mp.setattr(
            dotmac_billing,
            "get_opening_window",
            lambda db, scope: SimpleNamespace(window_id=WINDOW, manifest_fingerprint=FINGERPRINT),
        )
        mp.setattr(dotmac_billing, "get_opening_window_seal", lambda db, scope: self.seal())
        mp.setattr(dotmac_billing, "get_opening_window_admissions", lambda db, scope: self.live)
        mp.setattr(owq, "get_opening_hold_list", lambda db, scope: self.holds)
        mp.setattr(owq, "get_opening_hold_admissions", lambda db, scope: self.hold_admissions)
        mp.setattr(pause, "admission_rows", lambda db, tenant, window, plan: dict(self.erp))
        mp.setattr(pause, "refused_v6_rows", lambda db, tenant: list(self.refused_v6))
        mp.setattr(pause, "held_evidence_rows", lambda db, tenant, window: self.evidence())
        self.hold_identity_override: dict[str, str] = {}
        mp.setattr(
            pause,
            "hold_request_identities",
            lambda db, ids: {
                str(a.receipt_id): self.hold_identity_override.get(
                    str(a.billing_account_id), f"erp-ar-opening-hold:{PLAN[:16]}:{a.billing_account_id}"
                )
                for a in self.hold_admissions
            },
        )

    def evidence(self) -> dict[str, dict]:
        """The ERP held-evidence rows: honest (one per Billing hold admission) unless a test stages its own."""
        if self.evidence_override is not None:
            return {a: dict(r) for a, r in self.evidence_override.items()}
        return {str(a.billing_account_id): honest_evidence(a) for a in self.hold_admissions}

    def seal(self):
        if not self.sealed:
            return None
        honest = opening_admission_population_digest(self.live)
        return SimpleNamespace(
            population_digest=self.seal_digest or honest,
            population_count=len(self.live) if self.seal_count is None else self.seal_count,
            command=SimpleNamespace(held_account_ids=self.holds),
        )

    def problems(self, plan_accounts=None, receipt_digest=None, **extra):
        extra.setdefault("plan_variances", [])
        extra.setdefault("plan_command_digests", {a: DIGEST for a in self.accounts})
        return pause.f7_problems(
            None,
            scope=TENANT_SCOPE,
            plan_sha256=PLAN,
            plan_accounts=self.accounts if plan_accounts is None else plan_accounts,
            manifest_fingerprint=FINGERPRINT,
            receipt_seal_digest=receipt_digest,
            **extra,
        )


def test_f7_passes_only_on_a_one_to_one_plan_erp_and_live_billing_match_with_the_recomputed_digest(monkeypatch):
    w = F7World(monkeypatch)
    assert w.problems() == []
    assert w.problems(receipt_digest=opening_admission_population_digest(w.live)) == []  # optional cross-check
    assert w.problems(receipt_digest="00" * 32) == ["receipt_seal_digest_differs"]


def test_f7_refuses_an_unsealed_window(monkeypatch):
    w = F7World(monkeypatch)
    w.sealed = False
    assert w.problems() == ["window_unsealed"]


def test_f7_refuses_equal_counts_with_different_identities_omission_substitution_and_extra(monkeypatch):
    # substitution: the plan says A,B,C; the ERP table and Billing both hold A,B,X (same COUNT, a different identity)
    w = F7World(monkeypatch)
    x = str(uuid5(NAMESPACE_URL, "acct:X"))
    w.erp = {a: _erp_row(a) for a in [*w.accounts[:2], x]}
    w.live = tuple(_live(a) for a in [*w.accounts[:2], x])
    assert len(w.erp) == len(w.live) == len(w.accounts) == 3
    assert any(p.startswith("plan_vs_erp_not_one_to_one") for p in w.problems())
    # omission: the ERP table lacks one the plan names, Billing has it
    w = F7World(monkeypatch)
    del w.erp[w.accounts[2]]
    got = w.problems()
    assert "plan_vs_erp_not_one_to_one:missing=1:extra=0" in got
    assert "erp_vs_billing_not_one_to_one:missing=0:extra=1" in got
    # extra: Billing holds an admission the plan never named
    w = F7World(monkeypatch)
    extra = str(uuid5(NAMESPACE_URL, "acct:E"))
    w.live = (*w.live, _live(extra))
    assert any(p.startswith("erp_vs_billing_not_one_to_one") for p in w.problems())


def test_f7_refuses_a_substituted_receipt_a_different_request_a_wrong_scope_or_window(monkeypatch):
    w = F7World(monkeypatch)
    a = w.accounts[0]
    w.live = (_live(a, receipt=str(uuid5(NAMESPACE_URL, "swapped"))), *w.live[1:])
    assert "receipt_substituted" in w.problems()
    w = F7World(monkeypatch)
    w.live = (_live(a, identity="erp-ar-opening:other:" + a), *w.live[1:])
    assert "request_identity_differs" in w.problems()
    w = F7World(monkeypatch)
    w.live = (_live(a, digest="ee" * 32), *w.live[1:])
    assert "request_digest_differs" in w.problems()
    w = F7World(monkeypatch)
    w.live = (_live(a, scope=TenantScope(UUID(int=7))), *w.live[1:])
    assert "billing_admission_in_wrong_scope_or_window" in w.problems()
    w = F7World(monkeypatch)
    w.live = (_live(a, window=UUID(int=9)), *w.live[1:])
    assert "billing_admission_in_wrong_scope_or_window" in w.problems()


def test_f7_recomputes_the_population_digest_from_live_rows_and_compares_it_with_the_seal(monkeypatch):
    w = F7World(monkeypatch)
    w.seal_digest = "00" * 32  # the seal verified on read, but the LIVE rows no longer hash to it
    assert w.problems() == ["seal_population_digest_differs_from_live_admissions"]
    w = F7World(monkeypatch)
    w.seal_count = 2
    assert "seal_population_count_differs_from_live_admissions" in w.problems()


def _hold_world(monkeypatch):
    """Three planned partitions; the last was HELD at import: sealed out, so it is not an original anywhere."""
    w = F7World(monkeypatch)
    held = w.accounts[2]
    del w.erp[held]
    w.live = w.live[:2]
    w.holds = (UUID(held),)
    return w, held


def honest_evidence(admission, **over) -> dict:
    """The ERP evidence row `admit-holds` writes for a Billing hold admission (C5), field for field."""
    row = {
        "billing_account_id": str(admission.billing_account_id),
        "billing_receipt_id": str(admission.receipt_id),
        "posting_group_id": str(uuid5(NAMESPACE_URL, "hold-group:" + str(admission.billing_account_id))),
        "window_id": str(WINDOW),
        "plan_sha256": PLAN,
        "census_sha256": "ee" * 32,
        "snapshot_sha256": "11" * 32,
        "manifest_fingerprint": FINGERPRINT,
        "plan_command_digest": DIGEST,
        "command_digest": "ff" * 32,
        "disposition_digest": str(admission.disposition.disposition_digest),
        "source_account_key": "held-key",
        "currency": "NGN",
        "receivable_minor": 1000,
        "credit_minor": 10,
    }
    return {**row, **over}


def _hold_admission(account, window=WINDOW, digest="sha256:" + "ab" * 32):
    return SimpleNamespace(
        billing_account_id=UUID(account),
        window_id=window,
        receipt_id=uuid5(NAMESPACE_URL, "hold-receipt:" + account),
        import_command_digest="ff" * 32,
        disposition=SimpleNamespace(disposition_digest=digest),
    )


def test_l5_f7_waits_while_a_held_item_is_unresolved_and_passes_once_billing_admitted_it(monkeypatch):
    w, held = _hold_world(monkeypatch)
    assert w.problems() == ["held_unresolved:1"]  # sealed with the clean set, but F7 must wait
    w.hold_admissions = (_hold_admission(held),)  # billing's post-seal admission resolves it
    assert w.problems() == []


def test_l5_a_post_seal_admission_is_never_counted_as_an_original(monkeypatch):
    w, held = _hold_world(monkeypatch)
    w.hold_admissions = (_hold_admission(held),)
    w.erp[held] = _erp_row(held)  # the held account passed off as an ORIGINAL ERP admission
    got = w.problems()
    assert "plan_vs_erp_not_one_to_one:missing=0:extra=1" in got  # an extra ERP row beyond the originals
    assert "erp_vs_billing_not_one_to_one:missing=1:extra=0" in got
    w, held = _hold_world(monkeypatch)
    w.live = (*w.live, _live(held))  # ... or as a live ORIGINAL billing admission
    assert any(p.startswith("erp_vs_billing_not_one_to_one") for p in w.problems())


def test_l5_f7_refuses_a_hold_admission_for_an_account_that_was_never_on_the_hold_list(monkeypatch):
    w, held = _hold_world(monkeypatch)
    w.hold_admissions = (_hold_admission(held), _hold_admission(w.accounts[0]))
    assert "hold_admission_not_on_hold_list" in w.problems()
    w, held = _hold_world(monkeypatch)
    w.hold_admissions = (_hold_admission(held, window=UUID(int=3)),)
    assert "hold_admission_in_wrong_window" in w.problems()


def test_l5_a_hold_list_naming_an_account_outside_the_plan_refuses(monkeypatch):
    w, _held = _hold_world(monkeypatch)
    w.holds = (UUID(int=77),)
    assert "hold_list_outside_plan" in w.problems()


def _reconcile(monkeypatch, in_db, in_log, f7=("window_unsealed",)):
    monkeypatch.setattr(pause, "admission_rows", lambda *a: {x: {} for x in in_db})
    monkeypatch.setattr(pause, "hold_state", lambda db, scope: {"listed": {"h1", "h2"}, "admitted": {"h1"}})
    monkeypatch.setattr(pause, "f7_problems", lambda *a, **k: list(f7))
    scope = type("S", (), {"tenant_id": None})()
    return pause.reconcile(
        None,
        scope=scope,
        plan_sha256=PLAN,
        plan_accounts=[],
        log_entries=[{"account_id": a} for a in in_log],
        plan_variances=[],
        plan_command_digests={},
    )


def test_reconcile_committed_but_unlogged_is_fine_and_logged_but_not_in_the_db_is_an_evidence_defect(monkeypatch):
    fine = _reconcile(monkeypatch, {"a", "b", "c"}, {"a", "b"})
    assert fine["db_not_in_log"] == ["c"] and fine["log_not_in_db"] == [] and fine["evidence_defect"] is False
    assert fine["f7_ready"] is False  # an unsealed window can never advance to F7
    # post-seal hold admissions are reported SEPARATELY from the originals
    assert (fine["held_listed"], fine["hold_admissions"], fine["held_unresolved"]) == (2, 1, 1)
    assert fine["db_admissions"] == 3
    bad = _reconcile(monkeypatch, {"a"}, {"a", "ghost"})
    assert bad["log_not_in_db"] == ["ghost"] and bad["evidence_defect"] is True
    assert _reconcile(monkeypatch, {"a"}, {"a"}, f7=())["f7_ready"] is True


def _plan_file(tmp_path, preview_ok=True, tamper=False) -> tuple[Path, str]:
    digests = {a: DIGEST for a in _accounts()}
    sha = cli.plan_sha256(FINGERPRINT, digests, [], "on", "")
    plan = {
        "plan_sha256": sha,
        "manifest_fingerprint": FINGERPRINT,
        "command_digests": digests,
        "variances": [],
        "dual_control": "on",
        "gl_attribution_sha256": "",
        "preview_ok": preview_ok,
    }
    if tamper:
        plan["command_digests"] = {**digests, "extra": DIGEST}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return path, sha


def test_status_proves_the_plan_file_is_the_approved_plan_before_it_trusts_its_partitions(tmp_path) -> None:
    path, sha = _plan_file(tmp_path)
    accounts, fingerprint = cli._plan_accounts(path, sha)
    assert accounts == sorted(_accounts()) and fingerprint == FINGERPRINT
    with pytest.raises(cli.OperatorRefusal, match="approved_plan_sha_mismatch"):
        cli._plan_accounts(path, "00" * 32)
    bad, sha_bad = _plan_file(tmp_path, tamper=True)
    with pytest.raises(cli.OperatorRefusal, match="plan_sha_not_self_consistent"):
        cli._plan_accounts(bad, sha_bad)
    blocked, sha_blocked = _plan_file(tmp_path, preview_ok=False)
    with pytest.raises(cli.OperatorRefusal, match="plan_has_blockers"):
        cli._plan_accounts(blocked, sha_blocked)


def test_status_refuses_without_database_materials_and_never_writes(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    code = cli.main(
        ["status", "--manifest", str(tmp_path / "m"), "--plan", str(tmp_path / "p"), "--approved-plan-sha256", "a" * 64]
    )
    assert code == 2 and "operator_database_materials_required" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_status_dispatches_before_the_apply_parser_and_refuses_a_bad_plan_sha(tmp_path, capsys) -> None:
    argv = ["status", "--manifest", str(tmp_path / "m"), "--plan", str(tmp_path / "p"), "--approved-plan-sha256", "zz"]
    assert cli.main(argv) == 2
    assert "approved_plan_sha_required" in capsys.readouterr().out


def test_status_maps_the_evidence_defect_and_the_f7_gate_to_their_exit_codes(monkeypatch, tmp_path, capsys) -> None:
    class Eng:
        def dispose(self):
            pass

    class Db:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def begin(self):
            return self

        def execute(self, *a, **k):
            return None

    import erp_v2.importer.identity_cli as identity

    extent = type("M", (), {"tenant_extent": ("00000000-0000-0000-0000-0000000000aa",)})()
    monkeypatch.setattr(identity, "_manifest", lambda raw: extent)
    monkeypatch.setattr(identity, "_safe_engine", lambda url: Eng())
    monkeypatch.setattr(cli, "Session", lambda engine: Db())
    (tmp_path / "m").write_text("{}")
    plan, sha = _plan_file(tmp_path)
    base = ["status", "--manifest", str(tmp_path / "m"), "--plan", str(plan), "--approved-plan-sha256", sha]
    for report, extra, want in (
        ({"evidence_defect": True, "f7_ready": False}, [], 6),
        ({"evidence_defect": False, "f7_ready": False}, [], 0),
        ({"evidence_defect": False, "f7_ready": False}, ["--require-f7"], 7),
        ({"evidence_defect": False, "f7_ready": True}, ["--require-f7"], 0),
    ):
        monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://u@h.invalid/d")  # documentation host
        monkeypatch.setattr(pause, "reconcile", lambda db, _r=report, **k: dict(_r))
        monkeypatch.setattr(pause, "refused_v6_rows", lambda db, tenant: [])
        assert cli.main([*base, *extra]) == want
    capsys.readouterr()


# --- L-5: holds are sealed OUT and admitted AFTER the seal, inside the 10 h ------------------------------------------

# The REAL billing error classes with their REAL bare codes (a18 service.py:8189, 8214; `.code` adds "billing.").
HOLD_NOT_PRISTINE = (BillingRuleViolation, "opening_target_not_pristine")
HOLD_CHANGED = (BillingConflict, "opening_target_changed")


def _held_run(monkeypatch, tmp_path, *, budget=None):
    s = Timed(monkeypatch, dual="off")  # a hold can only be sealed out where it can later be admitted
    s.hold_on = {"p07": HOLD_NOT_PRISTINE, "p12": HOLD_CHANGED}
    log = tmp_path / "r1.progress"
    receipt = s.run(log, budget=budget or pause.BudgetPolicy(36000, 2, 34.0))
    return s, log, receipt


def test_l5_a_hold_during_import_is_recorded_the_run_continues_and_seals_the_clean_set(monkeypatch, tmp_path):
    s, log, receipt = _held_run(monkeypatch, tmp_path)
    assert receipt["outcome"] == "sealed_holds_pending" and receipt["sealed"] is True  # NOT complete: exit 8
    assert pause.EXIT_CODES[receipt["outcome"]] == 8
    assert [h["partition"] for h in receipt["held"]] == ["p07", "p12"]
    assert [h["reason_code"] for h in receipt["held"]] == ["target_not_pristine", "import_refused"]
    assert len(receipt["admitted"]) == 28 and len(s.committed) == 28  # the clean set only
    command = s.sealed_command  # exactly what billing a17's seal takes: the sorted hold list + one typed reason each
    expected = sorted((str(s.accounts["p07"]), str(s.accounts["p12"])))
    assert [str(a) for a in command.held_account_ids] == expected
    assert [str(h.account_id) for h in command.operational_holds] == expected
    assert {h.reason_code for h in command.operational_holds} == {"target_not_pristine", "import_refused"}
    assert receipt["seal_population_count"] == 28 and receipt["f7_problems"] == ["held_unresolved:2"]
    kinds = [r["kind"] for r in lines(log)]
    assert kinds.count("held") == 2 and kinds.count("seal_done") == 1 and kinds.count("partition") == 28


def test_l5_the_budget_reserves_the_held_time_before_the_seal(monkeypatch, tmp_path) -> None:
    _s, _log, receipt = _held_run(monkeypatch, tmp_path)
    last = receipt["projections"][-1]
    assert last["reason"] == "pre_seal" and last["held_seconds"] == pytest.approx(2 * 34.0)  # an ESTIMATE
    assert last["remaining_units"] == 0  # held partitions are not remaining pre-seal work


def test_a3_1_the_hold_map_is_keyed_by_billings_real_prefixed_codes() -> None:
    assert set(cli.HOLD_CODES) == {
        BillingRuleViolation(HOLD_NOT_PRISTINE[1], "x").code,
        BillingConflict(HOLD_CHANGED[1], "x").code,
    }
    assert set(cli.HOLD_CODES) == {"billing.opening_target_not_pristine", "billing.opening_target_changed"}
    assert BillingRuleViolation("opening_hold_post_seal_activity", "x").code == cli.HOLD_ACTIVITY_CODE


def test_a3_2_more_holds_than_the_approved_h_abort_before_the_seal(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, dual="off")
    s.hold_on = {"p07": HOLD_NOT_PRISTINE, "p12": HOLD_CHANGED, "p20": HOLD_NOT_PRISTINE}
    with pytest.raises(cli.OperatorRefusal, match="held_exceeds_approved_h") as raised:
        s.run(tmp_path / "r1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0))
    receipt = raised.value.receipt
    assert receipt["outcome"] == "refused" and receipt["held_exceeds_approved"] == {"held": 3, "approved": 2}
    assert "seal" not in s.events and s.seals == 0 and receipt["sealed"] is False


def test_a3_3_under_dual_control_on_a_hold_is_a_refusal_not_a_seal_out(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, dual="on")  # an "on" window has no hold-admission route in the ERP (no Approvals adapter)
    s.hold_on = {"p07": HOLD_NOT_PRISTINE}
    with pytest.raises(cli.OperatorRefusal, match=r"import_refused:billing\.opening_target_not_pristine") as raised:
        s.run(tmp_path / "r1.progress", budget=pause.BudgetPolicy(36000, 5, 34.0))
    assert raised.value.receipt["held"] == [] and "seal" not in s.events and s.seals == 0


def test_l5_a_refusal_that_is_not_an_operational_hold_still_aborts_for_a_replan(monkeypatch, tmp_path) -> None:
    s = Timed(monkeypatch, dual="off")
    s.hold_on = {"p03": (BillingRuleViolation, "opening_manifest_blocked")}  # not in HOLD_CODES
    with pytest.raises(cli.OperatorRefusal, match=r"import_refused:billing\.opening_manifest_blocked") as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    assert (
        raised.value.receipt["held"] == [] and "seal" not in s.events and raised.value.receipt["outcome"] == "refused"
    )


def test_l5_admit_holds_resolves_every_held_item_post_seal_and_f7_passes_only_after(monkeypatch, tmp_path):
    s, log1, _receipt = _held_run(monkeypatch, tmp_path)
    assert s.f7_check() == ["held_unresolved:2"]  # F7 refuses while unresolved
    s.window.dual_control = "off"
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "holds_resolved" and out["pending_at_start"] == 2 and out["f7_problems"] == []
    # pending holds are admitted in ACCOUNT-id order (the sorted hold list), not partition-key order
    assert [h["partition"] for h in out["hold_admitted"]] == sorted(("p07", "p12"), key=lambda k: str(s.accounts[k]))
    assert s.f7_check() == []  # ... and passes after
    assert len(s.committed) == 28 and len(s.hold_admitted) == 2  # post-seal admissions are NOT originals
    keys = [c.import_command.idempotency_key for c in s.hold_calls]
    assert all(k.startswith("erp-ar-opening-hold:") for k in keys) and len(set(keys)) == 2
    assert all(
        c.disposition.disposition_digest.startswith("sha256:") and c.maker_ref == "maker-1" for c in s.hold_calls
    )
    assert all(c.approval_request_id is None for c in s.hold_calls)  # dual_control "off": none may be supplied
    assert pause.EXIT_CODES[out["outcome"]] == 0


def test_l5_the_post_seal_step_is_resumable_and_never_re_admits(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    s.hold_commit_error = lost_connection()  # the first hold admission's COMMIT: fate unknown
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    receipt = raised.value.receipt
    assert receipt["outcome"] == "commit_uncertain" and receipt["in_flight"]["status"] == "unknown"
    assert receipt["hold_admitted"] == [] and receipt["in_flight"]["phase"] == "hold_admission"
    s.hold_commit_error = None  # reconcile from the DB: nothing was admitted, so both are still pending
    done = s.run_holds(
        tmp_path / "h2.progress",
        budget=pause.BudgetPolicy(36000, 2, 34.0),
        prior=[log1, tmp_path / "h1.progress"],
        run_id="h2",
    )
    assert done["outcome"] == "holds_resolved" and done["pending_at_start"] == 2
    again = s.run_holds(
        tmp_path / "h3.progress",
        budget=pause.BudgetPolicy(36000, 2, 34.0),
        prior=[log1, tmp_path / "h1.progress", tmp_path / "h2.progress"],
        run_id="h3",
    )
    assert again["outcome"] == "holds_resolved" and again["pending_at_start"] == 0 and again["hold_admitted"] == []


def test_l5_the_held_time_counts_inside_the_budget_measured_and_never_below_34_s(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    first, second = out["projections"][0], out["projections"][1]
    assert first["pending_holds"] == 2 and first["hold_seconds_each"] == 34.0  # the floor/estimate
    assert second["measured_hold_admission_seconds"] == pytest.approx(40.0)  # the first admission was MEASURED
    assert second["pending_holds"] == 1 and second["hold_seconds_each"] == 40.0  # the measured value, above 34 s
    lines_ = [r for r in lines(tmp_path / "h1.progress") if r["kind"] == "hold_admission"]
    assert [r["duration_seconds"] for r in lines_] == [40.0, 40.0]


def test_l5_over_budget_before_the_holds_pauses_with_zero_admissions_and_is_sticky(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    # 28 partitions measured (~255 s) + 2 x 34 s held reserve: 300 s does not fit, 400 s does
    held = s.run_holds(tmp_path / "h1.progress", budget=small(300.0), prior=[log1])
    assert held["outcome"] == "budget_hold" and held["hold_admitted"] == [] and not s.hold_admitted
    assert pause.EXIT_CODES["budget_hold"] == 4
    with pytest.raises(cli.OperatorRefusal, match="budget_hold_recorded"):
        s.run_holds(
            tmp_path / "h2.progress", budget=small(36000.0), prior=[log1, tmp_path / "h1.progress"], run_id="h2"
        )
    assert not s.hold_admitted
    ok = Timed(monkeypatch, dual="off")
    ok.hold_on = {"p07": HOLD_NOT_PRISTINE, "p12": HOLD_CHANGED}
    log = tmp_path / "ok1.progress"
    ok.run(log, budget=pause.BudgetPolicy(36000, 2, 34.0))
    ok.window.dual_control = "off"
    assert ok.run_holds(tmp_path / "ok2.progress", budget=small(400.0), prior=[log])["outcome"] == "holds_resolved"


def test_l5_project_holds_arithmetic() -> None:
    rows = [{"kind": "partition", "duration_seconds": 100.0}, {"kind": "setup_done", "seconds": 10.0}]
    rows += [{"kind": "seal_done", "seconds": 20.0}, {"kind": "hold_admission", "duration_seconds": 50.0}]
    out = pause.project_holds(rows, pending=2, policy=pause.BudgetPolicy(1000, 2, 34.0))
    assert out["hold_seconds_each"] == 50.0 and out["future_hold_seconds"] == 100.0  # measured 50 > the 34 s floor
    assert out["total_seconds"] == pytest.approx(100 + 50 + 20 + 10 + 100) and out["seal_basis"] == "measured"
    unmeasured = pause.project_holds([], pending=1, policy=pause.BudgetPolicy(1000, 1, 34.0))
    assert unmeasured["seal_basis"] == "floor_estimate" and unmeasured["hold_seconds_each"] == 34.0


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ("dual", "hold_admission_needs_approvals_adapter"),
        ("disposition", "hold_disposition_missing"),
        ("unsealed", "window_not_sealed"),
        ("maker", "hold_maker_ref_required"),
    ],
)
def test_l5_admit_holds_refuses_before_any_write(monkeypatch, tmp_path, setup, reason) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "on" if setup == "dual" else "off"
    extra = {}
    if setup == "disposition":
        extra["dispositions"] = {}
    if setup == "unsealed":
        s.seals = 0
    if setup == "maker":
        extra["maker_ref"] = " "
    with pytest.raises(cli.OperatorRefusal, match=reason) as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1], **extra)
    assert raised.value.receipt["outcome"] == "refused" and not s.hold_admitted and not s.hold_calls


def test_l5_post_seal_activity_is_the_named_hold_unresolvable_outcome_not_an_abort(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)

    def activity(db, *, scope, command, authority):
        raise BillingRuleViolation("opening_hold_post_seal_activity", "activity since the seal")

    monkeypatch.setattr(opening_lane, "admit_held_opening_lane_partition", activity)
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "hold_unresolvable" and pause.EXIT_CODES[out["outcome"]] == 9  # by design (A3-2)
    assert {u["partition"] for u in out["unresolvable"]} == {"p07", "p12"} and out["hold_admitted"] == []
    assert not s.hold_admitted and s.f7_check() == ["held_unresolved:2"]  # nothing admitted, F7 keeps refusing


def test_l5_a_billing_refusal_other_than_activity_still_aborts_and_admits_nothing(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)

    def refused(db, *, scope, command, authority):
        raise BillingRuleViolation("opening_hold_not_listed", "partition is not on the sealed hold list")

    monkeypatch.setattr(opening_lane, "admit_held_opening_lane_partition", refused)
    with pytest.raises(cli.OperatorRefusal, match=r"hold_admission_refused:billing\.opening_hold_not_listed") as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert raised.value.receipt["outcome"] == "refused" and raised.value.receipt["hold_admitted"] == []
    assert raised.value.receipt["unresolvable"] == [] and not s.hold_admitted


def test_l5_the_hold_dispositions_file_is_validated(tmp_path) -> None:
    good = {str(uuid5(NAMESPACE_URL, "a")): {"disposition_ref": "doc-1", "disposition_digest": "sha256:" + "ab" * 32}}
    path = tmp_path / "d.json"
    path.write_text(json.dumps(good))
    args = SimpleNamespace(hold_dispositions=path)
    assert cli._hold_dispositions(args) == good
    for bad, reason in (
        ({"not-a-uuid": good[next(iter(good))]}, "hold_dispositions_invalid"),
        ({next(iter(good)): {"disposition_ref": "x", "disposition_digest": "sha256:zz"}}, "hold_dispositions_invalid"),
        ([], "hold_dispositions_invalid"),
    ):
        path.write_text(json.dumps(bad))
        with pytest.raises(cli.OperatorRefusal, match=reason):
            cli._hold_dispositions(args)
    with pytest.raises(cli.OperatorRefusal, match="hold_dispositions_required"):
        cli._hold_dispositions(SimpleNamespace(hold_dispositions=None))
    with pytest.raises(cli.OperatorRefusal, match="hold_dispositions_unreadable"):
        cli._hold_dispositions(SimpleNamespace(hold_dispositions=tmp_path / "missing.json"))


def test_l5_the_admit_holds_command_has_the_same_exit_discipline_and_never_prints_done(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ERP_AR_OPENING_APPLY", "1")
    monkeypatch.setattr(cli, "_run", lambda args: {"kind": "ar-opening-admit-holds", "outcome": "budget_hold"})
    argv = _argv(tmp_path, *BUDGET)
    argv[0] = "admit-holds"
    assert cli.main(argv) == 4
    printed = capsys.readouterr().out
    assert "paused (UNSEALED)" in printed and "done" not in printed
    (tmp_path / "receipt.json").unlink()
    monkeypatch.setattr(
        cli, "_run", lambda args: (_ for _ in ()).throw(cli.OperatorRefusal("x", {"outcome": "refused"}))
    )
    assert cli.main(argv) == 2
    assert json.loads((tmp_path / "receipt.json").read_text())["outcome"] == "refused"


def test_l5_the_hold_admission_privileges_are_named_but_never_granted_by_this_change() -> None:
    from erp_v2.importer import ar_opening_role as role

    assert role.HOLD_ADMISSION_PRIVILEGES == {
        ("table", "mod_billing.opening_hold_admissions", "SELECT"),
        ("table", "mod_billing.opening_hold_admissions", "INSERT"),
    }
    assert not any("opening_hold_admissions" in line for line in role.grant_lines(include_projection=True))
    assert not any(t[1].endswith("opening_hold_admissions") for t in role.expected_privileges(include_projection=True))


def test_nit_f7_checks_each_hold_admissions_request_identity_and_disposition_digest(monkeypatch):
    w, held = _hold_world(monkeypatch)
    w.hold_admissions = (_hold_admission(held),)
    assert w.problems() == []
    w.hold_identity_override[held] = f"erp-ar-opening-hold:other:{held}"  # not THIS plan's hold key
    assert w.problems() == ["hold_request_identity_differs"]
    w.hold_identity_override.clear()
    w.hold_admissions = (_hold_admission(held, digest="not-a-digest"),)
    assert w.problems() == ["hold_disposition_digest_invalid"]


# --- A3-2: the admit-holds route is pristine-only; an active held account is NAMED, never silent ---------------------


def test_a3_2_a_held_account_with_activity_is_a_named_outcome_and_f7_keeps_refusing(monkeypatch, tmp_path):
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    real = s._admit_hold

    def selective(db, *, scope, command, authority):
        if command.import_command.partition.source_account_key == "p07":
            raise BillingRuleViolation("opening_hold_post_seal_activity", "held account has activity since the seal")
        return real(db, scope=scope, command=command, authority=authority)

    monkeypatch.setattr(opening_lane, "admit_held_opening_lane_partition", selective)
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "hold_unresolvable" and pause.EXIT_CODES["hold_unresolvable"] == 9
    assert [u["partition"] for u in out["unresolvable"]] == ["p07"] and out["unresolvable"][0][
        "reason"
    ] == "account_has_activity"
    assert [h["partition"] for h in out["hold_admitted"]] == ["p12"]  # the pristine one is still admitted
    assert s.f7_check() == ["held_unresolved:1"]  # F7 does not pass while the active account is unresolved
    kinds = [r["kind"] for r in lines(tmp_path / "h1.progress")]
    assert kinds.count("hold_unresolvable") == 1 and kinds.count("hold_admission") == 1


def test_a3_2_a_target_that_moved_since_the_plan_is_unresolvable_without_calling_billing(monkeypatch, tmp_path):
    import dotmac_billing

    s, log1, _r = _held_run(monkeypatch, tmp_path)
    monkeypatch.setattr(dotmac_billing, "opening_account_command_digest_v2", lambda command: "ee" * 32)
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "hold_unresolvable" and not s.hold_calls and not s.hold_admitted
    assert {u["reason"] for u in out["unresolvable"]} == {"target_changed_since_plan"}


# --- A3-4: the approved plan receipt is for a resume or admit-holds only; each new import re-derives its digest -----


def test_a3_4_each_new_import_must_reproduce_the_plans_command_digest(monkeypatch, tmp_path) -> None:
    import dotmac_billing

    s = Timed(monkeypatch)
    # the keyed digest (what is stored) stays the plan's; the KEY-LESS one (what the plan bound) now differs
    monkeypatch.setattr(
        dotmac_billing, "opening_account_command_digest_v2", lambda c: "dd" * 32 if c.idempotency_key else "ee" * 32
    )
    with pytest.raises(cli.OperatorRefusal, match="partition_digest_differs_from_plan") as raised:
        s.run(tmp_path / "r1.progress", budget=policy(36000))
    assert not s.imports() and raised.value.receipt["admitted"] == []


def _plan_pair():
    approved = {
        "plan_sha256": "aa" * 32,
        "command_digests": {"a": "d1", "b": "d2"},
        "manifest_fingerprint": FINGERPRINT,
        "gl_attribution_sha256": "gg",
        "params": {"cutoff": "2026-11-20"},
        "variances": [],
        "manifest_blockers": [],
        "partition_blockers": [],
        "preview_ok": True,
        "dual_control": "off",
        "budget": {"x": 1},
    }
    rebuilt = {**approved, "plan_sha256": "bb" * 32, "command_digests": {"a": "moved", "b": "d2"}, "budget": None}
    return rebuilt, approved


def test_a3_4_the_plan_file_is_only_for_a_resume_or_admit_holds() -> None:
    rebuilt, approved = _plan_pair()
    with pytest.raises(cli.OperatorRefusal, match="plan_file_only_for_a_resume"):  # a first apply: no window yet
        cli._adopt_approved_plan(rebuilt, approved, command="apply", window_exists=False, committed_keys=set())
    assert (
        cli._adopt_approved_plan(rebuilt, approved, command="apply", window_exists=True, committed_keys={"a"})
        is approved
    )
    assert cli._adopt_approved_plan(rebuilt, approved, command="admit-holds", window_exists=True, committed_keys=set())


@pytest.mark.parametrize(
    "field", ["gl_attribution_sha256", "params", "manifest_fingerprint", "dual_control", "variances"]
)
def test_a3_4_every_rebuilt_field_but_the_digests_must_equal_the_approved_plan(field) -> None:
    rebuilt, approved = _plan_pair()
    rebuilt[field] = "different" if field != "variances" else [["v"]]
    with pytest.raises(cli.OperatorRefusal, match=rf"plan_drift:.*{field}"):
        cli._adopt_approved_plan(rebuilt, approved, command="apply", window_exists=True, committed_keys={"a"})


def test_a3_4_only_the_blockers_of_committed_partitions_are_forgiven() -> None:
    rebuilt, approved = _plan_pair()
    rebuilt["partition_blockers"] = [["a", "code", 1]]  # a committed partition's blocker (its target moved)
    assert cli._adopt_approved_plan(rebuilt, approved, command="apply", window_exists=True, committed_keys={"a"})
    with pytest.raises(
        cli.OperatorRefusal, match="plan_drift:partition_blockers"
    ):  # a NEW blocker on another partition
        cli._adopt_approved_plan(rebuilt, approved, command="apply", window_exists=True, committed_keys={"z"})
