"""The AR opening CLI against a legacy-shaped schema on hosted PostgreSQL (hosted CI only, ERP_TEST_POSTGRES_URL).

v1's tables live in schemas `ar` and `gl`; there is NO `public.customer` and the reader's search_path is the
default `"$user", public`. This is the shape that an unqualified `customer` read fails on (F6, 2026-12-09)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import ar_opening_cli as cli
from erp_v2.importer.ar_attribution import build_attribution, load_gl_rows
from erp_v2.importer.ar_census import CensusError, build_census, load_legacy_rows, normalise_rows

CUSTOMER = UUID("00000000-0000-0000-0000-0000000000c1")
INV, PAY = UUID("00000000-0000-0000-0000-0000000000a1"), UUID("00000000-0000-0000-0000-0000000000b1")
J_INV, J_PAY, ACCOUNT = (UUID(f"00000000-0000-0000-0000-0000000000{n}") for n in ("e1", "e2", "f1"))
CUTOFF = datetime(2025, 12, 31, 23, 59, 59, tzinfo=UTC)

DDL = (
    "DROP SCHEMA IF EXISTS ar CASCADE",
    "DROP SCHEMA IF EXISTS gl CASCADE",
    "DROP SCHEMA IF EXISTS tax CASCADE",
    "CREATE SCHEMA ar",
    "CREATE SCHEMA gl",
    "CREATE SCHEMA tax",
    "CREATE TABLE tax.tax_code (tax_code_id uuid PRIMARY KEY, tax_code text, tax_type text)",
    "CREATE TABLE ar.invoice_line (line_id uuid PRIMARY KEY, invoice_id uuid, line_number int, tax_code_id uuid)",
    "CREATE TABLE ar.invoice_line_tax (line_id uuid, tax_code_id uuid, sequence int, base_amount numeric, "
    "tax_rate numeric, tax_amount numeric)",
    "CREATE TABLE ar.customer (customer_id uuid PRIMARY KEY, legal_name text, trading_name text, dotmac_sub_id text)",
    "CREATE TABLE gl.journal_entry (journal_entry_id uuid PRIMARY KEY, status text, posting_date date, "
    "reversal_journal_id uuid)",
    "CREATE TABLE gl.posted_ledger_line (journal_entry_id uuid, account_id uuid, debit_amount numeric, "
    "credit_amount numeric, posting_date date)",
    "CREATE TABLE ar.invoice (invoice_id uuid PRIMARY KEY, invoice_number text, customer_id uuid, invoice_date date, "
    "due_date date, currency_code text, subtotal numeric, tax_amount numeric, total_amount numeric, "
    "balance_due numeric, status text, invoice_type text, dotmac_sub_id text, splynx_id text, journal_entry_id uuid)",
    "CREATE TABLE ar.customer_payment (payment_id uuid PRIMARY KEY, customer_id uuid, gross_amount numeric, "
    "payment_date date, reference text, currency_code text, exchange_rate numeric, functional_currency_amount numeric, "
    "status text, dotmac_sub_id text, splynx_id text, journal_entry_id uuid)",
    "CREATE TABLE ar.payment_allocation (payment_id uuid, invoice_id uuid, allocated_amount numeric, "
    "discount_taken numeric, write_off_amount numeric, allocation_date date)",
)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


@pytest.fixture(autouse=True)
def legacy(engine):
    """The v1 ledger as the owner ruled it: one USD payment of 1000.00 posted in functional amounts, fully allocated
    to an NGN invoice of 1000.00."""

    with engine.begin() as c:
        for stmt in DDL:
            c.exec_driver_sql(stmt)
        c.execute(
            sa.text("INSERT INTO ar.customer VALUES (:c, 'Party Ltd', NULL, NULL)"),
            {"c": CUSTOMER},
        )
        for j in (J_INV, J_PAY):
            c.execute(sa.text("INSERT INTO gl.journal_entry VALUES (:j, 'POSTED', '2025-03-01', NULL)"), {"j": j})
        c.execute(
            sa.text("INSERT INTO gl.posted_ledger_line VALUES (:j, :a, 1000, 0, '2025-03-01')"),
            {"j": J_INV, "a": ACCOUNT},
        )
        c.execute(
            sa.text("INSERT INTO gl.posted_ledger_line VALUES (:j, :a, 0, 1000, '2025-03-01')"),
            {"j": J_PAY, "a": ACCOUNT},
        )
        c.execute(
            sa.text(
                "INSERT INTO ar.invoice VALUES (:i, 'INV-1', :c, '2025-03-01', '2025-04-01', 'NGN', 1000, 0, 1000, 0, "
                "'PAID', 'STANDARD', NULL, NULL, :j)"
            ),
            {"i": INV, "c": CUSTOMER, "j": J_INV},
        )
        c.execute(
            sa.text(
                "INSERT INTO ar.customer_payment VALUES (:p, :c, 1000, '2025-03-01', 'REF-1', 'USD', NULL, 1000, "
                "'CLEARED', NULL, NULL, :j)"
            ),
            {"p": PAY, "c": CUSTOMER, "j": J_PAY},
        )
        c.execute(
            sa.text("INSERT INTO ar.payment_allocation VALUES (:p, :i, 1000, 0, 0, '2025-03-02')"),
            {"p": PAY, "i": INV},
        )
    yield
    with engine.begin() as c:
        c.exec_driver_sql("DROP SCHEMA ar CASCADE")
        c.exec_driver_sql("DROP SCHEMA gl CASCADE")
        c.exec_driver_sql("DROP SCHEMA tax CASCADE")


def _read(engine, *keys):
    from ar_opening_support import SNAPSHOT

    with engine.connect() as source, source.begin():
        source.execute(sa.text("SET TRANSACTION READ ONLY"))
        rows = load_legacy_rows(source, CUTOFF)
        gl = load_gl_rows(source, [str(ACCOUNT)], CUTOFF, relabel_payment_keys=keys)
    census = build_census(
        snapshot_sha256="d" * 64,
        cutoff=CUTOFF,
        invoices=rows["invoices"],
        payments=rows["payments"],
        allocations=rows["allocations"],
        customer_snapshot=lambda _k: SNAPSHOT,
        seller=SNAPSHOT,
        functional_currency_payment_keys=keys,
    )
    return rows, gl, census


def test_the_customer_table_resolves_from_schema_ar_on_the_default_search_path(engine):
    with engine.connect() as c:
        assert c.scalar(sa.text("SELECT to_regclass('customer')")) is None  # not reachable unqualified
        assert "public" in c.scalar(sa.text("SHOW search_path"))
        rows = [dict(r) for r in c.execute(sa.text(cli.CUSTOMER_SQL)).mappings()]
    assert [str(r["customer_key"]) for r in rows] == [str(CUSTOMER)]
    assert cli.customer_snapshot_from(rows)(str(CUSTOMER)) is not None


def test_without_the_setting_the_usd_payment_still_refuses_in_attribution(engine):
    rows, (lines, owners), census = _read(engine)
    assert rows["payments"][0]["exchange_rate"] is None  # the payment SELECT carries the relabel columns
    assert rows["payments"][0]["functional_currency_amount"] == Decimal("1000")
    with pytest.raises(CensusError, match="ar_attribution_fx_unsupported"):
        build_attribution(census, gl_lines=lines, journal_owners=owners, invoice_types={}, functional_currency="NGN")


def test_with_the_setting_the_payment_and_its_journal_owner_are_functional(engine):
    key = str(PAY)
    rows, (lines, owners), census = _read(engine, key)
    assert owners[str(J_PAY)] == {(str(CUSTOMER), "NGN")}  # the journal-owner currency is relabelled too
    assert owners[str(J_INV)] == {(str(CUSTOMER), "NGN")}
    out = build_attribution(
        census,
        gl_lines=lines,
        journal_owners=owners,
        invoice_types={str(i["invoice_id"]): str(i["invoice_type"]) for i in rows["invoices"]},
        functional_currency="NGN",
    )
    block = out["gl_attribution"]
    assert block["legacy_1400_minor_by_currency"] == {"NGN": 0}
    assert block["currency_relabels"] == [
        {"payment_key": key, "original_currency": "USD", "amount_minor": 100000, "functional_currency": "NGN"}
    ]
    assert not census.excluded and census.currency_relabels[0].original_currency == "USD"
    assert normalise_rows(rows["invoices"], rows["payments"], rows["allocations"])  # shape still loads


def _argv(tmp_path, command, *extra):
    return [
        command, "--manifest", str(tmp_path / "m.json"), "--snapshot-file", str(tmp_path / "s.bin"),
        "--receipt", str(tmp_path / f"{command}-{uuid4().hex}.json"), "--cutoff", CUTOFF.isoformat(),
        "--captured-at", "2026-11-20T08:00:00+00:00", "--occurred-at", "2026-11-20T09:00:00+00:00", *extra,
    ]  # fmt: skip


def _cli_census(engine, tmp_path, monkeypatch, *extra):
    snapshot = tmp_path / "s.bin"
    snapshot.write_bytes(b"snapshot")
    with engine.connect() as c:
        database = c.scalar(sa.text("SELECT current_database()"))
    (tmp_path / "m.json").write_text(
        json.dumps(
            {
                "snapshot_sha256": hashlib.sha256(b"snapshot").hexdigest(),
                "source_database": database,
                "destination_database": "other-db",
                "candidate_revision": "a" * 40,
                "tenant_extent": [str(uuid4())],
            }
        )
    )
    for name in ("DATABASE_URL", "PLATFORM_DATABASE_URL", "MIGRATION_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LEGACY_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    monkeypatch.setenv("ERP_SELLER_LEGAL_NAME", "Seller Ltd")
    monkeypatch.setenv("ERP_SELLER_ADDRESS_LINE", "1 Example Rd")
    (tmp_path / "map.json").write_text(json.dumps({"VAT-7.5": "standard_rated"}))  # the map is required on every command
    argv = _argv(tmp_path, "census", "--treatment-map", str(tmp_path / "map.json"), *extra)
    code = cli.main(argv)
    return code, json.loads(open(argv[argv.index("--receipt") + 1]).read())


def test_the_census_command_reads_the_legacy_schema_end_to_end(engine, tmp_path, monkeypatch):
    code, receipt = _cli_census(engine, tmp_path, monkeypatch)
    assert code == 0 and receipt["kind"] == "ar-census"
    assert "currency_relabels" not in receipt
    code, relabelled = _cli_census(engine, tmp_path, monkeypatch, "--functional-currency-payment-keys", str(PAY))
    assert code == 0 and relabelled["currency_relabels"][0]["original_currency"] == "USD"
    assert relabelled["census_sha256"] != receipt["census_sha256"]


def test_the_census_command_refuses_with_the_specific_code_for_a_bad_key(engine, tmp_path, monkeypatch):
    code, receipt = _cli_census(
        engine, tmp_path, monkeypatch, "--functional-currency-payment-keys", "00000000-0000-0000-0000-00000000dead"
    )
    assert code == 2
    assert receipt == {"refusal": "ar_currency_relabel_invalid:00000000-0000-0000-0000-00000000dead:not_found"}


def test_a_payment_with_a_real_rate_refuses_and_unlisted_stays_unchanged(engine, tmp_path, monkeypatch):
    with engine.begin() as c:
        c.execute(sa.text("UPDATE ar.customer_payment SET exchange_rate = 1500"))
    code, receipt = _cli_census(engine, tmp_path, monkeypatch, "--functional-currency-payment-keys", str(PAY))
    assert code == 2 and receipt["refusal"] == f"ar_currency_relabel_invalid:{PAY}:exchange_rate_not_unity"
    code, receipt = _cli_census(engine, tmp_path, monkeypatch)  # unlisted: census still forms (attribution refuses)
    assert code == 0


def test_the_loader_reads_the_treatment_and_rate_of_taxed_vat_lines_only_and_only_when_a_map_is_given(engine):
    vat, wht = UUID(int=0x71), UUID(int=0x72)
    l1, l2, l3 = (UUID(int=0x81 + n) for n in range(3))
    with engine.begin() as c:
        c.execute(
            sa.text("INSERT INTO tax.tax_code VALUES (:v, 'VAT7.5', 'VAT'), (:w, 'WHT5', 'WITHHOLDING')"),
            {"v": vat, "w": wht},
        )
        c.execute(
            sa.text("INSERT INTO ar.invoice_line VALUES (:a, :i, 1), (:b, :i, 2), (:c, :i, 3)"),
            {"a": l1, "b": l2, "c": l3, "i": INV},
        )
        c.execute(
            sa.text(
                "INSERT INTO ar.invoice_line_tax VALUES (:a, :v, 1, 100, 0.0750, 7.50), (:b, :v, 1, 100, 0.075, 7.50), "
                "(:c, :v, 1, 100, 0.075, 0), (:a, :w, 2, 100, 0.05, 5.00)"
            ),
            {"a": l1, "b": l2, "c": l3, "v": vat, "w": wht},
        )
    with engine.connect() as source, source.begin():
        source.execute(sa.text("SET TRANSACTION READ ONLY"))
        without = load_legacy_rows(source, CUTOFF)
        mapped = load_legacy_rows(source, CUTOFF, {"VAT7.5": "standard_rated"})
        unmapped = load_legacy_rows(source, CUTOFF, {})
    assert "tax_treatments" not in without["invoices"][0]  # the late path's reader is unchanged
    assert mapped["invoices"][0]["tax_treatments"] == [["standard_rated", "0.075"]]  # one rate, zero-tax and WHT out
    assert unmapped["invoices"][0]["tax_treatments"] == [["VAT7.5", "0.075"]]  # unknown to dotmac_tax: refused later
    assert (
        mapped["invoices"][0]["tax_line_code_present"] is True and "tax_line_code_present" not in without["invoices"][0]
    )


def test_the_loader_reports_whether_any_line_carries_a_tax_code(engine):
    code, line = UUID(int=0x73), UUID(int=0x91)
    with engine.begin() as c:
        c.execute(sa.text("INSERT INTO tax.tax_code VALUES (:c, 'VAT7.5', 'VAT')"), {"c": code})
        c.execute(sa.text("INSERT INTO ar.invoice_line VALUES (:l, :i, 1, NULL)"), {"l": line, "i": INV})
    with engine.connect() as source, source.begin():
        source.execute(sa.text("SET TRANSACTION READ ONLY"))
        assert load_legacy_rows(source, CUTOFF, {})["invoices"][0]["tax_line_code_present"] is False  # no code at all
    with engine.begin() as c:
        c.execute(sa.text("UPDATE ar.invoice_line SET tax_code_id = :c"), {"c": code})  # a line code, no line-tax row
    with engine.connect() as source, source.begin():
        source.execute(sa.text("SET TRANSACTION READ ONLY"))
        row = load_legacy_rows(source, CUTOFF, {})["invoices"][0]
    assert row["tax_line_code_present"] is True and row["tax_treatments"] == []  # present code, no rate: unresolved
