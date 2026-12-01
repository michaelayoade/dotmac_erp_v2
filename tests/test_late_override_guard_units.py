"""R8 G2: an override only re-attributes within its key and deferral account (pure)."""

from __future__ import annotations

from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest

from erp_v2.billing_gl import late_bases as lb
from erp_v2.migration_ledger.common import LedgerRefused

A, B = uuid4(), uuid4()


def test_the_basis_is_the_remainder_for_an_invoice_and_the_1455_debit_for_a_note() -> None:
    assert lb.basis_amount("late_invoice", D("7.50"), D("5.00")) == D("7.50")
    assert lb.basis_amount("credit_note", None, D("3.00")) == D("3.00")


def test_a_balanced_key_has_no_difference_even_when_its_rows_shift() -> None:
    rows = [("late_invoice", "i", A, D("5.00"), D("7.50")), ("late_invoice", "i", A, D("2.50"), D("0.00"))]
    assert lb.balance_differences(rows) == {}  # the whole remainder was on row one; the rows differ, the key does not
    lb.refuse_unbalanced(rows, "x")


def test_the_unit_is_key_and_deferral_account_so_a_cross_account_shift_is_refused() -> None:
    rows = [("late_invoice", "i", A, D("5.00"), D("7.50")), ("late_invoice", "i", B, D("2.50"), D("0.00"))]
    # a key-level net is zero, but account A lost 2.50 and B gained it
    assert lb.balance_differences(rows) == {
        ("late_invoice", "i", str(A)): D("-2.50"),
        ("late_invoice", "i", str(B)): D("2.50"),
    }
    with pytest.raises(LedgerRefused) as refused:
        lb.refuse_unbalanced(rows, "override_difference_nonzero")
    assert refused.value.code == "override_difference_nonzero"


def test_a_credit_note_must_equal_its_1455_debit_not_its_tax() -> None:
    assert lb.balance_differences([("credit_note", "cn", A, D("3.00"), D("3.00"))]) == {}
    assert lb.balance_differences([("credit_note", "cn", A, D("5.00"), D("3.00"))]) == {
        ("credit_note", "cn", str(A)): D("2.00")
    }


def test_two_keys_are_balanced_independently() -> None:
    rows = [("late_invoice", "i", A, D("5.00"), D("4.00")), ("late_invoice", "j", A, D("1.00"), D("2.00"))]
    assert set(lb.balance_differences(rows)) == {("late_invoice", "i", str(A)), ("late_invoice", "j", str(A))}


def test_the_balance_input_of_basis_rows_reads_only_overridden_rows() -> None:
    def row(**kw):
        base = {
            "basis_kind": "late_invoice", "legacy_key": "i", "deferral_account_id": A, "deferred": D("5.00"),
            "remainder": D("7.50"), "journal_1455": D("7.50"), "finance_override_sha256": "e" * 64,
        }  # fmt: skip
        return SimpleNamespace(**{**base, **kw})

    assert lb.effective_override_rows([row(), row(finance_override_sha256=None), row(deferred=None)]) == [
        ("late_invoice", "i", A, D("5.00"), D("7.50"))
    ]
    note = row(basis_kind="credit_note", remainder=None, journal_1455=D("3.00"))
    assert lb.effective_override_rows([note]) == [("credit_note", "i", A, D("5.00"), D("3.00"))]
