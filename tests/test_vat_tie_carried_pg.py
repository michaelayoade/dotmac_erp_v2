"""R8 G2c: ``vat-tie`` carries one bounded term for carried rows that have no VAT position (design G2C 2.6).

Hosted CI only (ERP_TEST_POSTGRES_URL). The GL keeps the extract's sealed per-key remainder for a carried document
ERP has no position on (an extract E38, a vat-opening plan-time E38, or an override refused as not zero-difference);
the tie names exactly that sealed figure, fails by name on a drift, and the term leaves it when a position appears.
"""

from __future__ import annotations

# ruff: noqa: E501
import json
from decimal import Decimal as D
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from billing_gl_support import allocate, at, receipt
from dotmac_billing.models import BillingAccount
from sqlalchemy.orm import Session
from test_ar_opening_pg import (  # noqa: F401  (hosted-Postgres fixtures)
    _app_admin_provision_grants,
    _apply,
    _plan,
    _world,
)
from test_billing_gl_pg import _registries, configure, gl, rows, run, seed_billing, world  # noqa: F401
from test_billing_gl_vat_pg import account_and_model, invoice
from test_holdings_a13_opening_pg import _post
from test_late_items_pg import NS, SHA, Late
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import vat_opening, vat_tie
from erp_v2.billing_gl.models import CarriedBasis, LateBasisLoad, VatMovement

E = "e" * 64


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def item(late, ref, tax, *, reclass, treatment="VAT7.5", doc=None, override=None):
    return {
        "document_id": str(doc or uuid4()), "treatment": treatment, "total": "107.50", "tax": tax, "open_initial": "107.50",
        "journal_1455_credit": tax, "reclass": reclass, "deferral_account": str(late.accounts["1455"]),
        "current_account": str(late.accounts["1440"]), "legacy_ref": ref, "finance_override": override,
    }  # fmt: skip


def load_opening(engine, late, items, treatments=("VAT7.5",)):
    """T2: vat-opening for the carried items (the plan-time E38 ones are reported, not loaded)."""
    spec = {"version": 1, "tenant_id": str(late.tenant), "items": items}
    planned = vat_opening.plan(
        vat_opening.parse(json.dumps(spec).encode()),
        "d" * 64,
        check=lambda _item: None,
        treatments=frozenset(treatments),
    )
    with Session(engine) as db:
        vat_opening.apply(db, late.tenant, planned)
        db.commit()
    return planned


def seal(engine, late, rows, *, counts=True):
    """T4 as the loader leaves it: a generation-1 load and one sealed row per carried (key, treatment).
    rows: (item, remainder, deferred|None, e38|None, override sha|None)."""
    with Session(engine) as db:
        load = LateBasisLoad(
            tenant_id=late.tenant, generation=1, extract_items_sha256=SHA, late_file_sha256=SHA, residue_sha256=SHA,
            plan_sha256=SHA, installation_id=NS[0], source_system=NS[1], residue_ar_unowned=0,
            residue_reclass_mismatch=0, residue_manual=0, counts={"carried_rows": len(rows)} if counts else {},
            loaded_by="t",
        )  # fmt: skip
        db.add(load)
        db.flush()
        for it, remainder, deferred, e38, sha in rows:
            db.add(
                CarriedBasis(
                    tenant_id=late.tenant, load_id=load.id, legacy_key=it["legacy_ref"], document_id=UUID(it["document_id"]),
                    treatment_code=it["treatment"], tax=D(it["tax"]), remainder=D(remainder),
                    deferred=None if deferred is None else D(deferred), e38_reason=e38, finance_override_sha256=sha,
                    deferral_account_id=late.accounts["1455"], current_account_id=late.accounts["1440"],
                )
            )  # fmt: skip
        db.commit()


def tie(engine, late):
    with Session(engine) as db:
        out, reasons = vat_tie.parts(db, late.tenant), vat_tie.check(db, late.tenant)
        db.rollback()
    return out, reasons


def test_a_carried_e38_invoice_that_is_not_loaded_is_named_by_its_sealed_remainder_and_a_perturbation_fails(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-10.00"))  # carried A 4.00 + carried B 6.00 in the legacy GL
    a, b = item(late, "A", "4.00", reclass=[]), item(late, "B", "6.00", reclass=None)  # B is unattributable (E38)
    planned = load_opening(engine, late, [a, b])
    assert planned["counts"] == {"load": 1, "e38": 1, "override": 0}
    seal(engine, late, [(a, "4.00", "4.00", None, None), (b, "6.00", None, "unattributable", None)])
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == []
    assert (
        parts["carried_not_loaded"] == D("6.00")
        and parts["carried_not_loaded_count"] == 1
        and parts["positions_r"] == D("4.00")
    )
    _post(engine, late.tenant, late.accounts, "1455", D("-0.01"))
    parts, reasons = tie(engine, late)
    assert not parts["ok"] and reasons == ["vat_deferral_tie_failed"]


def test_a_zero_difference_carried_override_spread_over_a_multi_treatment_key_loads_and_ties(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-8.00"))
    doc = uuid4()
    override = {"deferred": "4.00", "evidence_sha256": E, "ref": "FIN-1"}
    first = item(late, "K", "4.00", reclass=None, treatment="VAT2", doc=doc, override=override)
    second = item(late, "K", "5.00", reclass=None, treatment="VAT7.5", doc=doc, override=override)
    planned = load_opening(engine, late, [first, second], treatments=("VAT7.5", "VAT2"))
    assert planned["counts"] == {"load": 2, "e38": 0, "override": 2}
    # the extract put the whole 8.00 remaining on the first row; Finance re-attributed it 4.00 + 4.00 in one account
    seal(engine, late, [(first, "8.00", "4.00", None, E), (second, "0.00", "4.00", None, E)])
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == [] and parts["positions_r"] == D("8.00") and parts["carried_not_loaded"] == 0
    assert parts["override_drift"] == {}


def test_a_hand_inserted_non_zero_carried_override_is_reported_as_drift_and_fails_the_tie(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-6.00"))
    b = item(late, "B", "6.00", reclass=None, override={"deferred": "5.00", "evidence_sha256": E, "ref": "FIN-1"})
    load_opening(engine, late, [b])  # vat-opening loads the override's own D: 5.00
    seal(engine, late, [(b, "6.00", "5.00", None, E)])  # sealed AROUND the loader's guard: a 1.00 difference
    parts, reasons = tie(engine, late)
    assert not parts["ok"] and "vat_override_difference_nonzero" in reasons and len(parts["override_drift"]) == 1
    assert next(iter(parts["override_drift"].values())) == "-1.000000"  # deferred 5.00 against a 6.00 remainder


def test_a_vat_opening_plan_time_e38_has_no_position_and_the_sealed_remainder_covers_it(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-10.00"))
    a, odd = item(late, "A", "4.00", reclass=[]), item(late, "C", "6.00", reclass=[], treatment="VAT9")
    planned = load_opening(engine, late, [a, odd])  # VAT9 is not a configured treatment: E38 at plan time
    assert planned["e38"] == [
        {
            "document_id": odd["document_id"],
            "treatment": "VAT9",
            "legacy_ref": "C",
            "reason": "treatment_not_in_settings",
        }
    ]
    seal(
        engine, late, [(a, "4.00", "4.00", None, None), (odd, "6.00", "6.00", None, None)]
    )  # loadable by the extract's rule
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == [] and parts["carried_not_loaded"] == D("6.00")


def test_the_term_leaves_the_tie_when_a_position_appears_and_a_pre_g2c_load_fails_by_name(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-6.00"))
    b = item(late, "B", "6.00", reclass=None)
    seal(engine, late, [(b, "6.00", None, "unattributable", None)])
    parts, _ = tie(engine, late)
    assert parts["ok"] and parts["carried_not_loaded"] == D("6.00")
    other = Late(engine)  # a generation-1 load without the carried section
    seal(engine, other, [], counts=False)
    parts, reasons = tie(engine, other)
    assert not parts["ok"] and reasons == ["vat_carried_bases_missing"] and parts["carried_bases_missing"]


def test_the_report_names_counts_and_totals_only_never_a_key_or_a_per_key_amount(engine):
    late = Late(engine)
    _post(engine, late.tenant, late.accounts, "1455", D("-6.00"))
    b = item(late, "SECRET-KEY-77", "6.00", reclass=None)
    seal(engine, late, [(b, "6.00", None, "unattributable", None)])
    with Session(engine) as db:
        report = vat_tie.report(db, late.tenant)
        db.rollback()
    assert report["carried_not_loaded"] == "6.000000" and report["carried_not_loaded_count"] == 1
    assert "SECRET-KEY-77" not in json.dumps(report) and report["override_drift_count"] == 0


def test_after_the_flip_a_payment_on_a_carried_e38_document_blocks_and_writes_nothing(engine):
    """No position was loaded for the document, so the sealed remainder stays the tie's term: a payment on it BLOCKS
    ``vat_position_missing`` and moves no VAT and no GL, which is exactly why the term stays right."""
    env = world(engine, enabled=False)
    acct = account_and_model(engine, env)
    inv = invoice(engine, env, acct, lines=False)
    run(engine, env, enable_once=True)
    with (
        engine.begin() as conn
    ):  # the owner plays the mapper for the carried issue fact (as the opening-loader test does)
        conn.execute(sa.text("ALTER TABLE erp_billing_fact_postings DISABLE TRIGGER erp_billing_fact_postings_guard"))
        conn.execute(
            sa.text(
                "UPDATE erp_billing_fact_postings SET disposition = 'SKIP', reason = 'opening_gl_carried' "
                "WHERE tenant_id = :t AND effect_kind = 'invoice_issued'"
            ),
            {"t": env.tenant_id},
        )
        conn.execute(sa.text("ALTER TABLE erp_billing_fact_postings ENABLE TRIGGER erp_billing_fact_postings_guard"))
    settlement = seed_billing(
        engine, env, lambda db, sc: receipt(db, sc, db.get(BillingAccount, acct), "120.00", when=at(2))
    )
    seed_billing(engine, env, lambda db, sc: allocate(db, sc, settlement, inv, "120.00", when=at(3)))
    configure(engine, env, enabled=True)  # F10: no vat-opening position exists for the document
    run(engine, env)
    blocked = rows(engine, env, disposition="BLOCKED")
    assert blocked and {r.reason for r in blocked} == {"vat_position_missing"}
    with Session(engine) as db:
        assert (
            db.scalar(sa.select(sa.func.count()).select_from(VatMovement).where(VatMovement.tenant_id == env.tenant_id))
            == 0
        )
    bal = gl(engine, env)
    assert bal.get("1455", D(0)) == 0 and bal.get("1440", D(0)) == 0  # the GL is untouched
