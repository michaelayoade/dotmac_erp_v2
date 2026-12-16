"""Held-balance C1-C6, unit level (no database): variance stop, F7 additions, REFUSED V6 visibility, held evidence.

Design: c0-held-balance-design.md. Runs wherever `dotmac_billing` imports (hosted CI only). The PG counterparts are in
`test_ar_opening_hold_evidence_pg.py` and `test_ar_opening_pg.py`.
"""

from __future__ import annotations

# ruff: noqa: E501
import json
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from test_ar_opening_apply_scope import Seams
from test_ar_opening_pause_units import (
    DIGEST,
    FINGERPRINT,
    F7World,
    _held_run,
    _hold_admission,
    _plan_file,
    honest_evidence,
)

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer import ar_opening_pause as pause

ROOT = Path(__file__).resolve().parents[1] / "src" / "erp_v2"
LEDGER_LANE = {
    "partition": "p03",
    "currency": "NGN",
    "reason": "stored_balance_difference",
    "basis": "ledger_lane",
    "amount_minor": -550,
    "source_key": "inv-1",
}
MEMO = {**LEDGER_LANE, "basis": "stored_balance"}
BATCH = {**LEDGER_LANE, "partition": None, "basis": "ledger_lane"}


# --- C1: the plan reports every listed variance --------------------------------------------------------------------


def test_p1_every_listed_variance_is_classified_by_what_billing_would_create() -> None:
    got = cli.classify_variances([LEDGER_LANE, MEMO, BATCH])
    assert [v["kind"] for v in got] == ["emits_v6", "memo_or_batch", "memo_or_batch"]
    assert [{k: v for k, v in g.items() if k != "kind"} for g in got] == [LEDGER_LANE, MEMO, BATCH]  # nothing dropped
    assert cli.classify_variances([]) == []
    # FQ3: only the V6-emitting one blocks; memo and batch are itemised exceptions-register items.
    assert cli.blocking_variances([LEDGER_LANE, MEMO, BATCH]) == [{**LEDGER_LANE, "kind": "emits_v6"}]
    assert [v["source_key"] for v in cli.exceptions_register_items([LEDGER_LANE, MEMO, BATCH])] == ["inv-1", "inv-1"]
    assert {v["kind"] for v in cli.exceptions_register_items([LEDGER_LANE, MEMO, BATCH])} == {"memo_or_batch"}


# --- C2: refused before the first write -----------------------------------------------------------------------------


def _no_write(monkeypatch) -> None:
    """Any Session at all is a database write (provisioning is the first one): fail loudly if the CLI opens one."""

    def boom(engine):
        raise AssertionError("a database session was opened before the variance refusal")

    monkeypatch.setattr(cli, "Session", boom)


@pytest.mark.parametrize(
    "extra",
    [
        {"variances": [LEDGER_LANE], "unresolved_variances": cli.classify_variances([LEDGER_LANE])},
        {"plan_ok": False},  # a plan that says it is not ok is never applied, whatever else it carries
        {"unresolved_variances": cli.classify_variances([LEDGER_LANE])},
    ],
    ids=["ledger-lane-partition", "plan-ok-false", "unresolved-only"],
)
def test_p2_apply_refuses_a_listed_variance_before_provisioning_anything(monkeypatch, extra) -> None:
    s = Seams(monkeypatch, dual="on")
    monkeypatch.setattr(cli, "manifest_variances", lambda manifest: list(extra.get("variances", [])))
    s.plan_extra = extra
    _no_write(monkeypatch)  # mutation guard: a check moved after provisioning opens a Session and fails here
    with pytest.raises(cli.OperatorRefusal, match="opening_variances_unresolved") as raised:
        s.apply()
    assert raised.value.receipt["outcome"] == "refused" and raised.value.receipt["admitted"] == []
    assert s.events == [] and s.calls == [] and s.committed == {} and s.seals == 0  # nothing imported, nothing sealed


@pytest.mark.parametrize("variance", [MEMO, BATCH], ids=["memo", "batch"])
def test_fq3_memo_and_batch_variances_do_not_block_apply_and_are_itemised_in_the_receipt(monkeypatch, variance) -> None:
    s = Seams(monkeypatch, dual="on", variances=[variance])  # the sha binds the variance; the sha check is not loosened
    monkeypatch.setattr(cli, "manifest_variances", lambda manifest: [variance])
    s.plan_extra = {"unresolved_variances": [], "plan_ok": True}
    receipt = s.apply()
    assert receipt["sealed"] is True and s.seals == 1
    assert receipt["exceptions_register_items"] == [{**variance, "kind": "memo_or_batch"}]


@pytest.mark.parametrize(
    ("variance", "blocks"),
    [
        (LEDGER_LANE, True),  # a18: ledger_lane at partition level emits V6
        ({**LEDGER_LANE, "basis": "some_future_basis"}, True),  # unknown basis at partition level: fail closed
        ({**LEDGER_LANE, "basis": ""}, True),
        ({**LEDGER_LANE, "basis": None}, True),
        ({**LEDGER_LANE, "basis": "document_residual"}, False),
        ({**LEDGER_LANE, "basis": "stored_balance"}, False),
        ({**LEDGER_LANE, "basis": "rebuild"}, False),
        (BATCH, False),  # batch level (no partition) emits no V6
        ({**BATCH, "basis": "some_future_basis"}, False),
    ],
    ids=[
        "ledger-lane",
        "unknown",
        "empty",
        "none",
        "document-residual",
        "stored-balance",
        "rebuild",
        "batch",
        "batch-unknown",
    ],
)
def test_l1_variance_emits_v6_pins_the_a18_rule_and_fails_closed(variance, blocks) -> None:
    assert pause.variance_emits_v6(variance) is blocks
    assert [v["kind"] for v in cli.classify_variances([variance])] == ["emits_v6" if blocks else "memo_or_batch"]


def test_fq3_a_stored_kind_is_never_trusted_a_v6_variance_relabelled_memo_still_blocks() -> None:
    relabelled = {**LEDGER_LANE, "kind": "memo_or_batch"}
    with pytest.raises(cli.OperatorRefusal, match="opening_variances_unresolved"):
        cli.require_no_unresolved_variances({"variances": [relabelled], "unresolved_variances": [relabelled]})
    cli.require_no_unresolved_variances({"variances": [MEMO, BATCH], "unresolved_variances": [], "plan_ok": True})


def test_fq4_nothing_resolves_or_edits_a_variance_only_a_rebuilt_plan_does(monkeypatch) -> None:
    # (a) no operator surface: the CLI has no option that waives, accepts, resolves or edits a variance or a plan
    source = (ROOT / "importer" / "ar_opening_cli.py").read_text()
    flags = set(re.findall(r'add_argument\(\s*"(--[a-z0-9-]+)"', source))
    assert flags, "flag scan found nothing: the test would pass vacuously"
    assert not {f for f in flags if re.search(r"resolv|waive|accept|allow-variance|ignore-variance|edit-plan", f)}, (
        flags
    )
    # (b) an edited plan (variances dropped to look clean) is refused: the plan must equal the manifest's own variances
    s = Seams(monkeypatch, dual="on")
    monkeypatch.setattr(cli, "manifest_variances", lambda manifest: [LEDGER_LANE])
    s.plan_extra = {"variances": [], "unresolved_variances": [], "plan_ok": True}
    _no_write(monkeypatch)
    with pytest.raises(cli.OperatorRefusal) as raised:
        s.apply()
    assert raised.value.reason in {"variances_not_listed_in_plan", "plan_sha_not_self_consistent"}
    assert s.events == [] and s.calls == [] and s.seals == 0


def test_p2_a_clean_plan_still_applies(monkeypatch) -> None:
    s = Seams(monkeypatch, dual="on")
    s.plan_extra = {"unresolved_variances": [], "plan_ok": True}
    receipt = s.apply()
    assert receipt["sealed"] is True and s.seals == 1


def test_p3_admit_holds_refuses_a_listed_variance_before_any_admission(monkeypatch, tmp_path) -> None:
    s, log1, _receipt = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    s.plan_extra = {"variances": [LEDGER_LANE], "unresolved_variances": cli.classify_variances([LEDGER_LANE])}
    # a self-consistent plan (the sha binds its variances), so the variance stop is what refuses, not the sha check
    s.plan_extra["plan_sha256"] = cli.plan_sha256(FINGERPRINT, s.digests, [LEDGER_LANE], s.dual, "")
    _no_write(monkeypatch)
    before = list(s.events)
    with pytest.raises(cli.OperatorRefusal, match="opening_variances_unresolved") as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert raised.value.receipt["outcome"] == "refused"
    assert s.events == before and not s.hold_calls and s.hold_admitted == {} and s.hold_evidence == {}


def test_p4_an_approved_plan_made_before_c1_is_plan_drift_on_resume() -> None:
    rebuilt = {"variances": [], "unresolved_variances": [], "plan_ok": True, "partition_blockers": []}
    approved = {"variances": [], "partition_blockers": []}  # no `unresolved_variances`: approved before C1
    with pytest.raises(cli.OperatorRefusal, match="plan_drift:unresolved_variances"):
        cli._adopt_approved_plan(rebuilt, approved, command="admit-holds", window_exists=True, committed_keys=set())
    ok = {**approved, "unresolved_variances": [], "plan_ok": True}
    assert cli._adopt_approved_plan(rebuilt, ok, command="admit-holds", window_exists=True, committed_keys=set()) == ok


def test_p4_plan_ok_may_differ_after_import_like_preview_ok() -> None:
    assert "plan_ok" in cli._PLAN_AFTER_IMPORT and "preview_ok" in cli._PLAN_AFTER_IMPORT


# --- C3: F7 stops on listed variances, REFUSED V6 rows and missing or differing held evidence --------------------------


def test_f1_f7_stops_on_each_new_problem_alone_and_together(monkeypatch) -> None:
    w = F7World(monkeypatch)
    assert w.problems() == []
    assert w.problems(plan_variances=[]) == []
    assert w.problems(plan_variances=[LEDGER_LANE, MEMO]) == [
        "opening_variances_blocking:1"
    ]  # FQ3: memo does not count
    assert w.problems(plan_variances=[MEMO, BATCH]) == []  # FQ3: exceptions-register items never block F7
    w.refused_v6 = [{"fact_id": "f1"}, {"fact_id": "f2"}, {"fact_id": "f3"}]
    assert w.problems() == ["refused_v6_present:3"]
    assert w.problems(plan_variances=[LEDGER_LANE]) == ["opening_variances_blocking:1", "refused_v6_present:3"]


def _admitted_hold(monkeypatch):
    w = F7World(monkeypatch)
    held = w.accounts[2]
    del w.erp[held]
    w.live = w.live[:2]
    w.holds = (UUID(held),)
    w.hold_admissions = (_hold_admission(held),)
    return w, held


def test_f1_held_evidence_missing_is_named_and_counted(monkeypatch) -> None:
    w, _held = _admitted_hold(monkeypatch)
    assert w.problems() == []  # an honest evidence row exists
    w.evidence_override = {}
    assert w.problems() == ["held_evidence_missing:1"]


def test_f1_held_evidence_that_differs_from_the_plan_or_from_billings_admission_is_named(monkeypatch) -> None:
    for over in (
        {"billing_receipt_id": str(uuid5(NAMESPACE_URL, "other-receipt"))},  # not Billing's receipt
        {"window_id": str(UUID(int=9))},  # not this window
        {"plan_sha256": "00" * 32},  # not this plan
        {"manifest_fingerprint": "00" * 32},  # not this manifest
        {"disposition_digest": "sha256:" + "cd" * 32},  # not the reviewed disposition
    ):
        w, held = _admitted_hold(monkeypatch)
        w.evidence_override = {held: honest_evidence(w.hold_admissions[0], **over)}
        assert w.problems() == ["held_evidence_differs"], over
    w, held = _admitted_hold(monkeypatch)  # the plan's own command digest for that account
    assert w.problems(plan_command_digests={held: DIGEST}) == []
    assert w.problems(plan_command_digests={held: "00" * 32}) == ["held_evidence_differs"]
    assert w.problems(plan_command_digests={}) == ["held_evidence_differs"]  # the plan names no digest for it


def test_f1_evidence_on_an_account_that_is_not_an_admitted_hold_differs(monkeypatch) -> None:
    w, held = _admitted_hold(monkeypatch)
    stray = honest_evidence(_hold_admission(w.accounts[0]))
    w.evidence_override = {held: honest_evidence(w.hold_admissions[0]), w.accounts[0]: stray}
    assert w.problems() == ["held_evidence_differs"]  # an ORIGINAL account carrying hold evidence: disjointness broken


def test_f1_a_listed_hold_that_is_unresolved_is_held_unresolved_not_evidence_missing(monkeypatch) -> None:
    w, _held = _admitted_hold(monkeypatch)
    w.hold_admissions = ()  # Billing has not admitted it yet
    assert w.problems() == ["held_unresolved:1"]


@pytest.mark.parametrize("problem", ["opening_variances_blocking:1", "refused_v6_present:1", "held_evidence_missing:1"])
def test_f1_holds_resolved_is_impossible_while_any_of_them_holds(monkeypatch, tmp_path, problem) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    s.f7 = [problem]  # what the DB-only F7 check reports (the fake stands in for the real `f7_problems`)
    with pytest.raises(cli.OperatorRefusal, match="hold_verification_failed") as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert raised.value.receipt["outcome"] == "seal_unverified" and problem in raised.value.receipt["f7_problems"]


# --- C4: REFUSED V6 rows are listed by id and never modified ------------------------------------------------------------


def test_v1_status_lists_refused_v6_rows_by_id_and_stops_require_f7(monkeypatch, tmp_path, capsys) -> None:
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
    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://u@h.invalid/d")  # documentation host
    (tmp_path / "m").write_text("{}")
    plan, sha = _plan_file(tmp_path)
    rows = [
        {
            "fact_id": str(UUID(int=1)),
            "billing_account_id": str(UUID(int=2)),
            "effect_kind": "opening_variance_recorded",
            "reason": "v6_ledger_lane_unmapped",
            "first_seen_at": "2026-12-01T00:00:00+00:00",
        }
    ]
    seen: dict = {}

    def reconcile(db, **kw):
        seen.update(kw)
        n = len(kw["plan_variances"])
        return {"evidence_defect": False, "f7_ready": False, "f7_problems": [f"refused_v6_present:{len(rows)}"], "n": n}

    monkeypatch.setattr(pause, "reconcile", reconcile)
    monkeypatch.setattr(pause, "refused_v6_rows", lambda db, tenant: list(rows))
    base = ["status", "--manifest", str(tmp_path / "m"), "--plan", str(plan), "--approved-plan-sha256", sha]
    assert cli.main([*base, "--require-f7"]) == 7
    out = json.loads(capsys.readouterr().out)
    assert out["refused_v6"] == {"count": 1, "rows": rows}  # ids and codes only
    assert out["opening_variances_blocking"] == 0
    assert seen["plan_variances"] == [] and set(seen["plan_command_digests"]) == set(
        json.loads(plan.read_text())["command_digests"]
    )


def test_v1_no_code_outside_the_mapper_updates_or_deletes_refused_v6_rows() -> None:
    write = re.compile(
        r"(UPDATE\s+(public\.)?(erp_billing_fact_postings|\{POSTINGS_TABLE\})|DELETE\s+FROM\s+(public\.)?"
        r"(erp_billing_fact_postings|\{POSTINGS_TABLE\})|update\(\s*FactPosting|delete\(\s*FactPosting)",
        re.IGNORECASE,
    )
    offenders = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith("migrations/") or rel == "billing_gl/mapper.py":
            continue  # the mapper's own PENDING path, and the e2_0031 trigger itself
        if write.search(path.read_text()):
            offenders.append(rel)
    assert offenders == []
    body = (ROOT / "importer" / "ar_opening_pause.py").read_text()
    assert "def refused_v6_rows" in body and "UPDATE public" not in body and "DELETE FROM public" not in body


# --- C5: the evidence row, same transaction as Billing's hold admission ------------------------------------------------


def test_h1_admit_holds_writes_one_evidence_row_per_admission_in_the_same_transaction(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "holds_resolved"
    assert set(s.hold_evidence) == set(s.hold_admitted) and len(s.hold_evidence) == 2  # committed together
    plan_hash = s.plan_hash
    for account, row in s.hold_evidence.items():
        key = next(k for k, a in s.accounts.items() if str(a) == account)
        index = [p.source_account_key for p in s.partitions].index(key)
        assert row["billing_account_id"] == UUID(account) and row["window_id"] == s.window.window_id
        assert row["billing_receipt_id"] == UUID(s.hold_admitted[account])
        assert row["plan_sha256"] == plan_hash and row["manifest_fingerprint"] == FINGERPRINT
        assert row["plan_command_digest"] == s.digests[account] == row["command_digest"]  # the fake digests alike
        assert row["disposition_digest"].startswith("sha256:")
        assert row["source_account_key"] == key and row["currency"] == "NGN"
        # the manifest's opening amounts of THAT partition, never a position
        assert (row["receivable_minor"], row["credit_minor"]) == (1000 + index, 10 + index)
        assert row["by"] == "maker-1"


def test_h1_a_conflicting_evidence_row_rolls_back_billings_admission_with_it(monkeypatch, tmp_path) -> None:
    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"
    victim = sorted(str(a) for a in s.sealed_command.held_account_ids)[0]
    key = next(k for k, a in s.accounts.items() if str(a) == victim)
    stale = {c: "x" for c in pause.HOLD_EVIDENCE_COLUMNS}
    s.hold_evidence_override = {victim: stale}  # an ON CONFLICT DO NOTHING hit left a different row in place
    with pytest.raises(cli.OperatorRefusal, match="hold_evidence_conflict") as raised:
        s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert raised.value.receipt["outcome"] == "refused"
    assert victim not in s.hold_admitted and victim not in s.hold_evidence, key  # neither row survives


def test_h1_the_evidence_row_is_never_written_when_billing_refuses(monkeypatch, tmp_path) -> None:
    from dotmac_billing import opening_lane
    from dotmac_billing.errors import BillingRuleViolation

    s, log1, _r = _held_run(monkeypatch, tmp_path)
    s.window.dual_control = "off"

    def refuse_all(db, *, scope, command, authority):
        raise BillingRuleViolation("opening_hold_post_seal_activity", "activity since the seal")

    monkeypatch.setattr(opening_lane, "admit_held_opening_lane_partition", refuse_all)
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    assert out["outcome"] == "hold_unresolvable" and s.hold_evidence == {} and s.hold_admitted == {}


def test_h1_the_writer_is_not_asked_for_the_evidence_table() -> None:
    """The INSERT runs after `RESET ROLE` (the operator session), exactly as for the originals: the restricted writer
    has no grant on the evidence table, and the writer's closure is unchanged."""
    from erp_v2.importer import ar_opening_role as role

    body = (ROOT / "importer" / "ar_opening_cli.py").read_text()
    admit = body[body.index("def _admit_holds(") : body.index("def opening_queries_scope")]
    assert admit.index('sa.text("RESET ROLE")') < admit.index("pause.insert_hold_evidence(")
    assert "erp_ar_opening_hold_admissions" not in " ".join(role.grant_lines())
    assert not any("erp_ar_opening_hold_admissions" in t[1] for t in role.expected_privileges(include_projection=True))
    assert not any("erp_ar_opening_hold_admissions" in t[1] for t in role.HOLD_ADMISSION_PRIVILEGES)


def test_h1_the_evidence_amounts_come_from_the_partition_control_and_refuse_when_absent() -> None:
    part = SimpleNamespace(source_account_key="k1", currency="NGN")

    def control(key, receivable, credit):
        return SimpleNamespace(
            partition=SimpleNamespace(source_account_key=key, currency="NGN"),
            collectible_receivable_minor=receivable,
            available_cash_credit_minor=credit,
        )

    manifest = SimpleNamespace(controls=[control("k0", 5, 6), control("k1", 70, 8)])
    assert cli.partition_opening_amounts(manifest, part) == (70, 8)
    with pytest.raises(cli.OperatorRefusal, match="hold_evidence_amounts_unavailable"):
        cli.partition_opening_amounts(SimpleNamespace(controls=[control("k0", 5, 6)]), part)
    with pytest.raises(cli.OperatorRefusal, match="hold_evidence_amounts_unavailable"):
        cli.partition_opening_amounts(SimpleNamespace(controls=[control("k1", 1, 1), control("k1", 2, 2)]), part)


def test_c0_the_ledger_ruling_nothing_here_posts_or_maps_a_held_release() -> None:
    """FQ1 (a): an admitted held balance is CARRIED in the erp.opening 1400 line with no posting. C1-C6 add no mapper
    rule, no journal and no GL builder for it (those are C7, which waits for the a19 reader)."""
    mapper = (ROOT / "billing_gl" / "mapper.py").read_text()
    rules = (ROOT / "billing_gl" / "rules.py").read_text()
    assert "held_release" not in mapper and "held_release" not in rules and "opening_held_release_carried" not in rules
    for name in ("ar_opening_cli.py", "ar_opening_pause.py"):
        body = (ROOT / "importer" / name).read_text()
        assert "post_consequence" not in body and "JournalEntry" not in body


# --- P2: a write to a held account between cutoff and seal is a fence breach; the account stays blocked -------------------


def test_p2_fence_breached_held_account_is_never_admitted_and_never_resolved_in_f7(monkeypatch, tmp_path) -> None:
    from dotmac_billing import opening_lane
    from dotmac_billing.errors import BillingRuleViolation

    s, log1, _r = _held_run(monkeypatch, tmp_path)
    real = s._admit_hold

    def selective(db, *, scope, command, authority):
        if command.import_command.partition.source_account_key == "p07":
            raise BillingRuleViolation("opening_hold_post_seal_activity", "write after cutoff")
        return real(db, scope=scope, command=command, authority=authority)

    monkeypatch.setattr(opening_lane, "admit_held_opening_lane_partition", selective)
    out = s.run_holds(tmp_path / "h1.progress", budget=pause.BudgetPolicy(36000, 2, 34.0), prior=[log1])
    breach = out["unresolvable"]
    assert out["outcome"] == "hold_unresolvable" and out["outcome"] != "holds_resolved"
    assert [b["partition"] for b in breach] == ["p07"]
    assert breach[0]["fence_breach"] is True and breach[0]["disposition"] == "manual_exceptions_review"
    assert "p07" not in [h["partition"] for h in out["hold_admitted"]]  # never admitted
    assert s.f7_check() == ["held_unresolved:1"]  # never resolved: F7 keeps refusing
