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
        "snapshot_sha256": "2" * 64,
        "tie": {"carried_remaining": report["tie"]["carried_remaining"]},
        "late": {"late_file_sha256": hashlib.sha256(raw).hexdigest(), **vx.late_report(body, residue)},
    }
    return raw, sha, receipt


def world_of(parsed, *, applied=True):
    """What the database would say about the carried invoices: the links and the loaded opening positions."""
    rows = parsed["carried"]
    return {
        "links": [(r["legacy_key"], r["document_id"]) for r in rows],
        "positions": {
            (r["document_id"], r["treatment"]): r["deferred"] for r in rows if applied and r["deferred"] is not None
        },
    }


def plan(parsed, sha, receipt, treatments=TREATMENTS, world=None):
    return lb.plan(parsed, sha, receipt, treatments=treatments, carried_world=world or world_of(parsed))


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
    planned = plan(parsed, sha, receipt)
    rows = {(r["basis_kind"], r["legacy_key"]): r for r in planned["rows"]}
    assert (
        rows[("late_invoice", "gone")]["deferred"] == "4.000000"
        and rows[("late_invoice", "gone")]["e38_reason"] is None
    )
    assert rows[("credit_note", "cn1")]["deferred"] == "5.000000"
    assert rows[("credit_note", "cn2")]["deferred"] is None
    assert rows[("credit_note", "cn2")]["e38_reason"] == "credit_note_1455_inconsistent"
    assert planned["counts"] == {
        "rows": 3, "e38": 1, "load": 2, "carried_rows": 1, "carried_loaded": 1, "carried_not_loaded": 0,
        "carried_remainder_total": "20.000000",
    }  # fmt: skip
    assert planned["installation_id"] == "inst-1" and len(planned["carried"]) == 1
    again = plan(*load())
    assert again["plan_sha256"] == planned["plan_sha256"]  # deterministic


def test_the_file_must_be_the_one_the_extract_receipted() -> None:
    parsed, sha, receipt = load(receipt_sha="f" * 64)
    refused(lambda: plan(parsed, sha, receipt), "late_file_sha_mismatch")


def test_credit_note_and_invoice_totals_must_tie_to_the_residue() -> None:
    def drop_cn(body):
        body["items"] = [i for i in body["items"] if i["legacy_key"] != "cn1"]

    def shave_remainder(body):
        for item in body["items"]:
            if item["legacy_key"] == "gone":
                item["remainder"] = "3.000000"

    # the receipt carries the file's own sha (so the sha binds) but the residue is the extract's: the totals cannot tie
    parsed, sha, receipt = load(drop_cn)
    refused(lambda: plan(parsed, sha, receipt), "late_credit_notes_untied")
    parsed, sha, receipt = load(shave_remainder)
    refused(lambda: plan(parsed, sha, receipt), "late_invoice_remainders_untied")


def test_a_taxed_treatment_outside_the_settings_refuses_but_a_zero_position_does_not() -> None:
    parsed, sha, receipt = load()
    refused(lambda: plan(parsed, sha, receipt, frozenset({"other"})), "treatment_not_in_settings")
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
        "snapshot_sha256": "2" * 64, "tie": {"carried_remaining": report["tie"]["carried_remaining"]},
        "late": {"late_file_sha256": sha},
    }  # fmt: skip
    parsed = lb.parse(raw)
    planned = plan(parsed, sha, lb.parse_receipt(json.dumps(receipt).encode()), frozenset())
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
    refused(
        lambda: lb.parse_receipt(json.dumps({k: v for k, v in receipt.items() if k != "tie"}).encode()),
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
        (lambda b: b.pop("carried"), "invalid_late_file"),
        (lambda b: b.update(version=1), "invalid_late_file"),  # a v1 file is refused
        (lambda b: b["carried"][0].pop("remainder"), "invalid_carried_row"),
        (lambda b: b["carried"][0].update(deferred=None), "invalid_carried_row"),  # deferred NULL needs an E38 reason
        (lambda b: b["carried"][0].update(deferred="99.000000"), "invalid_carried_row"),  # above the tax
        (lambda b: b["carried"].append(dict(b["carried"][0])), "duplicate_carried_row"),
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


# ----------------------------------------------------------------------------- G2c: the carried binding (pure)


def crow(
    key="k1",
    treatment="VAT7.5",
    *,
    tax="20.00",
    remainder="20.00",
    deferred="20.00",
    e38=None,
    sha=None,
    account=None,
    doc=None,
):
    from uuid import uuid4

    return {
        "legacy_key": key, "document_id": doc or uuid4(), "treatment": treatment, "tax": D(tax),
        "remainder": D(remainder),
        "deferred": None if deferred is None else D(deferred), "e38_reason": e38, "finance_override_sha256": sha,
        "deferral_account": account, "current_account": account,
    }  # fmt: skip


def bound(rows, *, total=None, positions="loadable", links=None):
    receipt = {"carried_remaining": D(total) if total is not None else sum((r["remainder"] for r in rows), D(0))}
    world = {
        "links": links if links is not None else [(r["legacy_key"], r["document_id"]) for r in rows],
        "positions": (
            {(r["document_id"], r["treatment"]): r["deferred"] for r in rows if r["deferred"] is not None}
            if positions == "loadable"
            else dict(positions)
        ),
    }
    return lb.bind_carried(rows, receipt, world)


def test_a_clean_carried_set_counts_loaded_and_not_loaded_rows() -> None:
    ok, e38 = crow("a"), crow("b", remainder="6.00", deferred=None, e38="unattributable")
    out = bound([ok, e38])
    assert out["counts"] == {
        "carried_rows": 2, "carried_loaded": 1, "carried_not_loaded": 1, "carried_remainder_total": "26.000000"
    }  # fmt: skip
    noload = bound([ok, crow("c", deferred="20.00")], positions={(ok["document_id"], "VAT7.5"): D("20.00")})
    assert noload["counts"]["carried_not_loaded"] == 1  # a vat-opening plan-time E38: loadable, but no position


def test_the_carried_set_must_be_exactly_the_sealed_snapshots_and_tie_the_receipt() -> None:
    rows = [crow("a"), crow("b")]
    refused(lambda: bound(rows, links=[(rows[0]["legacy_key"], rows[0]["document_id"])]), "carried_bases_incomplete")
    refused(
        lambda: bound(rows[:1], links=[(r["legacy_key"], r["document_id"]) for r in rows]), "carried_bases_incomplete"
    )
    refused(lambda: bound(rows, total="39.99"), "carried_remainder_total_mismatch")


def test_a_position_must_match_its_row_and_loadable_rows_need_vat_opening_first() -> None:
    row, e38 = crow("a"), crow("b", deferred=None, e38="unattributable")
    stray = (crow("z")["document_id"], "VAT7.5")
    refused(lambda: bound([row], positions={stray: D("1.00")}), "carried_position_unexpected")
    refused(lambda: bound([row], positions={(row["document_id"], "VAT7.5"): D("19.00")}), "carried_position_mismatch")
    refused(lambda: bound([e38], positions={(e38["document_id"], "VAT7.5"): D("20.00")}), "carried_position_mismatch")
    refused(lambda: bound([row], positions={}), "vat_opening_not_applied")
    assert bound([e38], positions={})["counts"]["carried_not_loaded"] == 1  # nothing loadable: no ordering needed


def test_a_carried_override_must_be_a_zero_difference_per_key_and_account() -> None:
    from uuid import uuid4

    a, b = uuid4(), uuid4()
    ev = "e" * 64
    # the whole remainder was on row one; Finance moved it across the key's rows in the SAME account: fine
    bound(
        [
            crow("k", remainder="20.00", deferred="12.00", sha=ev, account=a),
            crow("k", "VAT2", tax="8.00", remainder="0.00", deferred="8.00", sha=ev, account=a),
        ],
        positions={},
    )
    refused(
        lambda: bound([crow("k", remainder="20.00", deferred="5.00", sha=ev, account=a)], positions={}),
        "carried_override_difference_nonzero",
    )
    refused(  # a key-level net of zero hiding a shift between two deferral accounts
        lambda: bound(
            [
                crow("k", remainder="20.00", deferred="12.00", sha=ev, account=a),
                crow("k", "VAT2", tax="8.00", remainder="0.00", deferred="8.00", sha=ev, account=b),
            ],
            positions={},
        ),
        "carried_override_difference_nonzero",
    )
