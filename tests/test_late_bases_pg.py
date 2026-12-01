"""R8 PR-4b: the ``vat-late-bases`` loader on real PostgreSQL, against a REAL sealed AR-opening window (dual_control off).

Hosted CI only (ERP_TEST_POSTGRES_URL). The loader runs as the migration (BYPASSRLS) owner; the runtime role cannot write.
"""

from __future__ import annotations

# ruff: noqa: E501
import json
from decimal import Decimal as D
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.settings_resolver import SettingChangeContext, upsert_by_key
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_ar_opening_pg import (  # noqa: F401  (hosted-Postgres fixtures)
    _app_admin_provision_grants,
    _apply,
    _plan,
    _world,
)
from test_billing_gl_pg import _registries  # noqa: F401  (setting registries)
from test_late_bases_units import refused
from test_late_extract_units import I1, invoice, late, line  # noqa: F401
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import late_bases as lb
from erp_v2.billing_gl import settings, vat_opening
from erp_v2.billing_gl import vat_extract as vx
from erp_v2.billing_gl.models import CarriedBasis, LateBasis, LateBasisLoad, LateItemVat
from erp_v2.migration_ledger.common import canonical_sha

NS = ("legacy-snapshot-1", "legacy-erp")  # the capture of tests/ar_opening_support.capture()


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def sealed_world(engine):
    w = _world(engine)
    plan, oid = _plan(engine, w, "off")
    receipt = _apply(engine, w, plan, oid, dual=False)
    assert receipt["sealed"] and receipt["dual_control"] == "off"
    ctx = SettingChangeContext(reason="test")
    with Session(engine) as db:
        upsert_by_key(
            db, settings.DOMAIN, "tax_accounts",
            {"VAT7.5": {"current": str(uuid4()), "deferral": str(uuid4())}}, tenant_id=w.tenant, changed_by=ctx,
        )  # fmt: skip
        db.commit()
    return w


SNAPSHOT = "b" * 64  # the capture of tests/ar_opening_support


def real_carried(engine, w):
    """The world's carried invoices exactly as the extract reads them (the #72 receipt's receivable bases)."""
    with Session(engine) as db:
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(w.tenant)})
        out = vx.read_carried(db, w.tenant, SNAPSHOT)
        db.rollback()
    return out


def estate_for(carried):
    """The test estate (a late invoice, two credit notes) over the REAL carried invoices, each a clean 20.00 deferral."""
    carried = [vx.Carried(c.invoice_key, c.document_id, D("120.00"), c.currency) for c in carried]  # open <= total
    gl = [line("INVOICE", c.invoice_key, "20.00") for c in carried] + [
        line("INVOICE", "gone", "4.00"),
        line("INVOICE", "cn1", "-5.00"),
        line("INVOICE", "cn2", "-3.00"),
    ]
    invoices = {c.invoice_key: invoice() for c in carried} | {
        "gone": invoice("G", "40.00", "4.00"),
        "cn1": invoice("CN1", "30.00", "5.00"),
        "cn2": invoice("CN2", "30.00", "5.00"),
    }
    return late(gl, invoices, credit_notes={"cn1", "cn2"}, carried_items=carried)


def load_opening(engine, w, items_body):
    """T2: vat-opening loads the carried positions, before the late-bases load."""
    body = {**items_body, "tenant_id": str(w.tenant)}
    planned = vat_opening.plan(
        vat_opening.parse(vx.seal(body)[0]), "d" * 64, check=lambda _item: None, treatments=frozenset({"VAT7.5"})
    )
    with Session(engine) as db:
        vat_opening.apply(db, w.tenant, planned)
        db.commit()
    return planned


def files(engine, w, tmp_path, *, namespace=NS, mutate=None, opening=True):
    carried = real_carried(engine, w)
    out, items_body, report = estate_for(carried)
    if opening:
        load_opening(engine, w, items_body)
    body = {**out, "tenant_id": str(w.tenant), "installation_id": namespace[0], "source_system": namespace[1]}
    if mutate:
        mutate(body)
    raw, sha = vx.seal(body)
    residue = report["residue"]
    receipt = {
        "ready": True, "residue": residue, "residue_sha256": canonical_sha(residue), "items_sha256": "1" * 64,
        "snapshot_sha256": SNAPSHOT, "tie": {"carried_remaining": report["tie"]["carried_remaining"]},
        "late": {"late_file_sha256": sha, **vx.late_report(body, residue)},
    }  # fmt: skip
    late_path, extract = tmp_path / f"late-{uuid4().hex[:6]}.json", tmp_path / f"extract-{uuid4().hex[:6]}.json"
    late_path.write_bytes(raw)
    extract.write_text(json.dumps(receipt))
    return late_path, extract


def cli(engine, monkeypatch, tmp_path, w, action, late, extract, *, sha=None, apply=True):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if apply:
        monkeypatch.setenv(lb.APPLY_ENV, "1")
    else:
        monkeypatch.delenv(lb.APPLY_ENV, raising=False)
    receipt = tmp_path / f"r-{uuid4().hex[:8]}.json"
    argv = [action, "--late", str(late), "--extract-receipt", str(extract), "--receipt", str(receipt)]
    if sha:
        argv += ["--approved-plan-sha", sha, "--operator-ref", "finance-a"]
    code = lb.main(argv)
    return code, json.loads(receipt.read_text()) if receipt.exists() else {}


def test_plan_writes_nothing_then_apply_loads_once_with_the_approved_sha(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    code, planned = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    n = len(real_carried(engine, w))
    assert code == 0 and planned["counts"] == {
        "rows": 3, "e38": 1, "load": 2, "carried_rows": n, "carried_loaded": n, "carried_not_loaded": 0,
        "carried_remainder_total": f"{20 * n}.000000",
    }  # fmt: skip
    with Session(engine) as db:
        assert (
            db.scalar(sa.select(sa.func.count()).select_from(LateBasisLoad).where(LateBasisLoad.tenant_id == w.tenant))
            == 0
        )
    code, bad = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha="0" * 64)
    assert code == 2 and bad["refusal"] == "plan_sha_mismatch"
    code, done = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha=planned["plan_sha256"])
    assert code == 0 and done["written"] == 3 and done["carried_written"] == n
    with Session(engine) as db:
        carried_rows = list(db.scalars(sa.select(CarriedBasis).where(CarriedBasis.tenant_id == w.tenant)))
    assert len(carried_rows) == n and all(D(r.deferred) == D("20") == D(r.remainder) for r in carried_rows)
    with Session(engine) as db:
        (load,) = db.scalars(sa.select(LateBasisLoad).where(LateBasisLoad.tenant_id == w.tenant)).all()
        rows = {
            (r.basis_kind, r.legacy_key): r
            for r in db.scalars(sa.select(LateBasis).where(LateBasis.tenant_id == w.tenant))
        }
    assert (load.generation, load.installation_id, load.source_system, load.loaded_by) == (1, *NS, "finance-a")
    assert load.plan_sha256 == planned["plan_sha256"] and load.residue_ar_unowned == D(0)
    assert D(rows[("late_invoice", "gone")].deferred) == D("4") and rows[("credit_note", "cn2")].deferred is None
    assert rows[("credit_note", "cn2")].e38_reason == "credit_note_1455_inconsistent"
    code, again = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha=planned["plan_sha256"])
    assert code == 2 and again["refusal"] == "late_bases_already_loaded"  # once per tenant


def test_apply_needs_the_explicit_environment_switch(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    code, out = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha="0" * 64, apply=False)
    assert code == 2 and out == {}  # refused before the receipt is even created


def test_the_capture_namespace_must_be_the_sealed_windows(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path, namespace=("other-install", "legacy-erp"))
    code, out = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    assert code == 2 and out["refusal"] == "capture_namespace_mismatch"


def test_a_tampered_file_and_an_unconfigured_treatment_refuse(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    late.write_bytes(late.read_bytes() + b" ")
    code, out = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    assert code == 2 and out["refusal"] == "late_file_sha_mismatch"

    def rename(body):
        for item in body["items"]:
            item["treatment"] = "UNKNOWN" if item["tax"] != "0.000000" else item["treatment"]

    late, extract = files(engine, w, tmp_path, mutate=rename)
    code, out = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    assert code == 2 and out["refusal"] == "treatment_not_in_settings"


def test_the_loader_refuses_after_the_flip_and_the_runtime_role_cannot_write_the_bases(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    _, planned = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO erp_billing_fact_postings (id, tenant_id, fact_id, fact_version, effect_kind, fact_digest, "
                "billing_account_id, occurred_at, disposition, reason) VALUES (gen_random_uuid(), :t, gen_random_uuid(), 1, "
                "'invoice_issued', :d, gen_random_uuid(), now(), 'BLOCKED', 'x')"
            ),
            {"t": w.tenant, "d": "a" * 64},
        )
    code, out = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha=planned["plan_sha256"])
    assert code == 2 and out["refusal"] == "vat_opening_after_flip"
    with engine.connect() as c:
        c.execute(sa.text("SET ROLE app_user"))
        c.execute(sa.text("SELECT set_config('app.current_tenant', :t, false)"), {"t": str(w.tenant)})
        with pytest.raises(DBAPIError, match="permission denied"):
            c.execute(sa.text("INSERT INTO erp_billing_vat_late_basis_loads (id) VALUES (gen_random_uuid())"))
        c.rollback()


def _override_file(tmp_path, tenant, entries):
    path = tmp_path / f"ov-{uuid4().hex[:6]}.json"
    path.write_text(json.dumps({"version": 1, "tenant_id": str(tenant), "named_by": "finance", "overrides": entries}))
    return path


def _override(engine, monkeypatch, tmp_path, w, entries, *, sha=None):
    monkeypatch.setenv("MIGRATION_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(lb.APPLY_ENV, "1")
    receipt = tmp_path / f"r-{uuid4().hex[:8]}.json"
    argv = ["override", "--overrides", str(_override_file(tmp_path, w.tenant, entries)), "--receipt", str(receipt),
            "--approved-plan-sha", sha or "0" * 64, "--operator-ref", "finance-a"]  # fmt: skip
    return lb.main(argv), json.loads(receipt.read_text())


def test_an_override_adds_a_generation_for_an_e38_key_only_and_lookups_take_the_highest(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    _, planned = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha=planned["plan_sha256"])
    entry = {
        "basis_kind": "credit_note",
        "legacy_key": "cn2",
        "treatment": "VAT7.5",
        "deferred": "3.00",
        "evidence_sha256": "e" * 64,
        "ref": "EVID-1",
    }
    # a loadable row cannot be overridden
    code, out = _override(engine, monkeypatch, tmp_path, w, [{**entry, "legacy_key": "cn1"}])
    assert code == 2 and out["refusal"] == "override_on_loadable_item"
    code, out = _override(engine, monkeypatch, tmp_path, w, [{**entry, "deferred": "6.00"}])
    assert code == 2 and out["refusal"] == "override_out_of_range"  # above the note's tax
    code, out = _override(engine, monkeypatch, tmp_path, w, [{**entry, "legacy_key": "nope"}])
    assert code == 2 and out["refusal"] == "override_unmatched"
    # first the plan sha (the apply refuses a wrong sha), then the real one
    code, wrong = _override(engine, monkeypatch, tmp_path, w, [entry])
    assert code == 2 and wrong["refusal"] == "plan_sha_mismatch"
    # the plan sha binds the input sha, so recompute exactly as the CLI does
    path = _override_file(tmp_path, w.tenant, [entry])
    raw = path.read_bytes()
    import hashlib

    with Session(engine) as db:
        sha = lb.plan_override(db, w.tenant, lb.parse_overrides(raw), hashlib.sha256(raw).hexdigest())["plan_sha256"]
        db.rollback()
    receipt = tmp_path / "ovr.json"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv(lb.APPLY_ENV, "1")
    code = lb.main(
        [
            "override",
            "--overrides",
            str(path),
            "--receipt",
            str(receipt),
            "--approved-plan-sha",
            sha,
            "--operator-ref",
            "finance-a",
        ]
    )
    assert code == 0, receipt.read_text()
    with Session(engine) as db:
        assert [x.generation for x in lb.loads(db, w.tenant)] == [1, 2]
        row = lb.effective(db, w.tenant, "credit_note", *NS, "cn2")["VAT7.5"]
        assert D(row.deferred) == D("3.00") and row.e38_reason is None and row.finance_override_sha256 == "e" * 64
        assert lb.effective(db, w.tenant, "credit_note", *NS, "cn1")["VAT7.5"].deferred == D("5.00")
        # once the key is referenced by a recorded late item, it can no longer be overridden
        gen2_id = lb.loads(db, w.tenant)[1].id
        db.rollback()
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO erp_billing_late_item_vat (id, tenant_id, item_id, fact_id, posting_group_id, kind, legacy_key, document_id, "
                "target_document_id, basis_load_id, amount, source_total, absorbed, evidence_sha256) VALUES (gen_random_uuid(), :t, "
                "gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'credit', 'cn2', gen_random_uuid(), gen_random_uuid(), :l, 1, 1, '{}', :s)"
            ),
            {"t": w.tenant, "l": gen2_id, "s": "a" * 64},
        )
    with Session(engine) as db:
        assert lb.key_in_use(db, w.tenant, "credit_note", "cn2") and not lb.key_in_use(
            db, w.tenant, "credit_note", "cn1"
        )
        db.rollback()
    assert LateItemVat is not None
    refused(
        lambda: lb.apply_override(Session(engine), w.tenant, {"generation": 2, "rows": []}, operator_ref="x"),
        "override_plan_stale",
    )


def _refusal(engine, monkeypatch, tmp_path, w, code, **kw):
    late, extract = files(engine, w, tmp_path, **kw)
    got, out = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    assert got == 2 and out["refusal"] == code, out
    with Session(engine) as db:  # a refused plan writes nothing
        assert (
            db.scalar(sa.select(sa.func.count()).select_from(CarriedBasis).where(CarriedBasis.tenant_id == w.tenant))
            == 0
        )


def test_the_carried_binding_refusals_each_refuse_before_any_write(engine, monkeypatch, tmp_path):
    def drop_row(body):
        body["carried"] = body["carried"][1:]

    def skew(body):
        body["carried"][0]["remainder"] = "19.990000"

    def retreat(body):  # the file names another treatment than the one vat-opening loaded
        body["carried"][0]["treatment"] = "OTHER"

    def other_deferral(body):
        body["carried"][0]["deferred"] = "19.000000"

    _refusal(engine, monkeypatch, tmp_path, sealed_world(engine), "carried_bases_incomplete", mutate=drop_row)
    _refusal(engine, monkeypatch, tmp_path, sealed_world(engine), "carried_remainder_total_mismatch", mutate=skew)
    _refusal(engine, monkeypatch, tmp_path, sealed_world(engine), "carried_position_unexpected", mutate=retreat)
    _refusal(engine, monkeypatch, tmp_path, sealed_world(engine), "carried_position_mismatch", mutate=other_deferral)
    _refusal(engine, monkeypatch, tmp_path, sealed_world(engine), "vat_opening_not_applied", opening=False)


def test_vat_opening_refuses_once_the_late_bases_load_has_sealed_the_carried_bases(engine, monkeypatch, tmp_path):
    w = sealed_world(engine)
    late, extract = files(engine, w, tmp_path)
    _, planned = cli(engine, monkeypatch, tmp_path, w, "plan", late, extract, apply=False)
    code, done = cli(engine, monkeypatch, tmp_path, w, "apply", late, extract, sha=planned["plan_sha256"])
    assert code == 0, done
    carried = real_carried(engine, w)
    again = vat_opening.plan(
        vat_opening.parse(vx.seal({**estate_for(carried)[1], "tenant_id": str(w.tenant)})[0]),
        "d" * 64,
        check=lambda _item: None,
        treatments=frozenset({"VAT7.5"}),
    )
    refused(lambda: _opening_apply(engine, w, again), "vat_opening_after_late_bases")


def _opening_apply(engine, w, planned):
    with Session(engine) as db:
        vat_opening.apply(db, w.tenant, planned)
