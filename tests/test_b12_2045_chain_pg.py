# ruff: noqa: F811
"""B12 on real PostgreSQL: the F5 apply -> H2 (attribution_cli) -> H5 (holdings plan) chain with GL(2045) != 0.

The REAL ``claims_opening`` apply writes the 2045 attribution, the 2040 fragment and the apply receipt; the REAL
producer binds the three, re-derives the 2045 amounts from the posted ledger and lists the exact file in the manifest;
the REAL holdings plan then passes. Tamper cases: an edited file, a forged (file, receipt) pair caught by the ledger
re-derivation, a foreign posting. Hosted CI only (ERP_TEST_POSTGRES_URL).
"""

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from dotmac_accounting.contracts import AccountClass, AccountKind, NormalBalance
from dotmac_accounting.models import Account, AccountCategory
from sqlalchemy.orm import Session
from test_claims_opening_pg import CAPTURE as CLAIMS_CAPTURE
from test_claims_opening_pg import (  # noqa: F401  (hosted-Postgres fixtures and the S8 scene)
    NOW,
    OP,
    REVISION,
    SNAP,
    WINDOW,
    Scene,
    audit_registry,
)
from test_gl_attribution_pg import (
    CAPTURE,
    CUTOFF,
    legacy,  # noqa: F401  (fixture)
    legacy_world,
    post_v2,
    run_produce,
)
from test_holdings_pg import OP_A, billing, make_spec, seed_admissions, seed_gl, seed_register, t1
from test_journals_pg import _registries  # noqa: F401  (hosted-Postgres fixture)
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.claims_opening import core, reclass
from erp_v2.claims_opening.verifier import ClaimOpeningVerifier
from erp_v2.holdings import apply as applying
from erp_v2.holdings import cli as holdings_cli
from erp_v2.holdings import positions
from erp_v2.holdings.errors import HoldingRefused
from erp_v2.migration_ledger import attribution_cli as acli
from erp_v2.migration_ledger.common import LedgerRefused, sha256_bytes

D = Decimal
ALL_ABSENT = ["import_itemised", "unpaid_plan", "settled_plan"]


@pytest.fixture(scope="module")
def engine(_bridge_engine):
    return _bridge_engine


def add_accounts(engine, env):
    with Session(engine) as db:
        cat = db.scalar(
            sa.select(AccountCategory).where(
                AccountCategory.tenant_id == env.tenant_id, AccountCategory.account_class == AccountClass.LIABILITY
            )
        )
        for code in ("2030", "2110", "6000"):
            if code in env.accounts:
                continue
            row = Account(
                tenant_id=env.tenant_id, category_id=cat.id, code=code, name=f"A{code}",
                kind=AccountKind.POSTING, normal_balance=NormalBalance.CREDIT,
            )  # fmt: skip
            db.add(row)
            db.flush()
            env.accounts[code] = row.id
        db.commit()


def f5_apply(scene):
    """The claims apply exactly as ``claims_opening.cli`` does, with the attribution cutoff as the history cutoff."""
    bindings = dict(
        tenant_id=str(scene.env.tenant_id), snapshot_sha256=SNAP, candidate_revision=REVISION,
        cutoff_receipt_sha256="c" * 64, history_cutoff=CUTOFF.isoformat(), operator_ref=OP, expenses_version="x",
    )  # fmt: skip
    source = sa.create_engine(f"sqlite:///{scene.path}")
    try:
        with source.connect() as src:
            src.exec_driver_sql("PRAGMA query_only=1")
            verifier = ClaimOpeningVerifier(src, scene.manifest(), CUTOFF, OP)
            kw = dict(window_id=WINDOW, capture_date=CLAIMS_CAPTURE, bindings=bindings)
            with Session(scene.engine) as db, db.begin():
                plan = core.build_plan(db, src, verifier, scene.env.tenant_id, admitted_at=NOW, **kw)
            with Session(scene.engine) as db, db.begin():
                return core.apply_plan(
                    db, src, verifier, scene.env.tenant_id, reviewed_digest=plan["digest"], now=NOW, **kw
                )
    finally:
        source.dispose()


def chain_env(engine, lg, tmp_path, *, claims=True):
    """The holdings flip scene (T1 posted, 1400 seeded) plus, when ``claims``, three admitted claims of two claimants
    applied by the real F5 apply. Returns (env, f5) where f5 holds the three S8 files' bytes."""
    env = legacy_world(engine, lg)
    add_accounts(engine, env)
    f5 = None
    if claims:
        scene = Scene(engine, env, tmp_path, opening=False)
        e1, e2 = scene.employee(), scene.employee()
        scene.claim(net="100.00", carried="2110", employee=e1)
        scene.claim(net="40.00", carried="2110", employee=e1)
        scene.claim(net="250.00", carried="2110", employee=e2)
        scene.build()
        result = f5_apply(scene)
        assert result["admitted"] == 3
        with Session(engine) as db:
            journal = reclass.posted_reclass(db, env.tenant_id)
            dr_2040 = core.journal_dr(db, env.tenant_id, journal.id, env.accounts["2040"])
        attribution = core.dumps(core.attribution_2045(result["admitted_items"]))
        fragment = core.dumps(core.fragment_2040(result["admitted_items"], result["items"], dr_2040))
        receipt = core.apply_receipt(
            result, mode="apply", attribution_sha256=sha256_bytes(attribution), fragment_sha256=sha256_bytes(fragment)
        )
        f5 = dict(attribution=attribution, fragment=fragment, receipt=receipt, journal_id=str(journal.id))
    seed_admissions(engine, env)
    seed_register(engine, env, [("E35", "partition:C1:NGN", {})])
    seed_gl(engine, env, "1400", D("1530"))
    env.spec_dict = make_spec(tmp_path, tenant=env.tenant_id)
    env.spec = json.dumps({**env.spec_dict, "tenant_id": str(env.tenant_id)}).encode()
    t1(engine, env)
    return env, f5


def sources_of(f5, **changes):
    fields = dict(
        s8_receipt=core.dumps(f5["receipt"]), s8_fragment=f5["fragment"], s8_attribution=f5["attribution"],
        absent=ALL_ABSENT,
    )  # fmt: skip
    return acli.Sources(**{**fields, **changes})


def produce(engine, env, legacy, sources):
    return run_produce(engine, env, legacy, sources, snapshot=SNAP, cutoff=CUTOFF, capture=CAPTURE)


def emit(out, base: Path):
    """``write_outputs`` into ``base/out`` (created here): (shas, out_dir)."""
    (base / "out").mkdir()
    return acli.write_outputs(out, base / "out"), base / "out"


def plan_spec(env, out_dir: Path, *, codes=("2000", "2040", "1410", "2045"), manifest: Path | None = None) -> bytes:
    spec = json.loads(json.dumps(env.spec_dict))

    def ref(path):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    spec["receipts"]["gl_attribution"] = {c: ref(out_dir / f"gl-attribution-{c}-NGN.json") for c in codes}
    spec["receipts"]["gl_attribution_manifest"] = ref(manifest or out_dir / "gl-attribution-manifest.json")
    return json.dumps({**spec, "tenant_id": str(env.tenant_id)}).encode()


def holdings_plan(engine, spec: bytes):
    return applying.run_plan(engine, spec, holdings_cli.load_receipts, billing(), planned_by=OP_A)


def forged_pair(f5, swap=True):
    """Both files rewritten consistently: the two claimants' amounts swapped, the receipt re-sealed to the new sha."""
    body = json.loads(f5["attribution"])
    amounts = [p["gl"] for p in body["parties"]]
    assert len(set(amounts)) == 2
    for party, amount in zip(body["parties"], reversed(amounts), strict=True):
        party["gl"] = amount
    forged = core.dumps(body)
    receipt = {k: v for k, v in f5["receipt"].items() if k != "receipt_sha256"}
    receipt["attribution_2045_sha256"] = sha256_bytes(forged)
    receipt["receipt_sha256"] = core.receipt_sha(receipt)
    return forged, core.dumps(receipt)


# --- 1. the chain ------------------------------------------------------------------------------------------------


def test_b12_1_f5_apply_then_h2_then_the_holdings_plan_passes_with_gl_2045_nonzero(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    with Session(engine) as db:
        gl_2045 = positions.gl_net(db, env.tenant_id, env.accounts["2045"])
    assert gl_2045 == D("-390.00")
    out = produce(engine, env, legacy, sources_of(f5))
    shas, out_dir = emit(out, tmp_path)
    sealed = f5["receipt"]["attribution_2045_sha256"]
    manifest = json.loads((out_dir / "gl-attribution-manifest.json").read_text())
    entry = manifest["codes"]["2045"]
    assert entry["receipt_sha256"] == sealed == shas["2045"] == sha256_bytes(f5["attribution"])
    assert entry["source"] == "s8" and entry["s8_receipt_sha256"] == sha256_bytes(core.dumps(f5["receipt"]))
    assert entry["parties"] == 2 and entry["gl_total"] == "390.00"
    assert entry["owner_sub_parties"] == 2 and entry["party_overlap"] == 2 and entry["flags"] == []
    assert manifest["sources"]["s8_attribution"] == sealed
    assert (out_dir / "gl-attribution-2045-NGN.json").read_bytes() == f5["attribution"]  # the exact bytes
    assert sorted(manifest["codes"]) == ["1410", "2000", "2040", "2045"]

    plan = holdings_plan(engine, plan_spec(env, out_dir))
    assert plan["plan"]["receipts"]["gl_attribution:2045"] == sealed  # bound into the plan sha
    # GL(2045) equals the owner subledger per claimant, so the 2045 holding has nothing to hold
    assert "2045" not in {c["code"] for c in plan["plan"]["codes"]}


# --- 2. tampered file --------------------------------------------------------------------------------------------


def test_b12_2_an_edited_file_is_not_bound_and_nothing_is_written(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    body = json.loads(f5["attribution"])
    body["parties"][0]["gl"] = "-1.00"
    edited = core.dumps(body)
    with pytest.raises(LedgerRefused) as e:
        produce(engine, env, legacy, sources_of(f5, s8_attribution=edited))
    assert e.value.code == "s8_attribution_not_bound"
    assert not (tmp_path / "out").exists()  # nothing was written


# --- 3. forged pair: the ledger is the control -------------------------------------------------------------------


def test_b12_3_a_forged_file_and_receipt_pair_is_caught_by_the_ledger(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    forged, forged_receipt = forged_pair(f5)
    assert forged != f5["attribution"]
    with pytest.raises(LedgerRefused) as e:
        produce(engine, env, legacy, sources_of(f5, s8_attribution=forged, s8_receipt=forged_receipt))
    assert e.value.code == "attribution_2045_party_mismatch"


# --- 4. a foreign posting ----------------------------------------------------------------------------------------


def test_b12_4_a_foreign_posting_on_2045_refuses(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    post_v2(engine, env, date(2026, 1, 15), "2045", D("-5.00"), "manual", "adjustment")
    with pytest.raises(LedgerRefused) as e:
        produce(engine, env, legacy, sources_of(f5))
    assert e.value.code == "attribution_2045_foreign_postings"


# --- 5. holdings regressions (unchanged behaviour) ---------------------------------------------------------------


def test_b12_5_the_holdings_plan_still_refuses_a_missing_manifest_entry_and_a_missing_receipt(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    _shas, out_dir = emit(produce(engine, env, legacy, sources_of(f5)), tmp_path)
    body = json.loads((out_dir / "gl-attribution-manifest.json").read_text())
    del body["codes"]["2045"]  # a manifest from a run without the 2045 entry
    thin = tmp_path / "thin-manifest.json"
    thin.write_text(json.dumps(body))
    with pytest.raises(HoldingRefused) as e:
        holdings_plan(engine, plan_spec(env, out_dir, manifest=thin))
    assert e.value.code == "gl_attribution_not_in_manifest"
    with pytest.raises(HoldingRefused) as e:  # no 2045 in the spec while GL(2045) != 0
        holdings_plan(engine, plan_spec(env, out_dir, codes=("2000", "2040", "1410")))
    assert e.value.code == "gl_attribution_required"  # the detail names 2045


# --- 6. staleness ------------------------------------------------------------------------------------------------


def test_b12_6_a_posting_after_the_manifest_makes_the_plan_refuse_stale(engine, legacy, tmp_path):
    env, f5 = chain_env(engine, legacy, tmp_path)
    _shas, out_dir = emit(produce(engine, env, legacy, sources_of(f5)), tmp_path)
    post_v2(engine, env, date(2026, 1, 16), "1000", D("1.00"), "manual", "adjustment")
    with pytest.raises(HoldingRefused) as e:
        holdings_plan(engine, plan_spec(env, out_dir))
    assert e.value.code == "attribution_manifest_stale"


# --- 7. S8 absent -------------------------------------------------------------------------------------------------


def test_b12_7_s8_absent_needs_gl_2045_zero_and_no_reclass_journal(engine, legacy, tmp_path):
    none_dir, claims_dir = tmp_path / "none", tmp_path / "claims"
    none_dir.mkdir()
    claims_dir.mkdir()
    env, _ = chain_env(engine, legacy, none_dir, claims=False)
    out = produce(engine, env, legacy, acli.Sources(absent=[*ALL_ABSENT, "s8"]))
    assert "2045" not in out["manifest"]["codes"] and out["manifest"]["sources"]["s8_attribution"] is None
    _shas, out_dir = emit(out, none_dir)
    plan = holdings_plan(engine, plan_spec(env, out_dir, codes=("2000", "2040", "1410")))
    assert plan["plan_sha256"] and "gl_attribution:2045" not in plan["plan"]["receipts"]

    env2, _f5 = chain_env(engine, legacy, claims_dir)
    with pytest.raises(LedgerRefused) as e:
        produce(engine, env2, legacy, acli.Sources(absent=[*ALL_ABSENT, "s8"]))
    assert e.value.code == "s8_required_for_2045"
