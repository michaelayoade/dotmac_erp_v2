"""R8 PR-4b: the ``vat-late-bases`` loader's parsing, bindings and plan (no database); PG: test_late_bases_pg."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal as D

import pytest
from test_late_extract_units import estate

from erp_v2.billing_gl import late_bases as lb
from erp_v2.billing_gl import vat_extract as vx
from erp_v2.migration_ledger.common import LedgerRefused, canonical_sha

TREATMENTS = frozenset({"VAT7.5"})


def sealed(mutate=None):
    body, _, report = estate()
    body = {**body, "installation_id": "inst-1", "source_system": "legacy"}
    if mutate:
        mutate(body)
    raw, sha = vx.seal(body)
    residue = report["residue"]
    receipt = {
        "ready": True,
        "residue": residue,
        "residue_sha256": canonical_sha(residue),
        "items_sha256": "1" * 64,
        "late": {"late_file_sha256": hashlib.sha256(raw).hexdigest(), **vx.late_report(body, residue)},
    }
    return raw, sha, receipt


def load(mutate=None, *, receipt_sha=None):
    raw, sha, receipt = sealed(mutate)
    if receipt_sha:
        receipt["late"]["late_file_sha256"] = receipt_sha
    parsed = lb.parse(raw)
    return parsed, sha, lb.parse_receipt(json.dumps(receipt).encode())


def refused(fn, code):
    with pytest.raises(LedgerRefused) as e:
        fn()
    assert e.value.code == code


def test_a_clean_file_binds_plans_and_derives_each_row() -> None:
    parsed, sha, receipt = load()
    planned = lb.plan(parsed, sha, receipt, treatments=TREATMENTS)
    rows = {(r["basis_kind"], r["legacy_key"]): r for r in planned["rows"]}
    assert (
        rows[("late_invoice", "gone")]["deferred"] == "4.000000"
        and rows[("late_invoice", "gone")]["e38_reason"] is None
    )
    assert rows[("credit_note", "cn1")]["deferred"] == "5.000000"
    assert rows[("credit_note", "cn2")]["deferred"] is None
    assert rows[("credit_note", "cn2")]["e38_reason"] == "credit_note_1455_inconsistent"
    assert planned["counts"] == {"rows": 3, "e38": 1, "load": 2} and planned["installation_id"] == "inst-1"
    again = lb.plan(*load(), treatments=TREATMENTS)
    assert again["plan_sha256"] == planned["plan_sha256"]  # deterministic


def test_the_file_must_be_the_one_the_extract_receipted() -> None:
    parsed, sha, receipt = load(receipt_sha="f" * 64)
    refused(lambda: lb.plan(parsed, sha, receipt, treatments=TREATMENTS), "late_file_sha_mismatch")


def test_credit_note_and_invoice_totals_must_tie_to_the_residue() -> None:
    def drop_cn(body):
        body["items"] = [i for i in body["items"] if i["legacy_key"] != "cn1"]

    def shave_remainder(body):
        for item in body["items"]:
            if item["legacy_key"] == "gone":
                item["remainder"] = "3.000000"

    # the receipt carries the file's own sha (so the sha binds) but the residue is the extract's: the totals cannot tie
    parsed, sha, receipt = load(drop_cn)
    refused(lambda: lb.plan(parsed, sha, receipt, treatments=TREATMENTS), "late_credit_notes_untied")
    parsed, sha, receipt = load(shave_remainder)
    refused(lambda: lb.plan(parsed, sha, receipt, treatments=TREATMENTS), "late_invoice_remainders_untied")


def test_a_taxed_treatment_outside_the_settings_refuses_but_a_zero_position_does_not() -> None:
    parsed, sha, receipt = load()
    refused(lambda: lb.plan(parsed, sha, receipt, treatments=frozenset({"other"})), "treatment_not_in_settings")
    from test_billing_gl_vat_extract_units import invoice
    from test_late_extract_units import I1, late, line

    from erp_v2.billing_gl.vat_extract import Invoice

    out, _, report = late(
        [line("INVOICE", "i1", "20.00"), line("INVOICE", "zero", "4.00")],
        {"i1": invoice(), "zero": Invoice("Z", D("40.00"), "NGN", [], [])},
        carried_items=[I1],
    )
    out = {**out, "installation_id": "inst-1", "source_system": "legacy"}
    raw, sha = vx.seal(out)
    residue = report["residue"]
    receipt = {
        "ready": True, "residue": residue, "residue_sha256": canonical_sha(residue), "items_sha256": "1" * 64,
        "late": {"late_file_sha256": sha},
    }  # fmt: skip
    planned = lb.plan(lb.parse(raw), sha, lb.parse_receipt(json.dumps(receipt).encode()), treatments=frozenset())
    (row,) = planned["rows"]
    assert (
        row["treatment"] == "none" and row["tax"] == "0.000000" and row["e38_reason"] == "unattributable"
    )  # a zero-tax invoice holding 1455 is E38


def test_the_receipt_must_be_ready_and_its_residue_hash_to_its_sha() -> None:
    _, _, receipt = sealed()
    refused(lambda: lb.parse_receipt(json.dumps({**receipt, "ready": False}).encode()), "extract_receipt_not_ready")
    refused(
        lambda: lb.parse_receipt(json.dumps({**receipt, "residue_sha256": "0" * 64}).encode()), "residue_sha_mismatch"
    )
    refused(
        lambda: lb.parse_receipt(json.dumps({k: v for k, v in receipt.items() if k != "late"}).encode()),
        "extract_receipt_not_ready",
    )


def test_the_file_parser_is_strict() -> None:
    raw, _, _ = sealed()
    body = json.loads(raw)
    for mutate, code in (
        (lambda b: b.pop("installation_id"), "invalid_late_file"),
        (lambda b: b["items"][0].pop("tax"), "invalid_late_item"),
        (lambda b: b["items"][0].update(basis_kind="other"), "invalid_late_item"),
        (lambda b: b["items"][0].update(finance_override={"deferred": "1"}), "invalid_late_item"),
        (lambda b: b["items"].append(dict(b["items"][0])), "duplicate_late_item"),
        (lambda b: b["items"][0].update(deferral_account=None), "invalid_account"),
        (lambda b: b["items"][0].update(tax=1.5), "json_float_refused"),
    ):
        broken = json.loads(json.dumps(body))
        mutate(broken)
        refused(lambda b=broken: lb.parse(json.dumps(b).encode()), code)


def test_override_parsing_is_strict() -> None:
    tenant = "8a1e8f06-7f3e-4f69-9f5f-111111111111"
    good = {
        "version": 1, "tenant_id": tenant, "named_by": "finance",
        "overrides": [{"basis_kind": "credit_note", "legacy_key": "cn2", "treatment": "VAT7.5", "deferred": "3.00",
                       "evidence_sha256": "a" * 64, "ref": "EVID-9"}],
    }  # fmt: skip
    assert lb.parse_overrides(json.dumps(good).encode())["overrides"][0]["deferred"] == D("3.00")
    for bad in (
        {**good, "overrides": []},
        {**good, "overrides": [{**good["overrides"][0], "basis_kind": "x"}]},
        {**good, "overrides": [good["overrides"][0], good["overrides"][0]]},
        {**good, "overrides": [{**good["overrides"][0], "evidence_sha256": "zz"}]},
    ):
        with pytest.raises(LedgerRefused):
            lb.parse_overrides(json.dumps(bad).encode())
