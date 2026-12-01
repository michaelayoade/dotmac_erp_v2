# ruff: noqa: E501
"""B12 units: the S8 source is three parts; the 2045 file is bound, shaped and checked against the ledger by name.

``_check_s8_attribution`` refuses ``s8_attribution_not_bound`` and ``s8_attribution_invalid`` before it reads the
ledger, so those cases run with no database; the ledger rules are the pure ``check_2045_ledger``. No database.
"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from erp_v2.migration_ledger import attribution_cli as acli
from erp_v2.migration_ledger import attribution_rules as rules
from erp_v2.migration_ledger import gl_attribution as core
from erp_v2.migration_ledger.common import LedgerRefused

D = Decimal
P1, P2 = str(uuid4()), str(uuid4())
J, OTHER = str(uuid4()), str(uuid4())


def att_bytes(**override) -> bytes:
    body = {
        "version": 1, "code": "2045", "currency": "NGN",
        "parties": [{"kind": "employee", "key": P1, "gl": "-30.00"}, {"kind": "employee", "key": P2, "gl": "-70.00"}],
        "held": [], "unattributed": [], "opening_residue": "0.00",
    }  # fmt: skip
    body.update(override)
    return (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()


def s8_for(raw: bytes, **override) -> dict:
    return {"attribution_2045_sha256": hashlib.sha256(raw).hexdigest(), "journal": {"journal_id": J}, **override}


def refused(fn, *args, **kwargs) -> str:
    with pytest.raises(LedgerRefused) as e:
        fn(*args, **kwargs)
    return e.value.code


# --- the S8 source is three parts --------------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["s8_receipt", "s8_fragment", "s8_attribution"])
def test_each_missing_s8_part_names_itself(missing):
    parts = {"s8_receipt": b"{}", "s8_fragment": b"{}", "s8_attribution": b"{}"}
    parts[missing] = None
    sources = acli.Sources(absent=["import_itemised", "unpaid_plan", "settled_plan"], **parts)
    assert refused(sources.require) == f"source_required:{missing}"


def test_absent_s8_covers_all_three_and_a_supplied_part_refuses():
    absent = ["import_itemised", "unpaid_plan", "settled_plan", "s8"]
    acli.Sources(absent=absent).require()
    for part in ("s8_receipt", "s8_fragment", "s8_attribution"):
        assert refused(acli.Sources(absent=absent, **{part: b"{}"}).require) == "absent_source_supplied:s8"


def test_the_manifest_sources_carry_the_attribution_sha():
    raw = att_bytes()
    assert acli.Sources(s8_attribution=raw).sha("s8_attribution") == hashlib.sha256(raw).hexdigest()
    assert "s8_attribution" in acli.S8_PARTS


def test_codes_is_unchanged_and_s8_code_is_2045():
    assert rules.CODES == ("2000", "2040", "1410") and rules.S8_CODE == "2045"


def test_a_sha_argument_that_differs_from_the_file_is_not_bound(tmp_path: Path):
    path = tmp_path / "a.json"
    path.write_bytes(att_bytes())
    good = hashlib.sha256(path.read_bytes()).hexdigest()
    assert acli._bound_attribution(path, good) == path.read_bytes()
    assert refused(acli._bound_attribution, path, "0" * 64) == "s8_attribution_not_bound"
    assert acli._bound_attribution(None, None) is None
    assert refused(acli._bound_attribution, path, None) == "s8_attribution_sha256_required"
    assert refused(acli._bound_attribution, None, good) == "s8_attribution_path_required"


# --- s8_attribution_not_bound ------------------------------------------------------------------------------------


def test_a_file_that_is_not_the_one_the_receipt_sealed_is_not_bound():
    raw = att_bytes()
    edited = att_bytes(
        parties=[{"kind": "employee", "key": P1, "gl": "-31.00"}, {"kind": "employee", "key": P2, "gl": "-70.00"}]
    )
    assert (
        refused(acli._check_s8_attribution, None, uuid4(), s8_for(raw), edited, functional="NGN")
        == "s8_attribution_not_bound"
    )
    assert (
        refused(acli._check_s8_attribution, None, uuid4(), {"journal": {}}, raw, functional="NGN")
        == "s8_attribution_not_bound"
    )


# --- s8_attribution_invalid --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "override",
    [
        {"code": "2040"},
        {"currency": "USD"},
        {
            "held": [
                {
                    "kind": "employee",
                    "key": P1,
                    "class_code": "E37",
                    "reason": "r",
                    "legacy_key": "k",
                    "amount": "-1.00",
                }
            ]
        },
        {"unattributed": [{"journal_id": "j", "amount": "1.00", "shared": False}]},
        {"opening_residue": "0.01"},
        {"parties": [{"kind": "supplier", "key": P1, "gl": "-30.00"}]},
        {"version": 2},
    ],
)
def test_a_wrong_shape_is_invalid(override):
    raw = att_bytes(**override)
    assert (
        refused(acli._check_s8_attribution, None, uuid4(), s8_for(raw), raw, functional="NGN")
        == "s8_attribution_invalid"
    )


def test_not_json_is_invalid():
    raw = b"not json"
    assert (
        refused(acli._check_s8_attribution, None, uuid4(), s8_for(raw), raw, functional="NGN")
        == "s8_attribution_invalid"
    )


# --- the ledger is the control -----------------------------------------------------------------------------------

PARTIES = {P1: D("-30.00"), P2: D("-70.00")}
GOOD = [(J, f"claimant:{P1}", D("-30.00")), (J, f"claimant:{P2}", D("-70.00"))]


def test_a_ledger_that_equals_the_file_passes_and_two_lines_per_claimant_sum():
    acli.check_2045_ledger(GOOD, J, PARTIES, D("-100.00"))
    split = [(J, f"claimant:{P1}", D("-10.00")), (J, f"claimant:{P1}", D("-20.00")), GOOD[1]]
    acli.check_2045_ledger(split, J, PARTIES, D("-100.00"))
    acli.check_2045_ledger([], None, {}, D(0))


def test_a_posting_outside_the_reclass_journal_is_foreign():
    assert (
        refused(acli.check_2045_ledger, [*GOOD, (OTHER, "manual", D("5.00"))], J, PARTIES, D("-95.00"))
        == "attribution_2045_foreign_postings"
    )
    assert refused(acli.check_2045_ledger, GOOD, None, PARTIES, D("-100.00")) == "attribution_2045_foreign_postings"


@pytest.mark.parametrize(
    "lines,parties",
    [
        ([(J, f"claimant:{P1}", D("-70.00")), (J, f"claimant:{P2}", D("-30.00"))], PARTIES),  # swapped amounts
        ([GOOD[0]], PARTIES),  # a file party the ledger lacks
        ([*GOOD, (J, f"claimant:{uuid4()}", D("-1.00"))], PARTIES),  # a ledger claimant the file lacks
        ([*GOOD, (J, "no prefix", D("0.00"))], PARTIES),  # a 2045 line in the journal without the prefix
        ([*GOOD, (J, None, D("0.00"))], PARTIES),
        (GOOD, {P1: D("-30.00")}),
    ],
)
def test_a_party_set_or_amount_difference_refuses(lines, parties):
    assert (
        refused(acli.check_2045_ledger, lines, J, parties, sum((n for *_x, n in lines), D(0)))
        == "attribution_2045_party_mismatch"
    )


def test_the_parties_must_sum_to_the_ledger_net():
    assert refused(acli.check_2045_ledger, GOOD, J, PARTIES, D("-99.00")) == "attribution_2045_gl_mismatch"


# --- code_receipt_from_s8 ----------------------------------------------------------------------------------------


def test_code_receipt_from_s8_carries_the_exact_bytes():
    raw = att_bytes()
    receipt = core.code_receipt_from_s8(raw, json.loads(raw), {"source": "s8", "parties": 2})
    assert receipt.code == "2045" and receipt.raw == raw
    assert receipt.sha256 == hashlib.sha256(raw).hexdigest()
    assert receipt.by_source_type == [] and receipt.flags == [] and receipt.summary == {"source": "s8", "parties": 2}
    manifest = core.build_manifest(
        tenant_scope="a" * 64, capture_date="2026-01-20",
        sources={"legacy_snapshot": "1" * 64, "cutoff_receipt": "2" * 64, "p_attr_receipt": "3" * 64, "s8_attribution": receipt.sha256},
        v2_posted_sha256="c" * 64, receipts={"2045": receipt}, reasons_unclassified={},
    )  # fmt: skip
    assert manifest["codes"]["2045"]["receipt_sha256"] == receipt.sha256 and manifest["codes"]["2045"]["source"] == "s8"
    assert manifest["sources"]["s8_attribution"] == receipt.sha256
