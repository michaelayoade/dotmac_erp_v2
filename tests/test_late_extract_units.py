"""R8 PR-4b C1: the sealed late-item basis file the extended extract writes (plan 6A.3). Non-PG."""

from __future__ import annotations

import json
import os
from decimal import Decimal as D

import pytest
from test_billing_gl_vat_extract_units import (  # noqa: F401  (shared fixtures of the carried-item tests)
    CUR,
    DEF,
    TAX,
    TENANT,
    carried,
    derive,
    invoice,
    legacy,
    line,
)

from erp_v2.billing_gl import vat_extract as vx
from erp_v2.migration_ledger.common import LedgerRefused


def late(gl, invoices, *, allocations=(), credit_notes=(), carried_items=None, **kw):
    out: dict = {}
    carried_out: dict = {}
    data = legacy(gl, invoices, allocations, credit_notes)
    gl_total = sum((g.net_credit for g in data.gl), D(0))
    body, report = vx.derive(
        TENANT,
        carried_items if carried_items is not None else [carried("i1", "120.00")],
        data,
        None,
        v2_opening_net_credit=gl_total,
        ap_positions=D(0),
        late_out=out,
        carried_out=carried_out,
        **kw,
    )
    return vx.finalize_late(out, carried_out["rows"], body), body, report


I1 = carried("i1", "120.00")


def estate():
    return late(
        [
            line("INVOICE", "i1", "20.00"),
            line("INVOICE", "gone", "4.00"),  # a non-carried invoice that still holds a remainder
            line("INVOICE", "cn1", "-5.00"),  # a consistent credit note: its 1455 debit equals its tax
            line("INVOICE", "cn2", "-3.00"),  # an inconsistent one: tax 5.00, 1455 debit 3.00
        ],
        {
            "i1": invoice(),
            "gone": invoice("G", "40.00", "4.00"),
            "cn1": invoice("CN1", "30.00", "5.00"),
            "cn2": invoice("CN2", "30.00", "5.00"),
        },
        credit_notes={"cn1", "cn2"},
        carried_items=[I1],
    )


def test_late_invoice_and_credit_note_rows_are_keyed_on_the_legacy_ids() -> None:
    out, _, _ = estate()
    rows = {(r["basis_kind"], r["legacy_key"], r["treatment"]): r for r in out["items"]}
    gone = rows[("late_invoice", "gone", "VAT7.5")]
    assert (gone["tax"], gone["journal_1455"], gone["remainder"], gone["reclass"]) == (
        "4.000000", "4.000000", "4.000000", [],
    )  # fmt: skip
    cn1 = rows[("credit_note", "cn1", "VAT7.5")]
    assert (cn1["tax"], cn1["journal_1455"], cn1["e38_reason"], cn1["remainder"]) == (
        "5.000000",
        "5.000000",
        None,
        None,
    )
    cn2 = rows[("credit_note", "cn2", "VAT7.5")]
    assert cn2["e38_reason"] == "credit_note_1455_inconsistent" and cn2["journal_1455"] == "3.000000"
    assert {r["legacy_key"] for r in out["items"]} == {"gone", "cn1", "cn2"}  # the carried invoice is not a late item


def test_the_late_totals_tie_to_the_existing_residue_without_changing_it() -> None:
    out, body, report = estate()
    summary = vx.late_report(out, report["residue"])
    assert summary["credit_notes"] == 2 and summary["credit_note_1455_debit_total"] == "8.000000"
    assert summary["late_invoices"] == 1 and summary["late_invoice_remainder_total"] == "4.000000"
    assert summary["ties_residue_credit_notes"] and summary["ties_residue_invoice_remainders"]
    # the carried items file and the residue (hence its sha) are byte-identical with and without the late output
    data = legacy(
        [line("INVOICE", "i1", "20.00"), line("INVOICE", "gone", "4.00"), line("INVOICE", "cn1", "-5.00"),
         line("INVOICE", "cn2", "-3.00")],
        {"i1": invoice(), "gone": invoice("G", "40.00", "4.00"), "cn1": invoice("CN1", "30.00", "5.00"),
         "cn2": invoice("CN2", "30.00", "5.00")},
        [],
        {"cn1", "cn2"},
    )  # fmt: skip
    plain_body, plain = derive([I1], data)
    assert vx.seal(plain_body) == vx.seal(body) and plain["residue_sha256"] == report["residue_sha256"]


def test_a_perturbed_total_no_longer_ties() -> None:
    out, _, report = estate()
    out["items"] = [r for r in out["items"] if r["legacy_key"] != "cn1"]
    assert not vx.late_report(out, report["residue"])["ties_residue_credit_notes"]


def test_a_remainder_with_partial_reclass_and_an_inconsistent_invoice() -> None:
    out, _, _ = late(
        [
            line("INVOICE", "i1", "20.00"),
            line("INVOICE", "part", "20.00"),
            line(vx.RECLASS_SOURCE, "p1", "-10.00"),
            line("INVOICE", "odd", "9.00"),  # legacy credit 9.00 but its lines carry 20.00 of tax: inconsistent
        ],
        {"i1": invoice(), "part": invoice("P", "120.00", "20.00"), "odd": invoice("O", "120.00", "20.00")},
        allocations=[("p1", "part", D("60.00"))],
    )
    rows = {r["legacy_key"]: r for r in out["items"]}
    assert rows["part"]["remainder"] == "10.000000" and rows["part"]["reclass"] == ["10.000000"]
    assert rows["odd"]["remainder"] == "9.000000" and rows["odd"]["journal_1455"] == "9.000000"  # the whole credit


def test_the_late_body_is_deterministic_and_a_missing_legacy_invoice_refuses() -> None:
    first, _, _ = estate()
    second, _, _ = estate()
    assert vx.seal(first) == vx.seal(second)
    with pytest.raises(LedgerRefused) as e:
        late([line("INVOICE", "i1", "20.00"), line("INVOICE", "ghost", "4.00")], {"i1": invoice()})
    assert e.value.code == "late_invoice_not_in_legacy"


def test_a_zero_tax_credit_note_is_a_none_row_and_a_note_with_a_debit_but_no_tax_is_e38() -> None:
    out, _, _ = late(
        [line("INVOICE", "i1", "20.00"), line("INVOICE", "cnz", "-2.00")],
        {"i1": invoice(), "cnz": vx.Invoice("CNZ", D("10.00"), "NGN", [], [])},
        credit_notes={"cnz"},
    )
    (row,) = [r for r in out["items"] if r["legacy_key"] == "cnz"]
    assert row["treatment"] == "none" and row["e38_reason"] == "credit_note_1455_inconsistent"
    assert row["journal_1455"] == "2.000000" and row["tax"] == "0.000000"


def test_the_late_file_is_created_0600_and_exclusive(tmp_path) -> None:
    path = tmp_path / "late.json"
    fd = vx._create(path)
    os.close(fd)
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(FileExistsError):
        vx._create(path)
    assert json.loads(json.dumps(estate()[0]))["version"] == vx.LATE_VERSION


def test_carried_remainders_follow_the_late_rule_and_sum_to_the_carried_remaining() -> None:
    inv = carried("i1", "60.00")
    odd = carried("odd", "120.00")
    out, _, report = late(
        [
            line("INVOICE", "i1", "20.00"),
            line(vx.RECLASS_SOURCE, "p1", "-10.00"),
            line("INVOICE", "odd", "9.00"),  # legacy credit 9.00 but 20.00 of tax in its lines: inconsistent
        ],
        {"i1": invoice(), "odd": invoice("O", "120.00", "20.00")},
        allocations=[("p1", "i1", D("60.00"))],
        carried_items=[inv, odd],
    )
    rows = {r["legacy_key"]: r for r in out["carried"]}
    assert rows["i1"]["remainder"] == "10.000000" and rows["i1"]["deferred"] == "10.000000"
    assert rows["odd"]["remainder"] == "9.000000" and rows["odd"]["deferred"] is None  # the whole remaining, E38
    assert rows["odd"]["e38_reason"] == "unattributable" and rows["odd"]["finance_override_sha256"] is None
    assert sum((D(r["remainder"]) for r in out["carried"]), D(0)) == D(report["tie"]["carried_remaining"])
    assert {r["document_id"] for r in out["carried"]} == {str(inv.document_id), str(odd.document_id)}
    assert vx.late_report(out, report["residue"])["carried_e38"] == 1


def test_a_carried_remainder_set_that_does_not_tie_the_carried_remaining_refuses(monkeypatch) -> None:
    real = vx._carried_rows

    def skewed(*args):
        rows = real(*args)
        rows[0] = {**rows[0], "remainder": "0.010000"}
        return rows

    monkeypatch.setattr(vx, "_carried_rows", skewed)
    with pytest.raises(LedgerRefused) as refused:
        estate()
    assert refused.value.code == "carried_remainders_untied"


def test_the_carried_section_leaves_the_items_file_and_the_residue_sha_byte_identical() -> None:
    out, body, report = estate()
    assert "carried" in out and out["version"] == vx.LATE_VERSION == 2
    data = legacy(
        [line("INVOICE", "i1", "20.00"), line("INVOICE", "gone", "4.00"), line("INVOICE", "cn1", "-5.00"),
         line("INVOICE", "cn2", "-3.00")],
        {"i1": invoice(), "gone": invoice("G", "40.00", "4.00"), "cn1": invoice("CN1", "30.00", "5.00"),
         "cn2": invoice("CN2", "30.00", "5.00")},
        [],
        {"cn1", "cn2"},
    )  # fmt: skip
    plain_body, plain = derive([I1], data)  # without any carried or late output requested
    assert vx.seal(plain_body) == vx.seal(body) and plain["residue_sha256"] == report["residue_sha256"]
