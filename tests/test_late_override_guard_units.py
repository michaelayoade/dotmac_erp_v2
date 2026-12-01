"""R8 G2: the override-vs-remainder difference is named, evidenced and checked (pure)."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from erp_v2.billing_gl import late_bases as lb
from erp_v2.migration_ledger.common import LedgerRefused


def row(**kw):
    base = {
        "basis_kind": "late_invoice", "legacy_key": "inv-1", "treatment_code": "VAT7.5",
        "deferred": D("5.00"), "remainder": D("7.50"),
    }  # fmt: skip
    return SimpleNamespace(**{**base, **kw})


def plan_row(**kw):
    return {
        "basis_kind": "late_invoice", "legacy_key": "inv-1", "treatment": "VAT7.5",
        "deferred": "5.000000", "remainder": "7.500000", **kw,
    }  # fmt: skip


def test_an_invoices_difference_is_deferred_minus_remainder_and_a_note_has_none() -> None:
    assert lb.named_difference("late_invoice", D("5.00"), D("7.50")) == D("-2.50")
    assert lb.named_difference("late_invoice", D("7.50"), D("7.50")) == 0
    assert lb.named_difference("credit_note", D("3.00"), None) is None
    with pytest.raises(LedgerRefused) as refused:
        lb.named_difference("late_invoice", D("5.00"), None)
    assert refused.value.code == "override_difference_unrepresentable"


def test_the_evidence_list_names_each_invoice_row_and_skips_credit_notes() -> None:
    entries = lb.override_entries([plan_row(), plan_row(basis_kind="credit_note", remainder=None, legacy_key="cn")])
    assert entries == [
        {
            "basis_kind": "late_invoice",
            "legacy_key": "inv-1",
            "treatment": "VAT7.5",
            "remainder": "7.500000",
            "deferred": "5.000000",
            "difference": "-2.500000",
        }
    ]


def test_evidence_matches_only_the_exact_named_difference() -> None:
    counts = {"override_differences": lb.override_entries([plan_row()])}
    assert lb.difference_evidenced(row(), counts)
    assert not lb.difference_evidenced(row(), {"override_rows": 1})  # an override load without the evidence
    assert not lb.difference_evidenced(row(), None)
    assert not lb.difference_evidenced(row(deferred=D("6.00")), counts)  # a row that moved since it was named
    assert not lb.difference_evidenced(row(legacy_key="other"), counts)
    wrong = {"override_differences": [{**counts["override_differences"][0], "difference": "-1.000000"}]}
    assert not lb.difference_evidenced(row(), wrong)


def test_only_a_finance_overridden_invoice_is_an_overridden_invoice() -> None:
    assert lb.overridden_invoice(row(finance_override_sha256="e" * 64))
    assert not lb.overridden_invoice(row(finance_override_sha256=None))
    assert not lb.overridden_invoice(row(basis_kind="credit_note", finance_override_sha256="e" * 64))
