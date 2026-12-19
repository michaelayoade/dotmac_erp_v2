"""F2 on a FRESH destination, on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

The destination is a freshly migrated schema with no chart. The legacy snapshot is a separate database holding the
chart (with the fallback expense account), one supplier invoice and one line with no expense account. ``execute``
runs the real specs for the chart and the payables, in the real order, through the real CLI. The fallback is judged on
the legacy chart projection before any write and again on the landed destination chart; every bad fallback is a named
refusal before any write.
"""

import json
import os
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli
from erp_v2.importer.transforms import T_EXP_FALLBACK
from erp_v2.importer.waves36 import build_specs

ACCOUNTS_T, CATEGORIES_T = "mod_accounting.accounts", "mod_accounting.account_categories"
INVOICES_T, LINES_T = "mod_payables.supplier_invoices", "mod_payables.supplier_invoice_lines"
RUN_DESTINATIONS = frozenset({ACCOUNTS_T, CATEGORIES_T, INVOICES_T, LINES_T})

MANIFEST = {
    "snapshot_sha256": "a" * 64,
    "source_database": "legacy_snapshot_20261208",
    "destination_database": "erp_v2_candidate",
    "candidate_revision": "deadbeef",
}

LEGACY_DDL = (
    "CREATE TABLE organization (organization_id uuid, organization_code text, legal_name text, trading_name text, "
    "is_active boolean, functional_currency_code text)",
    "CREATE TABLE account_category (category_id uuid, organization_id uuid, category_code text, "
    "category_name text, ifrs_category text)",
    "CREATE TABLE account (account_id uuid, organization_id uuid, account_code text, account_name text, "
    "account_type text, category_id uuid, is_active boolean, is_posting_allowed boolean, normal_balance text, "
    "subledger_type text, deferral_pair_account_id uuid)",
    "CREATE TABLE supplier (supplier_id uuid, legal_name text, trading_name text)",
    "CREATE TABLE supplier_invoice (invoice_id uuid, organization_id uuid, supplier_id uuid, invoice_number text, "
    "supplier_invoice_number text, invoice_date date, received_date date, due_date date, currency_code text, "
    "exchange_rate numeric, ap_control_account_id uuid, subtotal numeric, tax_amount numeric, total_amount numeric, "
    "status text, journal_entry_id uuid, submitted_by_user_id uuid, approved_by_user_id uuid, "
    "created_at timestamptz)",
    "CREATE TABLE supplier_invoice_line (line_id uuid, invoice_id uuid, organization_id uuid, line_number integer, "
    "description text, quantity numeric, unit_price numeric, line_amount numeric, tax_amount numeric, "
    "expense_account_id uuid, tax_code_id uuid, item_id uuid, cost_center_id uuid, project_id uuid, "
    "segment_id uuid, created_at timestamptz)",
    "CREATE TABLE tax_code (tax_code_id uuid, organization_id uuid, tax_type text, tax_paid_account_id uuid)",
    "CREATE TABLE posted_ledger_line (journal_entry_id uuid, account_id uuid, debit_amount numeric, "
    "credit_amount numeric)",
    "CREATE TABLE journal_entry_line (line_id uuid, journal_entry_id uuid, account_id uuid, debit_amount numeric, "
    "credit_amount numeric)",
    "CREATE TABLE journal_entry (journal_entry_id uuid, source_module text, source_document_type text, "
    "source_document_id uuid, status text)",
)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


@pytest.fixture
def legacy_factory(engine):
    """Creates throwaway legacy databases (separate from the destination); drops them afterwards.

    Asks for ``engine`` so that the disposable-server check has always run first."""

    admin_url = sa.make_url(os.environ["ERP_TEST_POSTGRES_URL"])
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    created: list[str] = []

    def make(
        tenant: str,
        *,
        fallback: str,
        code="6099",
        active=True,
        postable=True,
        klass="EXPENSES",
        normal_balance="DEBIT",
        account_org: str | None = None,
        category_org: str | None = None,
        extra_accounts: tuple[tuple[str, str, str, bool, str | None], ...] = (),
    ) -> str:
        """``extra_accounts``: (account_id, code, account_type, is_posting_allowed, ledger_table or None). A ledger
        table of ``posted_ledger_line`` / ``journal_entry_line`` gives that account one legacy line."""

        name = f"legacy_f2_{uuid4().hex[:16]}"
        with admin.connect() as c:
            c.exec_driver_sql(f'CREATE DATABASE "{name}"')
        created.append(name)
        legacy = sa.create_engine(admin_url.set(database=name))
        category, supplier, invoice, line = (str(uuid4()) for _ in range(4))
        with legacy.begin() as c:
            for stmt in LEGACY_DDL:
                c.exec_driver_sql(stmt)
            c.execute(
                sa.text("INSERT INTO organization VALUES (:o, :code, 'Acme', NULL, true, 'NGN')"),
                dict(o=tenant, code=f"org{tenant.replace('-', '')[:16]}"),
            )
            c.execute(
                sa.text("INSERT INTO account_category VALUES (:c, :o, 'EXP', 'Expenses', :k)"),
                dict(c=category, o=category_org or tenant, k=klass),
            )
            c.execute(
                sa.text(
                    "INSERT INTO account VALUES (:a, :o, :code, 'Other Expenses', 'POSTING', :c, :ia, :ip, :nb, "
                    "NULL, NULL)"
                ),
                dict(
                    a=fallback,
                    o=account_org or tenant,
                    code=code,
                    c=category,
                    ia=active,
                    ip=postable,
                    nb=normal_balance,
                ),
            )
            for acc_id, acc_code, acc_type, acc_allowed, ledger in extra_accounts:
                c.execute(
                    sa.text(
                        "INSERT INTO account VALUES (:a, :o, :code, 'Extra', :t, :c, true, :ip, 'DEBIT', NULL, NULL)"
                    ),
                    dict(a=acc_id, o=tenant, code=acc_code, t=acc_type, c=category, ip=acc_allowed),
                )
                if ledger == "posted_ledger_line":
                    c.execute(
                        sa.text("INSERT INTO posted_ledger_line VALUES (:j, :a, 1, 0)"), dict(j=str(uuid4()), a=acc_id)
                    )
                elif ledger == "journal_entry_line":
                    c.execute(
                        sa.text("INSERT INTO journal_entry_line VALUES (:l, :j, :a, 1, 0)"),
                        dict(l=str(uuid4()), j=str(uuid4()), a=acc_id),
                    )
            c.execute(sa.text("INSERT INTO supplier VALUES (:s, 'Acme Ltd', NULL)"), dict(s=supplier))
            c.execute(
                sa.text(
                    "INSERT INTO supplier_invoice VALUES (:i, :o, :s, 'INV-1', 'SUP-1', '2026-01-10', '2026-01-11', "
                    "'2026-02-10', 'NGN', 1, :ap, 30, 0, 30, 'DRAFT', NULL, NULL, NULL, '2026-01-01T00:00:00+00')"
                ),
                dict(i=invoice, o=tenant, s=supplier, ap=str(uuid4())),
            )
            c.execute(
                sa.text(
                    "INSERT INTO supplier_invoice_line VALUES (:l, :i, :o, 1, 'Goods', 1, 30, 30, 0, NULL, NULL, "
                    "NULL, NULL, NULL, NULL, now())"
                ),
                dict(l=line, i=invoice, o=tenant),
            )
        legacy.dispose()
        return admin_url.set(database=name).render_as_string(hide_password=False)

    try:
        yield make
    finally:
        with admin.connect() as c:
            for name in created:
                c.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def _tenant(engine) -> str:
    """A fresh tenant id. The destination has NO tenant row: ``--mint`` creates it (pre-mint) inside the run."""

    return str(uuid4())


def _count(engine, table: str, tenant: str) -> int:
    with engine.connect() as c:
        return int(
            c.scalar(
                sa.text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),  # noqa: S608
                {"t": UUID(tenant).hex},
            )
        )


def _run(engine, monkeypatch, tmp_path, legacy_dsn: str, tenant: str, fallback: str, *, apply: bool = False):
    real_build_specs = build_specs
    # Only the chart and the payables pairings: the real specs, the real ordering, the real destination tables.
    monkeypatch.setattr(
        cli,
        "build_specs",
        lambda present, cols, dest: real_build_specs(
            tuple(p for p in present if p.destination in RUN_DESTINATIONS), cols, dest
        ),
    )
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({**MANIFEST, "tenant_extent": [tenant]}))
    params = tmp_path / "p.json"
    params.write_text(json.dumps({"import.fallback_expense_account": fallback}))
    # The post-mints read legacy payroll/tax/bank tables this fixture does not carry; they are not under test.
    monkeypatch.setattr(cli, "EXECUTE_POST_MINTS", ())
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("LEGACY_DATABASE_URL", legacy_dsn)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", engine.url.render_as_string(hide_password=False))
    receipt = tmp_path / "r.json"
    code = cli.main(
        [
            "execute",
            "--manifest",
            str(manifest),
            "--receipt",
            str(receipt),
            "--import-params-json",
            str(params),
            "--mint",
            *(["--apply"] if apply else []),
        ]
    )
    return code, receipt


def _assert_nothing_written(engine, tenant: str) -> None:
    for table in (ACCOUNTS_T, CATEGORIES_T, INVOICES_T, LINES_T):
        assert _count(engine, table, tenant) == 0, table


def test_fresh_destination_accepts_a_fallback_from_the_legacy_chart_and_rechecks_it_on_the_landed_chart(
    engine, legacy_factory, monkeypatch, tmp_path
):
    tenant, fallback = _tenant(engine), str(uuid4())
    _assert_nothing_written(engine, tenant)  # fresh: the destination chart is empty
    legacy = legacy_factory(tenant, fallback=fallback)
    code, receipt = _run(engine, monkeypatch, tmp_path, legacy, tenant, fallback)
    assert code in (0, 3), code  # never a refusal (2) and never a traceback
    data = json.loads(receipt.read_text())
    transforms = data["transforms"]
    assert transforms["ran"] is True
    assert transforms["fallback_validation"] == {
        "pre_write": "legacy_projection",
        "post_chart": "trial_landing",
        "trial": {"ok": True, "accounts_landed": 1, "categories_landed": 1, "chart_exceptions": 0},
    }
    assert transforms["parity"]["landed_on_fallback"] == 1
    side = tmp_path / transforms["itemised_file"]
    (bridge,) = [b for b in json.loads(side.read_text())["bridge_lines"] if b["rule"] == T_EXP_FALLBACK]
    assert bridge["v2_account"] == fallback  # the NULL-expense line lands on the fallback
    assert data["exceptions"] == []  # chart, invoice and line all landed (dry run: rolled back)
    _assert_nothing_written(engine, tenant)


@pytest.mark.parametrize(
    ("legacy", "problem"),
    [
        (dict(active=False), "account_inactive_or_not_postable"),
        (dict(postable=False), "account_inactive_or_not_postable"),
        (dict(code="2000"), "expense_account_is_control"),
        (dict(code="1455"), "expense_account_is_tax_role"),
        (dict(klass="ASSETS"), "account_not_expense_class"),
        (dict(account_org="OTHER"), "account_other_tenant"),
        (dict(category_org="OTHER"), "account_unknown"),
        (dict(unknown=True), "account_unknown"),
    ],
)
def test_a_bad_legacy_fallback_is_a_named_refusal_before_any_write(
    engine, legacy_factory, monkeypatch, tmp_path, capsys, legacy, problem
):
    tenant, fallback = _tenant(engine), str(uuid4())
    options = dict(legacy)
    if options.pop("unknown", False):
        declared = str(uuid4())  # the declared fallback is not in the legacy chart at all
    else:
        declared = fallback
    other_org = str(uuid4())
    if options.get("account_org") == "OTHER":
        options["account_org"] = options["category_org"] = other_org  # the whole legacy chart is another organization's
    if options.get("category_org") == "OTHER":
        options["category_org"] = other_org  # the account's category belongs to another organization
    dsn = legacy_factory(tenant, fallback=fallback, **options)
    code, receipt = _run(engine, monkeypatch, tmp_path, dsn, tenant, declared)
    assert code == 2
    err = capsys.readouterr().err
    assert f"fallback_expense_account_invalid:{problem}" in err and "nothing written" in err
    assert not receipt.exists()
    _assert_nothing_written(engine, tenant)


def test_a_fallback_the_chart_import_cannot_land_is_a_named_refusal_not_a_traceback(
    engine, legacy_factory, monkeypatch, tmp_path, capsys
):
    """The legacy row passes the projection but the accounts spec row-exceptions it (invalid normal balance), so the
    chart does not hold it: the dry run's trial landing refuses, by name, and everything rolls back."""

    tenant, fallback = _tenant(engine), str(uuid4())
    dsn = legacy_factory(tenant, fallback=fallback, normal_balance="SIDEWAYS")
    code, receipt = _run(engine, monkeypatch, tmp_path, dsn, tenant, fallback)
    assert code == 2
    err = capsys.readouterr().err
    assert "fallback_expense_account_invalid:account_unknown" in err and "Traceback" not in err
    assert "dry run, rolled back" in err
    assert not receipt.exists()
    _assert_nothing_written(engine, tenant)


def _scalar(engine, sql: str, **params):
    with engine.connect() as c:
        return c.scalar(sa.text(sql), params)


def test_fresh_apply_lands_the_chart_then_the_fallback_line(engine, legacy_factory, monkeypatch, tmp_path):
    tenant, fallback = _tenant(engine), str(uuid4())
    legacy = legacy_factory(tenant, fallback=fallback)
    code, receipt = _run(engine, monkeypatch, tmp_path, legacy, tenant, fallback, apply=True)
    assert code in (0, 3), code
    data = json.loads(receipt.read_text())
    assert not data["exceptions"], [(e["source_table"], e["reason"]) for e in data["exceptions"]]
    # Census (importer fixes 2/4) on the real destination: both arithmetic checks hold for every table this apply wrote.
    failures = data["table_census"]["failures"]
    assert failures["check1_unbalanced"] == [] and failures["check2_unbalanced"] == [], failures
    assert data["census_error"] is None and data["table_census"]["mode"] == "apply"
    validation = data["transforms"]["fallback_validation"]
    assert validation == {"pre_write": "legacy_projection", "post_chart": "destination", "trial": None}
    assert _scalar(engine, "SELECT count(*) FROM mod_accounting.accounts WHERE id = :a", a=UUID(fallback).hex) == 1
    ref = _scalar(
        engine,
        "SELECT posting_account_ref FROM mod_payables.supplier_invoice_lines WHERE tenant_id = :t",
        t=UUID(tenant).hex,
    )
    assert UUID(ref) == UUID(fallback)


def test_apply_refusal_after_the_chart_failed_to_land_names_the_partial_destination(
    engine, legacy_factory, monkeypatch, tmp_path, capsys
):
    """An apply has no trial: the SIDEWAYS account row is rejected by the destination CHECK, the post-chart judgement
    refuses before any payables write, and the message names what is already committed."""

    tenant, fallback = _tenant(engine), str(uuid4())
    dsn = legacy_factory(tenant, fallback=fallback, normal_balance="SIDEWAYS")
    code, receipt = _run(engine, monkeypatch, tmp_path, dsn, tenant, fallback, apply=True)
    assert code == 2
    err = capsys.readouterr().err
    assert "fallback_expense_account_invalid:account_unknown" in err and "Traceback" not in err
    for named in ("already committed", CATEGORIES_T, "kernel_tenants", "start a new run from F0"):
        assert named in err, named
    assert not receipt.exists()
    assert _count(engine, INVOICES_T, tenant) == _count(engine, LINES_T, tenant) == 0
    assert _count(engine, ACCOUNTS_T, tenant) == 0
    assert _count(engine, CATEGORIES_T, tenant) >= 1  # the destination is partly populated: documented


# ---- T-ACCOUNT-NONPOSTING (register v2638): CONTROL/STATISTICAL accounts that allow posting in v1 ----


def _nonposting_chart() -> tuple[tuple[str, str, str, bool, str | None], ...]:
    """One CONTROL+allowed and one STATISTICAL+allowed (no lines), plus untouched neighbours."""

    return (
        (str(uuid4()), "1999", "CONTROL", True, None),
        (str(uuid4()), "9998", "STATISTICAL", True, None),
        (str(uuid4()), "1998", "CONTROL", False, None),  # already off: not itemised
        (str(uuid4()), "6098", "POSTING", True, None),  # untouched
    )


def _posting_allowed(engine, account_id: str):
    return _scalar(engine, "SELECT posting_allowed FROM mod_accounting.accounts WHERE id = :a", a=UUID(account_id).hex)


def test_dry_run_trial_has_no_chart_exceptions_and_itemises_the_normalised_accounts(
    engine, legacy_factory, monkeypatch, tmp_path
):
    tenant, fallback = _tenant(engine), str(uuid4())
    chart = _nonposting_chart()
    legacy = legacy_factory(tenant, fallback=fallback, extra_accounts=chart)
    code, receipt = _run(engine, monkeypatch, tmp_path, legacy, tenant, fallback)
    assert code in (0, 3), code
    data = json.loads(receipt.read_text())
    trial = data["transforms"]["fallback_validation"]["trial"]
    assert trial == {"ok": True, "accounts_landed": 5, "categories_landed": 1, "chart_exceptions": 0}
    section = data["account_posting_normalised"]
    assert section["rule"] == "T-ACCOUNT-NONPOSTING"
    assert section["count"] == 2 and section["by_kind"] == {"CONTROL": 1, "STATISTICAL": 1}
    assert section["account_codes"] == ["1999", "9998"] and section["withheld_with_ledger_lines"] == []
    assert len(section["sha256"]) == 64
    assert data["exceptions"] == []
    _assert_nothing_written(engine, tenant)
    # exceptions_sha256 does not cover the section: a chart with no such accounts has the same hash
    tenant2, fallback2 = _tenant(engine), str(uuid4())
    plain = legacy_factory(tenant2, fallback=fallback2)
    (tmp_path / "plain").mkdir()
    code2, receipt2 = _run(engine, monkeypatch, tmp_path / "plain", plain, tenant2, fallback2)
    assert code2 in (0, 3), code2
    assert json.loads(receipt2.read_text())["exceptions_sha256"] == data["exceptions_sha256"]


def test_apply_lands_control_and_statistical_accounts_with_posting_disabled(
    engine, legacy_factory, monkeypatch, tmp_path
):
    tenant, fallback = _tenant(engine), str(uuid4())
    chart = _nonposting_chart()
    legacy = legacy_factory(tenant, fallback=fallback, extra_accounts=chart)
    code, receipt = _run(engine, monkeypatch, tmp_path, legacy, tenant, fallback, apply=True)
    assert code in (0, 3), code
    data = json.loads(receipt.read_text())
    assert not data["exceptions"], [(e["source_table"], e["reason"]) for e in data["exceptions"]]
    assert data["ledger_checks"]["ledger_reports_complete"] is True  # the accounts report is complete
    control, statistical, control_off, posting = (a[0] for a in chart)
    assert _posting_allowed(engine, control) is False and _posting_allowed(engine, statistical) is False
    assert _posting_allowed(engine, control_off) is False and _posting_allowed(engine, posting) is True
    assert _scalar(engine, "SELECT kind FROM mod_accounting.accounts WHERE id = :a", a=UUID(control).hex) == "CONTROL"
    assert (
        _scalar(engine, "SELECT kind FROM mod_accounting.accounts WHERE id = :a", a=UUID(statistical).hex)
        == "STATISTICAL"
    )
    assert data["account_posting_normalised"]["count"] == 2
    assert data["account_posting_normalised"]["account_codes"] == ["1999", "9998"]


@pytest.mark.parametrize("ledger_table", ["posted_ledger_line", "journal_entry_line"])
def test_guard_an_account_with_a_legacy_line_is_a_named_exception_never_reclassed(
    engine, legacy_factory, monkeypatch, tmp_path, ledger_table
):
    tenant, fallback = _tenant(engine), str(uuid4())
    clean, with_line = str(uuid4()), str(uuid4())
    chart = ((clean, "1999", "CONTROL", True, None), (with_line, "1997", "CONTROL", True, ledger_table))
    legacy = legacy_factory(tenant, fallback=fallback, extra_accounts=chart)
    code, receipt = _run(engine, monkeypatch, tmp_path, legacy, tenant, fallback, apply=True)
    assert code in (0, 3), code
    data = json.loads(receipt.read_text())
    reasons = [(e["source_table"], e["source_key"], e["reason"]) for e in data["exceptions"]]
    assert len(reasons) == 1 and reasons[0][1] == with_line, reasons
    assert "no account_posting_allowed lookup entry" in reasons[0][2]
    assert data["ledger_checks"]["ledger_reports_complete"] is False and data["ledger_complete"] is False
    assert _scalar(engine, "SELECT count(*) FROM mod_accounting.accounts WHERE id = :a", a=UUID(with_line).hex) == 0
    assert _posting_allowed(engine, clean) is False
    section = data["account_posting_normalised"]
    assert section["count"] == 1 and section["account_codes"] == ["1999"]
    assert section["withheld_with_ledger_lines"] == ["1997"]
