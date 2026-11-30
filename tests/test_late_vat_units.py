"""R8 PR-4b pure VAT arithmetic: pro-rata credit shares and the subledger-only absorption (C2). Non-PG."""

from __future__ import annotations

from decimal import Decimal as D
from uuid import uuid4

import pytest

from erp_v2.billing_gl import vat


def test_shares_are_pro_rata_half_even_and_the_last_credit_takes_the_remainder() -> None:
    deferred = {"standard": D("10.00"), "other": D("5.00")}
    first = vat.shares(deferred, D("30.00"), D("100.00"), D("0"), {})
    assert first == {"other": D("1.50"), "standard": D("3.00")}
    second = vat.shares(deferred, D("33.33"), D("100.00"), D("30.00"), first)
    assert second == {"other": D("1.67"), "standard": D("3.33")}
    last = vat.shares(deferred, D("36.67"), D("100.00"), D("63.33"), {t: first[t] + second[t] for t in deferred})
    assert {t: first[t] + second[t] + last[t] for t in deferred} == deferred  # nothing stranded, nothing over


def test_shares_refuse_over_the_note_and_over_the_deferral() -> None:
    with pytest.raises(vat.VatRefused) as e:
        vat.shares({"s": D("10")}, D("60"), D("100"), D("50"), {"s": D("5")})
    assert e.value.code == "late_credit_exceeds_note"
    with pytest.raises(vat.VatRefused) as e:
        vat.shares({"s": D("10")}, D("50"), D("100"), D("10"), {"s": D("9")})  # 5.00 more but only 1.00 is left
    assert e.value.code == "late_credit_exceeds_deferral"
    with pytest.raises(vat.VatRefused):
        vat.shares({"s": D("10")}, D("0"), D("100"), D("0"), {})


def _doc(deferred=D("20.00"), total=D("120.00"), open_=D("120.00"), treatments=("standard",)):
    positions = {
        t: vat.Position(uuid4(), t, "1455", "1440", deferred, deferred) for t in treatments
    }  # R_k starts at D_k
    return vat.DocVat(uuid4(), total, open_, positions, open_)


def test_absorb_reduces_open_and_the_deferral_without_a_current_movement() -> None:
    doc = _doc()
    moves = vat.absorb(doc, {"standard": D("5.00")}, D("30.00"), "late:i1", "closeout:late:i1")
    assert [(m.kind, m.deferral_delta, m.current_delta, m.open_delta, m.carrier) for m in moves] == [
        ("credit_reduce", D("-5.00"), D(0), D("-30.00"), True)
    ]
    vat.apply(doc, moves)
    assert doc.open == D("90.00") and doc.positions["standard"].remaining == D("15.00")
    assert vat.lines(moves, doc) == [
        ("1455", D("-5.00"))
    ]  # the caller writes NO journal line for these (journal_id NULL)


def test_absorb_closes_out_the_leftover_when_open_reaches_zero() -> None:
    doc = _doc()
    moves = vat.absorb(doc, {"standard": D("5.00")}, D("120.00"), "late:i1", "closeout:late:i1")
    assert [m.kind for m in moves] == ["credit_reduce", "closeout"]
    close = moves[1]
    assert (close.deferral_delta, close.current_delta, close.allocation_ref) == (
        D("-15.00"),
        D("15.00"),
        "closeout:late:i1",
    )
    vat.apply(doc, moves)
    assert doc.open == 0 and doc.positions["standard"].remaining == 0
    assert vat.lines((close,), doc) == [("1440", D("15.00")), ("1455", D("-15.00"))]  # Dr 1455 / Cr 1440


def test_absorb_refusals() -> None:
    doc = _doc()
    for taken, amount, code in (
        ({"missing": D("1")}, D("10"), "late_credit_treatment_not_on_target"),
        ({"standard": D("25")}, D("10"), "late_credit_exceeds_deferral"),
        ({"standard": D("1")}, D("130"), "vat_invariant"),
        ({"standard": D("1")}, D("0"), "vat_invariant"),
    ):
        with pytest.raises(vat.VatRefused) as e:
            vat.absorb(doc, taken, amount, "late:i", "closeout:late:i")
        assert e.value.code == code
    assert vat.absorb(
        doc, {"missing": D("0")}, D("10"), "late:i", "closeout:late:i"
    )  # a zero share on a missing treatment is fine


def test_two_treatments_move_by_their_own_share_and_only_the_carrier_moves_open() -> None:
    doc = _doc(treatments=("a_std", "b_other"))
    moves = vat.absorb(doc, {"a_std": D("2"), "b_other": D("3")}, D("50"), "late:i", "closeout:late:i")
    assert [(m.treatment, m.deferral_delta, m.open_delta) for m in moves] == [
        ("a_std", D("-2"), D("-50")),
        ("b_other", D("-3"), D(0)),
    ]
    vat.apply(doc, moves)
    assert doc.open == D("70") and doc.positions["a_std"].remaining == D("18")


def test_a_note_split_into_thirds_of_a_small_deferral_is_never_stranded_by_rounding() -> None:
    """L2 probe: deferred 0.05, note 1.00, credits 0.30 + 0.30 + 0.30 + 0.10. Per-increment rounding gave 0.02, 0.02 and
    then refused the third credit; cumulative rounding never does."""
    deferred = {"s": D("0.05")}
    prior_amount, prior = D(0), {"s": D(0)}
    taken = []
    for amount in (D("0.30"), D("0.30"), D("0.30"), D("0.10")):
        share = vat.shares(deferred, amount, D("1.00"), prior_amount, prior)["s"]
        taken.append(share)
        prior_amount, prior = prior_amount + amount, {"s": prior["s"] + share}
    assert taken == [D("0.02"), D("0.01"), D("0.01"), D("0.01")] and sum(taken) == D("0.05")


def test_the_cumulative_shares_do_not_depend_on_how_the_note_was_split() -> None:
    deferred = {"s": D("7.50"), "t": D("2.50")}
    whole = vat.shares(deferred, D("107.50"), D("107.50"), D(0), {})
    for parts in ((D("50.00"), D("57.50")), (D("1.00"), D("33.33"), D("73.17")), (D("107.49"), D("0.01"))):
        prior_amount, prior = D(0), {}
        for amount in parts:
            share = vat.shares(deferred, amount, D("107.50"), prior_amount, prior)
            prior_amount += amount
            prior = {t: prior.get(t, D(0)) + share[t] for t in deferred}
            assert all(prior[t] <= deferred[t] for t in deferred)  # never above the note's deferral, at any step
        assert prior == whole == deferred
