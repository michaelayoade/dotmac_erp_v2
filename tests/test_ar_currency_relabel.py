"""Run setting: legacy payment keys treated as the functional currency (owner ruling). No database needed."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from ar_opening_support import CUTOFF, SNAPSHOT, alloc, invoice, payment

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer.ar_attribution import build_attribution
from erp_v2.importer.ar_census import (
    CensusError,
    CurrencyRelabelError,
    apply_currency_relabels,
    build_census,
    parse_relabel_keys,
)

C1_NGN = ("cust-1", "NGN")


def _usd(pid="p-usd", amount="1000.00", **kw):
    """The v1 shape: a USD payment, rate NULL, functional amount equal to the amount, posted in functional amounts."""

    base = {
        "currency_code": "USD",
        "exchange_rate": None,
        "functional_currency_amount": Decimal(amount),
        "posted": True,
    }
    base.update(kw)
    return payment(pid, amount, **base)


def _rows(**pay_kw):
    return (
        [invoice("inv-1", total="1000.00", posted=True)],
        [_usd(**pay_kw)],
        [alloc("p-usd", "inv-1", "1000.00")],
    )


def _census(rows=None, keys=()):
    invoices, payments, allocations = rows or _rows()
    return build_census(
        snapshot_sha256="d" * 64,
        cutoff=CUTOFF,
        invoices=invoices,
        payments=payments,
        allocations=allocations,
        customer_snapshot=lambda _k: SNAPSHOT,
        seller=SNAPSHOT,
        functional_currency_payment_keys=keys,
    )


def _attr(census):
    return build_attribution(
        census, gl_lines=[], journal_owners={}, invoice_types={"inv-1": "STANDARD"}, functional_currency="NGN"
    )


def test_a_listed_payment_that_passes_every_check_is_functional_and_the_receipt_records_it():
    census = _census(keys=["p-usd"])
    assert all(p[1] == "NGN" for p in (*census.carry_partitions, *(e.partition for e in census.excluded)))
    assert all(r.partition is None or r.partition[1] == "NGN" for r in census.rows)
    assert not census.excluded
    assert census.receipt()["currency_relabels"] == [
        {"payment_key": "p-usd", "original_currency": "USD", "amount_minor": 100000, "functional_currency": "NGN"}
    ]
    assert _attr(census)["gl_attribution"]["currency_relabels"] == census.receipt()["currency_relabels"]


def test_rate_exactly_one_is_accepted():
    for rate in (Decimal("1"), Decimal("1.0000"), 1):
        assert _census(_rows(exchange_rate=rate), keys=["p-usd"]).currency_relabels


def test_default_is_unchanged_and_non_functional_ar_still_refuses():
    census = _census()
    assert census.currency_relabels == ()
    assert "currency_relabels" not in census.receipt()
    assert census.sha256 == _census(keys=()).sha256
    with pytest.raises(CensusError, match="ar_attribution_fx_unsupported"):
        _attr(census)


def test_an_unlisted_non_functional_payment_still_refuses_even_when_another_is_listed():
    invoices, payments, allocations = _rows()
    payments.append(_usd("p-other", "50.00"))  # unallocated USD cash: its own foreign partition
    census = _census((invoices, payments, allocations), keys=["p-usd"])
    with pytest.raises(CensusError, match="ar_attribution_fx_unsupported"):
        _attr(census)


@pytest.mark.parametrize(
    ("kwargs", "check"),
    [
        ({"exchange_rate": Decimal("1.05")}, "exchange_rate_not_unity"),
        ({"exchange_rate": Decimal("0")}, "exchange_rate_not_unity"),
        ({"functional_currency_amount": Decimal("999.00")}, "functional_amount_differs"),
        ({"functional_currency_amount": None}, "functional_amount_differs"),
    ],
)
def test_each_payment_check_refuses_with_the_key_in_the_code(kwargs, check):
    with pytest.raises(CurrencyRelabelError) as err:
        _census(_rows(**kwargs), keys=["p-usd"])
    assert str(err.value) == f"ar_currency_relabel_invalid:p-usd:{check}"


def test_an_allocation_to_a_non_functional_or_missing_invoice_refuses():
    _invoices, payments, allocations = _rows()
    usd_invoice = [invoice("inv-1", total="1000.00", posted=True, currency_code="USD")]
    with pytest.raises(CurrencyRelabelError, match="ar_currency_relabel_invalid:p-usd:allocation_not_functional"):
        _census((usd_invoice, payments, allocations), keys=["p-usd"])
    with pytest.raises(CurrencyRelabelError, match="ar_currency_relabel_invalid:p-usd:allocation_not_functional"):
        _census(([], payments, allocations), keys=["p-usd"])


def test_a_listed_key_that_is_not_found_refuses_never_skips():
    with pytest.raises(CurrencyRelabelError, match="ar_currency_relabel_invalid:p-missing:not_found"):
        _census(keys=["p-usd", "p-missing"])


def test_relabel_failure_is_a_census_error_so_it_can_never_be_swallowed():
    assert issubclass(CurrencyRelabelError, CensusError)


def test_the_list_is_bound_into_the_census_gl_attribution_and_plan_shas():
    both = (
        [invoice("inv-1", total="1000.00", posted=True), invoice("inv-2", total="10.00", posted=True)],
        [_usd(), _usd("p-b", "10.00")],
        [alloc("p-usd", "inv-1", "1000.00"), alloc("p-b", "inv-2", "10.00")],
    )
    one, two = _census(both, keys=["p-usd"]), _census(both, keys=["p-usd", "p-b"])
    assert one.sha256 != two.sha256
    assert two.sha256 == _census(both, keys=["p-b", "p-usd", "p-usd"]).sha256  # order and duplicates are normalised
    assert _census().sha256 != _census(keys=["p-usd"]).sha256
    sha_two = _attr_same(two)
    assert sha_two == _attr_same(_census(both, keys=["p-b", "p-usd"]))
    # `one` leaves p-b as USD so its attribution refuses; the single-key attribution sha is still distinct
    single = _census()
    single_sha = _attr_same(_census(keys=["p-usd"]))
    assert single_sha != _attr_same(_census(_plain_ngn()))
    assert single.sha256 != _census(keys=["p-usd"]).sha256
    # the plan sha binds the attribution sha, so a different list cannot replay an approved plan
    plans = {cli.plan_sha256("m" * 64, {"a": "d"}, gl_attribution_sha256=s) for s in (sha_two, single_sha)}
    assert len(plans) == 2


def _plain_ngn():
    invoices, payments, allocations = _rows()
    return invoices, [{**payments[0], "currency_code": "NGN"}], allocations


def _attr_same(census):
    return build_attribution(census, gl_lines=[], journal_owners={}, invoice_types={}, functional_currency="NGN")[
        "gl_attribution_sha256"
    ]


def test_attribution_sha_differs_from_the_same_rows_that_were_already_functional():
    with_list = _census(keys=["p-usd"])
    plain = _census(_plain_ngn())  # identical buckets, no relabel record
    assert _attr_same(with_list) != _attr_same(plain)
    assert with_list.sha256 != plain.sha256


def test_apply_returns_relabelled_copies_and_leaves_unlisted_rows_alone():
    invoices, payments, allocations = _rows()
    out, applied = apply_currency_relabels(invoices, payments, allocations, ["p-usd"], "NGN")
    assert out[0]["currency_code"] == "NGN" and payments[0]["currency_code"] == "USD"  # the input is not mutated
    assert [r.payment_key for r in applied] == ["p-usd"]
    same, none = apply_currency_relabels(invoices, payments, allocations, [], "NGN")
    assert same == payments and none == ()


def test_parse_relabel_keys_and_the_cli_option_default():
    assert parse_relabel_keys(" b, a,,b ") == ("a", "b")
    assert parse_relabel_keys(None) == () and parse_relabel_keys("") == ()
    args = cli.build_parser().parse_args(
        [
            "census", "--manifest", "m", "--snapshot-file", "s", "--receipt", "r", "--cutoff", "x",
            "--captured-at", "2026-11-20T08:00:00+00:00", "--occurred-at", "2026-11-20T09:00:00+00:00",
        ]
    )  # fmt: skip
    assert args.functional_currency_payment_keys == ""


def test_a_generic_refusal_records_the_exception_class_and_no_message(tmp_path, monkeypatch):
    def boom(_args):
        raise KeyError("super-secret-value")

    monkeypatch.setattr(cli, "_run", boom)
    argv = [
        "census", "--manifest", str(tmp_path / "m"), "--snapshot-file", str(tmp_path / "s"),
        "--receipt", str(tmp_path / "r.json"), "--cutoff", "2025-12-31T23:59:59+00:00",
        "--captured-at", "2026-11-20T08:00:00+00:00", "--occurred-at", "2026-11-20T09:00:00+00:00",
    ]  # fmt: skip
    assert cli.main(argv) == 2
    text = (tmp_path / "r.json").read_text()
    assert json.loads(text) == {"refusal": "ar_opening_command_refused", "error_type": "KeyError"}
    assert "super-secret-value" not in text


def test_the_legacy_selects_are_schema_qualified():
    """Every FROM / JOIN target of the legacy reads names its schema (the v1 reader's search_path has none)."""
    import re

    from erp_v2.importer import ar_attribution, ar_census

    sqls = {
        "CUSTOMER_SQL": cli.CUSTOMER_SQL,
        "INVOICE_SQL": ar_census.INVOICE_SQL,
        "PAYMENT_SQL": ar_census.PAYMENT_SQL,
        "ALLOCATION_SQL": ar_census.ALLOCATION_SQL,
        "OWNER_SQL": ar_attribution.OWNER_SQL,
        "GL_SQL": ar_attribution.GL_SQL,
        "GL_AFTER_SQL": ar_attribution.GL_AFTER_SQL,
    }
    for name, sql in sqls.items():
        targets = re.findall(r"\b(?:FROM|JOIN)\s+([^\s(),;]+)", sql, flags=re.IGNORECASE)
        assert targets, name
        for target in targets:
            assert re.fullmatch(r"[a-z_]+\.[a-z_]+", target), (name, target)
    assert "FROM ar.customer" in cli.CUSTOMER_SQL
