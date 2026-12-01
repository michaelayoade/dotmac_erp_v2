"""R8 G2c (review of #93, F3): fixtures for the carried-invoice terms ``vat-tie`` lacks.

Hosted CI only (ERP_TEST_POSTGRES_URL). ``vat-opening`` loads a position only for a loadable carried item, and a
Finance override loads its OWN D. The legacy GL keeps the extract's remaining either way, so ``positions_r`` and the GL
differ by exactly that gap and ``vat_deferral_tie`` fails. These tests pin the CURRENT behaviour (the proof of the
failure) with the named deficit; the fix changes the expectation in the same PR.
"""

from __future__ import annotations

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
from test_late_items_pg import Late
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl import vat_opening, vat_tie


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def item(late, ref, tax, *, reclass, override=None):
    return {
        "document_id": str(uuid4()), "treatment": "VAT7.5", "total": "107.50", "tax": tax, "open_initial": "107.50",
        "journal_1455_credit": tax, "reclass": reclass, "deferral_account": str(late.accounts["1455"]),
        "current_account": str(late.accounts["1440"]), "legacy_ref": ref, "finance_override": override,
    }  # fmt: skip


def load_carried(engine, late, items):
    spec = {"version": 1, "tenant_id": str(late.tenant), "items": items}
    parsed = vat_opening.parse(json.dumps(spec).encode())
    planned = vat_opening.plan(parsed, "d" * 64, check=lambda _item: None, treatments=frozenset({"VAT7.5"}))
    with Session(engine) as db:
        vat_opening.apply(db, late.tenant, planned)
        db.commit()
    return planned


def tie(engine, late):
    with Session(engine) as db:
        out, reasons = vat_tie.parts(db, late.tenant), vat_tie.check(db, late.tenant)
        db.rollback()
    return out, reasons


def test_a_carried_e38_invoice_that_is_not_loaded_leaves_its_remaining_in_the_gl_untied(engine):
    late = Late(engine)
    late.bases()  # the F7 late-bases load with no late rows: the tie is applicable
    _post(engine, late.tenant, late.accounts, "1455", D("-10.00"))  # carried A 4.00 + carried B 6.00 in the legacy GL
    planned = load_carried(
        engine, late, [item(late, "A", "4.00", reclass=[]), item(late, "B", "6.00", reclass=None)]
    )  # B is unattributable (E38): not loaded
    assert planned["counts"] == {"load": 1, "e38": 1, "override": 0}
    parts, reasons = tie(engine, late)
    assert not parts["ok"] and reasons == ["vat_deferral_tie_failed"]  # CURRENT behaviour (F3)
    assert parts["gl_net_credit"] - parts["expected"] == D("6.00")  # exactly B's remaining


def test_a_carried_override_whose_d_differs_from_the_extracts_remaining_leaves_the_difference_untied(engine):
    late = Late(engine)
    late.bases()
    _post(engine, late.tenant, late.accounts, "1455", D("-10.00"))  # B's remaining in the legacy GL is 6.00
    override = {"deferred": "5.00", "evidence_sha256": "e" * 64, "ref": "FIN-1"}
    planned = load_carried(
        engine, late, [item(late, "A", "4.00", reclass=[]), item(late, "B", "6.00", reclass=None, override=override)]
    )
    assert planned["counts"] == {"load": 2, "e38": 0, "override": 1}
    parts, reasons = tie(engine, late)
    assert not parts["ok"] and reasons == ["vat_deferral_tie_failed"]  # CURRENT behaviour (F3)
    assert parts["gl_net_credit"] - parts["expected"] == D("1.00")  # 6.00 held, 5.00 loaded
