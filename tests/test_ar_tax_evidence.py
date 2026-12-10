"""F6.3: header-anchored original-document tax evidence, M2 exclusion of v1 document faults, M3 zero allocations.

Documentation-range values only. The preview is billing's own (a16), the one `ar_opening_cli.build_plan` runs."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import pytest
from ar_opening_support import (
    CUTOFF,
    SNAPSHOT,
    TENANT,
    UTC,
    account_id,
    alloc,
    capture,
    context,
    invoice,
    payment,
)
from dotmac_billing import OpeningTargetV1
from dotmac_billing.opening_receivable_validation import preview_opening_account_import_batch_v2
from dotmac_kernel.cache import TenantScope

from erp_v2.importer.ar_assembly import ArAssembly
from erp_v2.importer.ar_census import build_census, normalise_rows
from erp_v2.importer.billing_opening import (
    TAX_JURISDICTION,
    TAX_POLICY_ID,
    TAX_POLICY_VERSION,
    TAX_UNRESOLVED_REASON,
    TOTAL_MISMATCH_REASON,
    original_tax_evidence,
    translate_partition,
)
from erp_v2.importer.tax_treatment import TREATMENTS, attach_tax_treatments, load_treatment_map, treatment_for

NOW = datetime(2026, 11, 20, tzinfo=UTC)
STD = [["standard_rated", "0.075"]]


def taxed(iid, customer="cust-1", subtotal="1000.00", tax="75.00", total="1075.00", treatments=STD, **kw):
    row = invoice(iid, customer=customer, total=total, posted=True, **kw)
    row.update(subtotal=Decimal(subtotal), tax_amount=Decimal(tax), total_amount=Decimal(total))
    if treatments is not None:
        row["tax_treatments"] = treatments
    return row


def pay(pid, amount, customer="cust-1"):
    return payment(pid, amount, customer=customer, posted=True)


def build(invoices, payments=(), allocations=(), map_sha=None, rate=None):
    customers = sorted({str(i["customer_key"]) for i in invoices})
    census = build_census(
        snapshot_sha256="b" * 64,
        cutoff=CUTOFF,
        invoices=invoices,
        payments=list(payments),
        allocations=list(allocations),
        customer_snapshot=lambda _k: SNAPSHOT,
        seller=SNAPSHOT,
        tax_treatment_map_sha256=map_sha,
        header_standard_rate=rate,
    )
    ni, np_, na = normalise_rows(invoices, list(payments), list(allocations))
    asm = ArAssembly(
        tenant_id=TENANT,
        capture=capture(),
        census=census,
        invoices=ni,
        payments=np_,
        allocations=na,
        account_ids={(c, "NGN"): account_id(c) for c in customers},
        customer_snapshot=lambda _k: SNAPSHOT,
        seller=SNAPSHOT,
    )
    return census, asm


def preview(asm):
    """Billing's own batch preview over every carried partition's command (what `build_plan` does)."""
    commands = [
        asm.command(
            p,
            target=OpeningTargetV1(
                scope=TenantScope(TENANT),
                account_id=p.account_id,
                currency=p.currency,
                precision=p.precision,
                expected_position_fingerprint="0" * 64,
                posting_watermark="0",
            ),
            migration_authority_ref="dotmac-debt-register v1",
            occurred_at=NOW,
        )
        for p in asm.partitions()
    ]
    batch = preview_opening_account_import_batch_v2(commands, verifier=None)
    return [(b.code, b.count) for b in batch.manifest_blockers], sorted(
        (c.partition.source_account_key, b.code, b.count)
        for c, item in zip(commands, batch.items, strict=True)
        for b in item.partition_blockers
    )


def test_taxed_invoices_go_census_to_plan_preview_with_header_anchored_snapshots() -> None:
    census, asm = build(
        [
            taxed("inv-1"),
            taxed("inv-2", "cust-2", subtotal="17500.00", tax="1312.50", total="18812.50"),
            invoice("inv-3", "cust-3", total="40.00", posted=True),  # zero tax: no snapshot needed
        ],
        [pay("p-1", "100.00")],
        [alloc("p-1", "inv-1", "100.00")],
    )
    assert len(census.carry_partitions) == 3 and census.excluded == ()
    assert preview(asm) == ([], [])  # the 6007-of-6007 failure is gone
    receivables = {r.source_invoice_key: r for r in asm.manifest().receivables}
    original = receivables["inv-2"].original
    (snap,) = original.tax_snapshots
    assert (snap.treatment_code, snap.jurisdiction_code, snap.policy_id, snap.policy_version) == (
        "standard_rated",
        "NG",
        "legacy-erp-as-recorded",
        "1",
    )
    assert snap.rate == Decimal("0.075")
    assert snap.taxable_basis.amount == Decimal("17500.00") == original.subtotal.amount  # header subtotal
    assert snap.tax_amount.amount == Decimal("1312.50") == original.tax_total.amount  # header tax
    assert receivables["inv-3"].original.tax_snapshots == ()


def test_amounts_come_from_the_header_not_from_the_lines() -> None:
    """Lines back-calculated VAT-inclusive (16,279.07 + 1,220.93) would not sum to the header tax; the header wins."""
    inv = taxed("inv-1", subtotal="17500.00", tax="1312.50", total="18812.50", treatments=None)
    attach_tax_treatments(
        [inv],
        [{"invoice_id": "inv-1", "tax_code": "VAT7.5", "tax_rate": Decimal("0.0750")}],
        {"VAT7.5": "standard_rated"},
    )
    assert inv["tax_treatments"] == [["standard_rated", "0.075"]]
    out = original_tax_evidence(inv, "NGN", 2)
    assert not isinstance(out, str)
    _sub, tax, total, (snap,), fallback = out
    assert fallback is False
    assert (tax, total, snap.tax_amount.amount, snap.taxable_basis.amount) == (
        Decimal("1312.50"),
        Decimal("18812.50"),
        Decimal("1312.50"),
        Decimal("17500.00"),
    )


@pytest.mark.parametrize(
    "kw",
    [
        {"subtotal": "0.00", "tax": "0.00", "total": "18812.50", "treatments": []},  # Sub: header zeros, real total
        {"subtotal": "22580.65", "tax": "1693.55", "total": "24274.19"},  # the 1-kobo native case
        {"subtotal": "-5.00", "tax": "80.00", "total": "75.00"},  # a negative component
    ],
)
def test_a_header_that_billing_would_block_excludes_only_its_customer_with_the_named_reason(kw) -> None:
    census, asm = build(
        [taxed("bad-1", "cust-bad", **kw), taxed("ok-1", "cust-ok"), taxed("ok-2", "cust-ok2", total="1075.00")]
    )
    assert census.carry_partitions == (("cust-ok", "NGN"), ("cust-ok2", "NGN"))
    (excluded,) = census.excluded
    assert excluded.partition == ("cust-bad", "NGN")
    assert excluded.blockers == (("bad-1", TOTAL_MISMATCH_REASON),)
    assert preview(asm) == ([], [])  # billing never sees the bad customer, the others proceed
    (exception,) = census.receipt()["manual_exceptions"]
    assert exception["partition"] == ["cust-bad", "NGN"]
    assert exception["reasons"] == [TOTAL_MISMATCH_REASON]
    assert exception["legacy_invoice_keys"] == ["bad-1"]
    assert exception["open_residual_minor"] == int(Decimal(kw["total"]) * 100)
    row = next(r for r in census.rows if r.key == "bad-1")
    assert row.bucket == "EXCLUDED_PARTITION" and row.reason == TOTAL_MISMATCH_REASON


@pytest.mark.parametrize(
    "treatments",
    [
        None,  # no line tax evidence read at all
        [],  # header tax but no taxed line
        [["standard_rated", "0.075"], ["standard_rated", "0.05"]],  # two rates
        [["standard_rated", "0.075"], ["exempt", "0"]],  # two treatments
        [["VAT7.5", "0.075"]],  # a legacy code the map did not translate
        [["standard_rated", "7.5"]],  # a percent, not a fraction
        [["standard_rated", "NaN"]],
    ],
)
def test_taxed_invoice_without_one_recorded_treatment_and_rate_is_excluded_as_unresolved(treatments) -> None:
    census, _asm = build([taxed("u-1", "cust-u", treatments=treatments), taxed("ok-1", "cust-ok")])
    assert census.carry_partitions == (("cust-ok", "NGN"),)
    assert census.excluded[0].blockers == (("u-1", TAX_UNRESOLVED_REASON),)


def test_zero_tax_invoice_needs_no_snapshot_and_a_stray_line_tax_does_not_matter() -> None:
    inv = taxed("z-1", subtotal="500.00", tax="0.00", total="500.00", treatments=[["standard_rated", "0.075"]])
    census, asm = build([inv])
    assert census.excluded == () and preview(asm) == ([], [])
    assert asm.manifest().receivables[0].original.tax_snapshots == ()


def test_zero_allocations_are_ignored_listed_and_billing_preview_stays_clean() -> None:
    census, asm = build(
        [taxed("inv-1"), taxed("inv-2", "cust-2")],
        [pay("p-1", "400.00"), pay("p-2", "50.00", "cust-2")],
        [alloc("p-1", "inv-1", "400.00"), alloc("p-1", "inv-1", "0.00"), alloc("p-2", "inv-2", "0.00")],
    )
    assert len(census.carry_partitions) == 2 and census.excluded == ()
    assert preview(asm) == ([], [])  # no historical_discharge_zero
    zeros = census.receipt()["ignored_zero_allocations"]
    assert sorted((z["payment_key"], z["invoice_key"], tuple(z["partition"])) for z in zeros) == [
        ("p-1", "inv-1", ("cust-1", "NGN")),
        ("p-2", "inv-2", ("cust-2", "NGN")),
    ]
    items = {i.source_invoice_key: i for i in asm.manifest().receivables}
    assert [d.amount_minor for d in items["inv-1"].historical_discharges] == [40000]
    assert items["inv-2"].historical_discharges == ()  # p-2 stays unallocated cash
    lots = {lot.source_identity.key: lot for lot in asm.manifest().cash_lots}
    assert lots["p-2"].residual_minor == 5000 and lots["p-2"].consumptions == ()


def test_zero_allocation_listing_is_in_the_census_sha_and_the_map_sha_too() -> None:
    base = [taxed("inv-1")], [pay("p-1", "400.00")]
    plain, _ = build(*base, [alloc("p-1", "inv-1", "400.00")])
    with_zero, _ = build(*base, [alloc("p-1", "inv-1", "400.00"), alloc("p-1", "inv-1", "0.00")])
    mapped, _ = build(*base, [alloc("p-1", "inv-1", "400.00")], map_sha="e" * 64)
    assert len({plain.sha256, with_zero.sha256, mapped.sha256}) == 3
    assert mapped.receipt()["tax_treatment_map_sha256"] == "e" * 64
    assert "tax_treatment_map_sha256" not in plain.receipt()
    again, _ = build(*base, [alloc("p-1", "inv-1", "400.00")], map_sha="e" * 64)
    assert again.sha256 == mapped.sha256


def test_the_plan_binds_the_snapshots_through_the_manifest_fingerprint() -> None:
    _, a = build([taxed("inv-1")])
    _, b = build([taxed("inv-1", treatments=[["zero_rated", "0.075"]])])
    assert a.fingerprint() != b.fingerprint()


def test_translation_reports_zero_allocations_even_for_an_excluded_partition() -> None:
    t = translate_partition(
        context=context("cust-1"),
        invoices=[taxed("bad", subtotal="0.00", tax="0.00", total="10.00", treatments=[])],
        allocations=[alloc("p-1", "bad", "0.00")],
        payments=[pay("p-1", "5.00")],
    )
    assert not t.carryable and t.zero_allocations == (("p-1", "bad"),)


def test_attach_normalises_rates_and_applies_the_map_to_mapped_and_unmapped_codes(tmp_path) -> None:
    invs = [{"invoice_id": "a"}, {"invoice_id": "b"}, {"invoice_id": "c"}]
    attach_tax_treatments(
        invs,
        [
            {"invoice_id": "a", "tax_code": "VAT7.5", "tax_rate": Decimal("0.0750")},
            {"invoice_id": "a", "tax_code": "VAT7.5", "tax_rate": Decimal("0.075")},
            {"invoice_id": "b", "tax_code": "exempt", "tax_rate": Decimal("0")},
        ],
        {"VAT7.5": "standard_rated"},
    )
    assert [i["tax_treatments"] for i in invs] == [[["standard_rated", "0.075"]], [["exempt", "0"]], []]
    path = tmp_path / "map.json"
    path.write_bytes(json.dumps({"VAT7.5": "standard_rated"}).encode())
    mapping, sha = load_treatment_map(path)
    assert mapping == {"VAT7.5": "standard_rated"} and len(sha) == 64
    assert treatment_for("VAT7.5", mapping) == "standard_rated" and treatment_for("other", mapping) == "other"
    path.write_bytes(b"[1]")
    with pytest.raises(ValueError, match="treatment_map_invalid"):
        load_treatment_map(path)


RATE = Decimal("0.075")


def uncoded(iid, customer="cust-1", subtotal="1000.00", tax="75.00", total="1075.00", **kw):
    """A taxed invoice the loader found NO line tax code of any kind on."""
    return taxed(iid, customer, subtotal, tax, total, treatments=[], tax_line_code_present=False, **kw)


def test_header_rate_fallback_is_off_by_default() -> None:
    census, _ = build([uncoded("u-1", "cust-u"), taxed("ok-1", "cust-ok")])
    assert census.excluded[0].blockers == (("u-1", TAX_UNRESOLVED_REASON),)
    assert "header_rate_fallback" not in census.receipt() and census.header_rate_fallback == ()


def test_header_rate_fallback_emits_one_standard_rated_snapshot_with_header_amounts_and_is_listed() -> None:
    census, asm = build(
        [
            uncoded("u-1"),
            uncoded("u-2", "cust-2", subtotal="17500.00", tax="1312.50", total="18812.50"),
            taxed("t-1", "cust-3"),
        ],
        rate=RATE,
    )
    assert census.excluded == () and preview(asm) == ([], [])
    receivables = {r.source_invoice_key: r for r in asm.manifest().receivables}
    (snap,) = receivables["u-2"].original.tax_snapshots
    assert (snap.treatment_code, snap.rate) == ("standard_rated", Decimal("0.075"))
    assert (snap.taxable_basis.amount, snap.tax_amount.amount) == (Decimal("17500.00"), Decimal("1312.50"))
    receipt = census.receipt()
    assert receipt["header_standard_rate"] == "0.075" and receipt["header_rate_rounding"] == "half_up_minor"
    assert receipt["header_rate_fallback"] == {
        "count": 2,
        "invoices": [
            {"invoice_key": "u-1", "partition": ["cust-1", "NGN"]},
            {"invoice_key": "u-2", "partition": ["cust-2", "NGN"]},
        ],
    }  # the recorded-code invoice t-1 is not a fallback


@pytest.mark.parametrize(
    "inv",
    [
        uncoded("u-1", tax="75.01", total="1075.01"),  # one kobo off the rounded rate
        uncoded("u-1", subtotal="16279.07", tax="1220.94", total="17500.01"),  # one kobo off AFTER rounding
        uncoded("u-1", subtotal="0.60", tax="0.04", total="0.64"),  # half-up of 0.045 is 0.05, not 0.04
        uncoded("u-1", tax="50.00", total="1050.00"),  # another rate
        taxed("u-1", treatments=[], tax_line_code_present=True),  # a line carries a code but no usable pair
        taxed("u-1", treatments=[]),  # the loader did not report line codes at all
        taxed("u-1", treatments=[["standard_rated", "0.075"], ["exempt", "0"]], tax_line_code_present=False),
    ],
)
def test_header_rate_fallback_never_applies_to_another_rate_or_to_any_present_code(inv) -> None:
    census, _ = build([{**inv, "customer_key": "cust-u"}, taxed("ok-1", "cust-ok")], rate=RATE)
    assert census.carry_partitions == (("cust-ok", "NGN"),)
    assert census.excluded[0].blockers == (("u-1", TAX_UNRESOLVED_REASON),)
    assert census.header_rate_fallback == ()


def test_the_fallback_test_is_half_up_to_the_kobo() -> None:
    census, asm = build(
        [
            uncoded("inclusive", "c1", subtotal="16279.07", tax="1220.93", total="17500.00"),  # VAT-inclusive back-calc
            uncoded("exact", "c2"),  # 75.00 exactly
            uncoded("tie", "c3", subtotal="0.60", tax="0.05", total="0.65"),  # 0.045 -> 0.05 half-up (half-even: 0.04)
        ],
        rate=RATE,
    )
    assert census.excluded == () and preview(asm) == ([], [])
    assert [k for k, _c, _cur in census.header_rate_fallback] == ["exact", "inclusive", "tie"]
    assert census.receipt()["header_rate_fallback"]["count"] == 3


def test_the_fallback_setting_and_its_invoices_are_in_the_census_sha() -> None:
    rows = [uncoded("u-1")]
    off, _ = build(rows)
    on, _ = build(rows, rate=RATE)
    other, _ = build(rows, rate=Decimal("0.05"))
    assert len({off.sha256, on.sha256, other.sha256}) == 3
    again, _ = build(rows, rate=Decimal("0.0750"))
    assert again.sha256 == on.sha256  # one rate, however it is typed


def test_the_option_validates_and_goes_into_the_plan_params() -> None:
    from erp_v2.importer.ar_opening_cli import OperatorRefusal, build_parser, parse_header_standard_rate

    assert parse_header_standard_rate(None) is None and parse_header_standard_rate("") is None
    assert parse_header_standard_rate("0.075") == RATE
    for bad in ("0", "-0.1", "1.5", "NaN", "abc", "7.5"):
        with pytest.raises(OperatorRefusal, match="header_standard_rate_invalid"):
            parse_header_standard_rate(bad)
    assert build_parser().get_default("header_standard_rate") is None  # default OFF


@pytest.mark.parametrize("command", ["census", "mint", "plan", "apply"])
def test_a_missing_treatment_map_refuses_every_command_before_any_database(command, tmp_path) -> None:
    from erp_v2.importer.ar_opening_cli import OperatorRefusal, _run, build_parser

    argv = [
        command,
        "--manifest",
        "m",
        "--snapshot-file",
        "s",
        "--receipt",
        "r",
        "--cutoff",
        "2025-12-31T00:00:00+00:00",
    ]
    args = build_parser().parse_args(
        [*argv, "--captured-at", "2026-11-20T00:00:00+00:00", "--occurred-at", "2026-11-20T00:00:00+00:00"]
    )
    assert args.treatment_map is None
    with pytest.raises(OperatorRefusal, match="treatment_map_required"):
        _run(args)


@pytest.mark.parametrize(
    "content",
    [
        b"[1]",
        b"not json",
        b'{"VAT7.5": 1}',
        b'{"VAT7.5": "standard"}',
        b'{"VAT7.5": "Standard_Rated"}',
        b'{"a": "exempt", "a": "exempt"}',
    ],
)
def test_an_invalid_treatment_map_refuses(content, tmp_path) -> None:
    from argparse import Namespace

    from erp_v2.importer.ar_opening_cli import OperatorRefusal, treatment_map_input

    path = tmp_path / "map.json"
    path.write_bytes(content)
    with pytest.raises(OperatorRefusal, match="treatment_map_invalid"):
        treatment_map_input(Namespace(treatment_map=path))
    with pytest.raises(OperatorRefusal, match="treatment_map_unreadable"):
        treatment_map_input(Namespace(treatment_map=tmp_path / "absent.json"))
    path.write_bytes(b'{"VAT-7.5": "standard_rated", "VAT-7.5 (inclusive)": "standard_rated"}')
    mapping, sha = treatment_map_input(Namespace(treatment_map=path))
    assert mapping == {"VAT-7.5": "standard_rated", "VAT-7.5 (inclusive)": "standard_rated"} and len(sha) == 64


def test_vocabulary_and_snapshot_constants_equal_the_late_path_and_settings() -> None:
    from erp_v2.billing_gl.settings_cli import TAX_TREATMENTS
    from erp_v2.holdings import late_commands

    assert TREATMENTS == TAX_TREATMENTS
    assert (TAX_JURISDICTION, TAX_POLICY_ID, TAX_POLICY_VERSION) == (
        late_commands.JURISDICTION,
        late_commands.POLICY_ID,
        late_commands.POLICY_VERSION,
    )
