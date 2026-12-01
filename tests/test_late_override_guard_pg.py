"""R8 G2 on real PostgreSQL: an invoice override that differs from the remainder is named, released and tied.

Hosted CI only (ERP_TEST_POSTGRES_URL). A release whose override evidence is missing or wrong is refused in preview,
before the item, its VAT rows or any journal is written.
"""

from __future__ import annotations

# ruff: noqa: E501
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
from test_late_items_pg import NS, SHA, Late
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import late_bases as lb
from erp_v2.billing_gl import vat_tie
from erp_v2.billing_gl.models import LateBasis, LateBasisLoad, LateItemVat, VatPosition
from erp_v2.holdings.errors import HoldingRefused

E = "e" * 64


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def override_entry(key, deferred):
    return {
        "basis_kind": "late_invoice", "legacy_key": key, "treatment": "VAT7.5", "deferred": deferred,
        "evidence_sha256": E, "ref": "FIN-1",
    }  # fmt: skip


def planned_override(engine, late, key, deferred):
    parsed = {
        "tenant_id": late.tenant,
        "named_by": "finance",
        "overrides": [{**override_entry(key, D(deferred)), "deferred": D(deferred)}],
    }
    with Session(engine) as db:
        out = lb.plan_override(db, late.tenant, parsed, "a" * 64)
        db.rollback()
    return out


def test_an_override_that_differs_from_the_remainder_is_named_released_and_ties(engine):
    late = Late(engine)
    late.bases(("late_invoice", "inv-o", "VAT7.5", "107.50", "7.50", None, "unattributable"))
    _post(engine, late.tenant, late.accounts, "1455", D("-7.50"))  # the legacy GL still holds the remainder
    planned = planned_override(engine, late, "inv-o", "5.00")
    assert (
        planned["rows"][0]["override_difference"] == "-2.500000" and planned["override_difference_total"] == "-2.500000"
    )
    with Session(engine) as db:
        result = lb.apply_override(db, late.tenant, planned, operator_ref="finance-a")
        db.commit()
    assert (
        result["override_difference_total"] == "-2.500000"
        and result["override_differences"][0]["difference"] == "-2.500000"
    )
    with Session(engine) as db:
        parts = vat_tie.parts(db, late.tenant)
        db.rollback()
    assert parts["ok"] and parts["late_invoices_not_admitted"] == D("7.50") and parts["override_difference"] == 0
    late.item("gap-o", late.w.k("cust-1"), "107.50")
    late.release("gap-o", late.debit("cust-1", "inv-o"))
    with Session(engine) as db:
        parts = vat_tie.parts(db, late.tenant)
        reasons = vat_tie.check(db, late.tenant)
        report = vat_tie.report(db, late.tenant)
        db.rollback()
    assert parts["ok"] and reasons == []
    assert parts["positions_r"] == D("5.00") and parts["gl_net_credit"] == D("7.50")  # unequal without the named term
    assert parts["override_difference"] == D("-2.50") and parts["override_unevidenced"] == 0
    assert report["override_difference"] == "-2.500000"
    (named,) = report["override_difference_rows"]
    assert (
        named["legacy_key"] == "inv-o"
        and named["difference"] == "-2.500000"
        and named["evidenced"]
        and named["evidence_sha256"] == E
    )
    (evidence,) = late.evidence()
    assert evidence.kind == "debit"
    _post(engine, late.tenant, late.accounts, "1455", D("-0.01"))  # a perturbation still fails
    with Session(engine) as db:
        assert vat_tie.check(db, late.tenant) == ["vat_deferral_tie_failed"]
        db.rollback()


def test_an_override_equal_to_the_remainder_ties_with_a_zero_term(engine):
    late = Late(engine)
    late.bases(("late_invoice", "inv-z", "VAT7.5", "107.50", "7.50", None, "unattributable"))
    _post(engine, late.tenant, late.accounts, "1455", D("-7.50"))
    planned = planned_override(engine, late, "inv-z", "7.50")
    assert planned["override_difference_total"] == "0.000000"
    with Session(engine) as db:
        lb.apply_override(db, late.tenant, planned, operator_ref="finance-a")
        db.commit()
    late.item("gap-z", late.w.k("cust-1"), "107.50")
    late.release("gap-z", late.debit("cust-1", "inv-z"))
    with Session(engine) as db:
        parts = vat_tie.parts(db, late.tenant)
        db.rollback()
    assert parts["ok"] and parts["override_difference"] == 0 and parts["positions_r"] == D("7.50")


def test_an_override_apply_refuses_a_plan_whose_difference_is_not_deferred_minus_remainder(engine):
    late = Late(engine)
    late.bases(("late_invoice", "inv-t", "VAT7.5", "107.50", "7.50", None, "unattributable"))
    planned = planned_override(engine, late, "inv-t", "5.00")
    planned["rows"][0]["override_difference"] = "-1.000000"
    ledger_refused(
        lambda: lb.apply_override(Session(engine), late.tenant, planned, operator_ref="finance-a"),
        "override_difference_mismatch",
    )
    with Session(engine) as db:
        assert [x.generation for x in lb.loads(db, late.tenant)] == [1]  # nothing written
        db.rollback()


def _unevidenced_override(engine, late, key, counts):
    """A generation-2 override row as an older loader (no evidence) or a wrong one would have written it."""
    with Session(engine) as db:
        first = lb.loads(db, late.tenant)[0]
        load = LateBasisLoad(
            tenant_id=late.tenant, generation=2, extract_items_sha256=SHA, late_file_sha256=SHA, residue_sha256=SHA,
            plan_sha256=SHA, installation_id=NS[0], source_system=NS[1], residue_ar_unowned=0,
            residue_reclass_mismatch=0, residue_manual=0, counts=counts, loaded_by="t",
        )  # fmt: skip
        db.add(load)
        db.flush()
        base = db.query(LateBasis).filter(LateBasis.tenant_id == late.tenant, LateBasis.legacy_key == key).one()
        db.add(
            LateBasis(
                tenant_id=late.tenant, load_id=load.id, basis_kind="late_invoice", installation_id=NS[0], source_system=NS[1],
                legacy_key=key, treatment_code="VAT7.5", total=base.total, tax=base.tax, journal_1455=base.journal_1455,
                remainder=base.remainder, deferred=D("5.00"), deferral_account_id=base.deferral_account_id,
                current_account_id=base.current_account_id, e38_reason=None, finance_override_sha256=E, legacy_ref=key,
            )
        )  # fmt: skip
        assert first.generation == 1
        db.commit()


@pytest.mark.parametrize(
    "counts",
    [
        {"override_rows": 1},  # the override carries no evidence of its difference
        {
            "override_differences": [
                {
                    "basis_kind": "late_invoice",
                    "legacy_key": "inv-u",
                    "treatment": "VAT7.5",
                    "remainder": "7.500000",
                    "deferred": "5.000000",
                    "difference": "-1.000000",
                }
            ]
        },
    ],
)
def test_a_release_refuses_before_any_write_when_the_overrides_difference_is_not_evidenced(engine, counts):
    late = Late(engine)
    late.bases(("late_invoice", "inv-u", "VAT7.5", "107.50", "7.50", None, "unattributable"))
    _unevidenced_override(engine, late, "inv-u", counts)
    late.item("gap-u", late.w.k("cust-1"), "107.50")
    state = lambda: (late.journals(), late.count(LateItemVat), late.count(VatPosition))  # noqa: E731
    before = state()
    with pytest.raises(HoldingRefused) as refused:
        late.release("gap-u", late.debit("cust-1", "inv-u"))
    assert refused.value.code == "late_override_difference_unevidenced"
    assert state() == before and uuid4() is not None
