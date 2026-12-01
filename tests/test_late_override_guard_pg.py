"""R8 G2 on real PostgreSQL: an override may only re-attribute within its key and deferral account.

Hosted CI only (ERP_TEST_POSTGRES_URL). Every refusal is made before any write (plan, apply re-derived in its own
transaction, and the debit and credit previews from the basis rows). A valid override ties and closes out.
"""

from __future__ import annotations

# ruff: noqa: E501
import json
from decimal import Decimal as D
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session
from test_ar_opening_pg import (  # noqa: F401  (hosted-Postgres fixtures)
    _app_admin_provision_grants,
    _apply,
    _plan,
    _world,
)
from test_billing_gl_pg import _registries, configure  # noqa: F401  (setting registries)
from test_holdings_a13_opening_pg import _post
from test_late_bases_units import refused as ledger_refused
from test_late_items_pg import NS, SHA, Late, _debit_doc
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import late_bases as lb
from erp_v2.billing_gl import vat_tie
from erp_v2.billing_gl.models import LateBasis, LateBasisLoad, LateItemVat, VatPosition
from erp_v2.holdings.errors import HoldingRefused

E = "e" * 64


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def seed(late, rows, *, generation=1, accounts=None, sha=None):
    """rows: (kind, key, treatment, total, tax, journal_1455, remainder|None, deferred|None, e38). One basis load."""
    with Session(late.engine) as db:
        load = LateBasisLoad(
            tenant_id=late.tenant, generation=generation, extract_items_sha256=SHA, late_file_sha256=SHA, residue_sha256=SHA,
            plan_sha256=SHA, installation_id=NS[0], source_system=NS[1], residue_ar_unowned=0,
            residue_reclass_mismatch=0, residue_manual=0, counts={"carried_rows": 0}, loaded_by="t",
        )  # fmt: skip
        db.add(load)
        db.flush()
        for kind, key, treatment, total, tax, journal, remainder, deferred, e38 in rows:
            db.add(
                LateBasis(
                    tenant_id=late.tenant, load_id=load.id, basis_kind=kind, installation_id=NS[0], source_system=NS[1],
                    legacy_key=key, treatment_code=treatment, total=D(total), tax=D(tax), journal_1455=D(journal),
                    remainder=None if remainder is None else D(remainder), deferred=None if deferred is None else D(deferred),
                    deferral_account_id=(accounts or {}).get((key, treatment), late.accounts["1455"]),
                    current_account_id=late.accounts["1440"], e38_reason=e38, finance_override_sha256=sha, legacy_ref=key,
                )
            )  # fmt: skip
        db.commit()


def entry(kind, key, treatment, deferred):
    return {
        "basis_kind": kind, "legacy_key": key, "treatment": treatment, "deferred": D(deferred),
        "evidence_sha256": E, "ref": "FIN-1",
    }  # fmt: skip


def parsed(late, *entries):
    return {"tenant_id": late.tenant, "named_by": "finance", "overrides": list(entries)}


def plan(engine, late, *entries):
    with Session(engine) as db:
        out = lb.plan_override(db, late.tenant, parsed(late, *entries), "a" * 64)
        db.rollback()
    return out


def apply(engine, late, planned):
    with Session(engine) as db:
        out = lb.apply_override(db, late.tenant, planned, operator_ref="finance-a")
        db.commit()
    return out


def refuses_plan(engine, late, code, *entries):
    def run():
        with Session(engine) as db:
            lb.plan_override(db, late.tenant, parsed(late, *entries), "a" * 64)

    ledger_refused(run, code)


def loads_count(engine, late):
    with Session(engine) as db:
        n = len(lb.loads(db, late.tenant))
        db.rollback()
    return n


def tie(engine, late):
    with Session(engine) as db:
        parts, reasons = vat_tie.parts(db, late.tenant), vat_tie.check(db, late.tenant)
        db.rollback()
    return parts, reasons


MULTI = (
    ("late_invoice", "inv-m", "VAT7.5", "107.50", "5.00", "7.50", "7.50", None, "remaining_above_tax"),
    ("late_invoice", "inv-m", "VAT2", "107.50", "2.50", "0.00", "0.00", None, "remaining_above_tax"),
)  # the extract's inconsistent invoice: the whole remainder is on the first row, none on the others


def test_a_multi_treatment_override_that_reattributes_within_its_key_ties_and_closes_out_after_a_credit(engine):
    late = Late(engine)
    seed(late, (
        *MULTI,
        ("credit_note", "cn-m", "VAT7.5", "107.50", "3.00", "3.00", None, "3.00", None),
        ("credit_note", "cn-m", "VAT2", "107.50", "2.00", "2.00", None, "2.00", None),
    ))  # fmt: skip
    _post(engine, late.tenant, late.accounts, "1455", D("-2.50"))  # the legacy GL: 7.50 of invoice less 5.00 of note
    planned = plan(
        engine, late, entry("late_invoice", "inv-m", "VAT7.5", "5.00"), entry("late_invoice", "inv-m", "VAT2", "2.50")
    )
    # information only: the rows moved (VAT7.5 -2.50, VAT2 +2.50) while the key kept what the GL holds
    assert {r["treatment"]: r["override_vs_basis"] for r in planned["rows"]} == {
        "VAT7.5": "-2.500000",
        "VAT2": "2.500000",
    }
    apply(engine, late, planned)
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == [] and parts["override_drift"] == {}
    late.item("gap-m", late.w.k("cust-1"), "107.50")
    late.release("gap-m", late.debit("cust-1", "inv-m", split=(("VAT7.5", "5.00"), ("VAT2", "2.50"))))
    parts, reasons = tie(engine, late)
    assert (
        parts["ok"] and reasons == [] and parts["positions_r"] == D("7.50") and parts["late_invoices_not_admitted"] == 0
    )
    target = late.evidence()[0].document_id
    late.item("gap-m-c", late.w.k("cust-1"), "-107.50")
    late.release("gap-m-c", late.credit("cn-m", target, "107.50", "107.50"))  # closes the target: close-out journal
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == [] and parts["positions_r"] == 0 and parts["gl_net_credit"] == 0
    assert late.remaining(target) == 0


def test_a_credit_note_override_equal_to_its_1455_debit_absorbs_ties_and_closes_out(engine):
    late = Late(engine)
    seed(late, (
        ("late_invoice", "inv-c", "VAT7.5", "107.50", "7.50", "7.50", "7.50", "7.50", None),
        ("credit_note", "cn-o", "VAT7.5", "107.50", "5.00", "3.00", None, None, "credit_note_1455_inconsistent"),
    ))  # fmt: skip
    _post(engine, late.tenant, late.accounts, "1455", D("-4.50"))  # 7.50 of invoice less the note's 3.00 debit
    refuses_plan(
        engine, late, "override_difference_nonzero", entry("credit_note", "cn-o", "VAT7.5", "5.00")
    )  # the tax, not the debit
    apply(engine, late, plan(engine, late, entry("credit_note", "cn-o", "VAT7.5", "3.00")))
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == []
    target = _debit_doc(late, "cust-2", "inv-c", "gap-c-d")
    late.item("gap-c-c", late.w.k("cust-2"), "-107.50")
    late.release("gap-c-c", late.credit("cn-o", target, "107.50", "107.50"))
    (credit,) = [e for e in late.evidence() if e.kind == "credit"]
    assert credit.absorbed == {"VAT7.5": "3.000000"} and credit.closeout_journal_id is not None
    parts, reasons = tie(engine, late)
    assert parts["ok"] and reasons == [] and parts["positions_r"] == 0 and parts["gl_net_credit"] == 0


def test_plan_refuses_a_nonzero_difference_an_incomplete_key_and_a_cross_account_shift(engine):
    late = Late(engine)
    other = uuid4()
    seed(late, MULTI)
    start = loads_count(engine, late)
    # per key: 5.00 + 2.00 = 7.00 against a remainder of 7.50
    refuses_plan(
        engine,
        late,
        "override_difference_nonzero",
        entry("late_invoice", "inv-m", "VAT7.5", "5.00"),
        entry("late_invoice", "inv-m", "VAT2", "2.00"),
    )
    # only one of the key's two E38 rows named
    refuses_plan(engine, late, "override_key_incomplete", entry("late_invoice", "inv-m", "VAT7.5", "5.00"))
    refuses_plan(engine, late, "override_unmatched", entry("late_invoice", "inv-nope", "VAT7.5", "5.00"))
    assert loads_count(engine, late) == start
    shifted = Late(engine)
    seed(shifted, MULTI, accounts={("inv-m", "VAT2"): other})  # the second treatment defers to ANOTHER account
    # the key nets zero (5.00 + 2.50 = 7.50) but account one lost 2.50 and account two gained it
    refuses_plan(
        engine,
        shifted,
        "override_difference_nonzero",
        entry("late_invoice", "inv-m", "VAT7.5", "5.00"),
        entry("late_invoice", "inv-m", "VAT2", "2.50"),
    )


def test_apply_re_derives_the_balance_from_the_rows_not_from_the_plan(engine):
    late = Late(engine)
    seed(late, MULTI)
    planned = plan(
        engine, late, entry("late_invoice", "inv-m", "VAT7.5", "5.00"), entry("late_invoice", "inv-m", "VAT2", "2.50")
    )
    planned["rows"][1]["deferred"] = "2.000000"  # a plan edited after it was derived
    ledger_refused(
        lambda: lb.apply_override(Session(engine), late.tenant, planned, operator_ref="finance-a"),
        "override_difference_nonzero",
    )
    assert loads_count(engine, late) == 1


def _around_the_guard(engine, late, rows):
    """A generation-2 override row written around the loader (as a hand insert or an older loader would have)."""
    seed(late, rows, generation=2, sha=E)


def test_a_debit_release_refuses_before_any_write_when_an_overridden_key_does_not_balance(engine):
    late = Late(engine)
    seed(late, (("late_invoice", "inv-u", "VAT7.5", "107.50", "7.50", "7.50", "7.50", None, "unattributable"),))
    _around_the_guard(
        engine, late, (("late_invoice", "inv-u", "VAT7.5", "107.50", "7.50", "7.50", "7.50", "5.00", None),)
    )
    late.item("gap-u", late.w.k("cust-1"), "107.50")
    state = lambda: (late.journals(), late.count(LateItemVat), late.count(VatPosition))  # noqa: E731
    before = state()
    with pytest.raises(HoldingRefused) as refused:
        late.release("gap-u", late.debit("cust-1", "inv-u"))
    assert refused.value.code == "late_override_difference_nonzero" and state() == before
    parts, reasons = tie(engine, late)  # and the tie names the drift without hiding a tie failure
    assert parts["override_drift"] and "vat_override_difference_nonzero" in reasons and not parts["ok"]


def test_a_credit_release_refuses_before_any_write_when_an_overridden_note_does_not_balance(engine):
    late = Late(engine)
    seed(late, (
        ("late_invoice", "inv-k", "VAT7.5", "107.50", "7.50", "7.50", "7.50", "7.50", None),
        ("credit_note", "cn-k", "VAT7.5", "107.50", "5.00", "3.00", None, None, "credit_note_1455_inconsistent"),
    ))  # fmt: skip
    _around_the_guard(engine, late, (("credit_note", "cn-k", "VAT7.5", "107.50", "5.00", "3.00", None, "5.00", None),))
    target = _debit_doc(late, "cust-2", "inv-k", "gap-k-d")
    late.item("gap-k-c", late.w.k("cust-2"), "-50.00")
    state = lambda: (late.journals(), late.count(LateItemVat))  # noqa: E731
    before = state()
    with pytest.raises(HoldingRefused) as refused:
        late.release("gap-k-c", late.credit("cn-k", target, "50.00", "107.50"))
    assert refused.value.code == "late_override_difference_nonzero" and state() == before


def test_the_cli_plan_writes_nothing_and_its_sha_is_the_one_override_applies(engine, monkeypatch, tmp_path):
    late = Late(engine)
    seed(late, MULTI)
    path = tmp_path / "ov.json"
    path.write_text(json.dumps({
        "version": 1, "tenant_id": str(late.tenant), "named_by": "finance",
        "overrides": [
            {**entry("late_invoice", "inv-m", "VAT7.5", "5.00"), "deferred": "5.00"},
            {**entry("late_invoice", "inv-m", "VAT2", "2.50"), "deferred": "2.50"},
        ],
    }))  # fmt: skip
    monkeypatch.delenv("DATABASE_URL", raising=False)

    def run(action, *extra, env=True):
        # the CLI pops the migration URL on use: set it for every run
        monkeypatch.setenv("MIGRATION_DATABASE_URL", engine.url.render_as_string(hide_password=False))
        (monkeypatch.setenv if env else monkeypatch.delenv)(
            *((lb.APPLY_ENV, "1") if env else (lb.APPLY_ENV,)), **({} if env else {"raising": False})
        )
        receipt = tmp_path / f"r-{uuid4().hex[:8]}.json"
        code = lb.main([action, "--overrides", str(path), "--receipt", str(receipt), *extra])
        return code, json.loads(receipt.read_text()) if receipt.exists() else None

    code, out = run("plan", env=False)
    assert code == 0 and out["action"] == "plan_override" and loads_count(engine, late) == 1  # nothing written
    sha = out["plan_sha256"]
    code, out = run("override", "--approved-plan-sha", "0" * 64, "--operator-ref", "finance-a")
    assert code == 2 and out["refusal"] == "plan_sha_mismatch" and loads_count(engine, late) == 1
    code, out = run("override", "--approved-plan-sha", sha, "--operator-ref", "finance-a", env=False)
    assert (
        code == 2 and out is None and loads_count(engine, late) == 1
    )  # no explicit apply switch: refused before a receipt
    code, out = run("override", "--approved-plan-sha", sha, "--operator-ref", "finance-a")
    assert code == 0 and out["plan_sha256"] == sha and loads_count(engine, late) == 2
    code, out = run("plan", "--late", str(path), env=False)
    assert code == 2 and out["refusal"] == "late_and_overrides_exclusive"
