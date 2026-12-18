"""Fresh destination: the fallback expense account is judged on the LEGACY chart projection before any write (the
import lands the legacy chart with the same ids), chart specs run before the payables specs, and the fallback is
judged again on the landed destination chart. The rules are never relaxed; only the moment and the chart change."""

import json
from uuid import UUID

import pytest
import sqlalchemy as sa

from erp_v2.importer import transforms as transforms_module
from erp_v2.importer.enrolment import MAP_BUILDERS, EnrolmentMaps, destination_dependencies
from erp_v2.importer.pipeline import order_specs, partition_parent_blocked
from erp_v2.importer.transforms import (
    ACCOUNT_CLASS_BY_LEGACY,
    LEGACY_CHART_SQL,
    TransformParams,
    TransformParamsError,
    projected_chart,
    read_and_build,
)
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, WAVE3_PAIRINGS, build_specs

ACCOUNTS_T, CATEGORIES_T = "mod_accounting.accounts", "mod_accounting.account_categories"
INVOICES_T, LINES_T = "mod_payables.supplier_invoices", "mod_payables.supplier_invoice_lines"


def uid(n: int) -> str:
    return str(UUID(int=n))


TENANT, OTHER_TENANT = uid(7), uid(8)
FALLBACK, CATEGORY = uid(40), uid(41)
INVOICE, LINE = uid(9001), uid(9101)


def _legacy(
    tmp_path,
    *,
    code="5999",
    active=1,
    postable=1,
    klass="EXPENSES",
    org=TENANT,
    account=FALLBACK,
    category_org=None,
    kind="POSTING",
):
    """A sqlite legacy snapshot with one unposted invoice whose only line has NO expense account."""

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as c:
        for stmt in (
            "CREATE TABLE supplier_invoice (invoice_id TEXT, organization_id TEXT, journal_entry_id TEXT, "
            "ap_control_account_id TEXT, status TEXT, subtotal TEXT, tax_amount TEXT, total_amount TEXT)",
            "CREATE TABLE supplier_invoice_line (line_id TEXT, invoice_id TEXT, line_amount TEXT, tax_amount TEXT, "
            "expense_account_id TEXT, tax_code_id TEXT, item_id TEXT)",
            "CREATE TABLE tax_code (tax_code_id TEXT, organization_id TEXT, tax_type TEXT, tax_paid_account_id TEXT)",
            "CREATE TABLE account (account_id TEXT, organization_id TEXT, account_code TEXT, category_id TEXT, "
            "deferral_pair_account_id TEXT, is_active INTEGER, is_posting_allowed INTEGER, account_type TEXT)",
            "CREATE TABLE account_category (category_id TEXT, organization_id TEXT, category_code TEXT, "
            "category_name TEXT, ifrs_category TEXT)",
            "CREATE TABLE posted_ledger_line (journal_entry_id TEXT, account_id TEXT, debit_amount TEXT, "
            "credit_amount TEXT)",
            "CREATE TABLE journal_entry (journal_entry_id TEXT, source_module TEXT, source_document_type TEXT, "
            "source_document_id TEXT, status TEXT)",
        ):
            c.execute(sa.text(stmt))
        c.execute(
            sa.text("INSERT INTO supplier_invoice VALUES (:i, :o, NULL, NULL, 'DRAFT', '30', '0', '30')"),
            dict(i=INVOICE, o=TENANT),
        )
        c.execute(
            sa.text("INSERT INTO supplier_invoice_line VALUES (:l, :i, '30', '0', NULL, NULL, NULL)"),
            dict(l=LINE, i=INVOICE),
        )
        c.execute(
            sa.text("INSERT INTO account_category VALUES (:c, :o, 'X', 'X', :k)"),
            dict(c=CATEGORY, o=category_org or org, k=klass),
        )
        c.execute(
            sa.text("INSERT INTO account VALUES (:a, :o, :code, :c, NULL, :ia, :ip, :k)"),
            dict(a=account, o=org, code=code, c=CATEGORY, ia=active, ip=postable, k=kind),
        )
    return engine


def _destination(rows=()):
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE chart_accounts (id TEXT, tenant_id TEXT, code TEXT, is_active INTEGER, "
                "posting_allowed INTEGER, account_class TEXT)"
            )
        )
        for row in rows:
            c.execute(sa.text("INSERT INTO chart_accounts VALUES (:id, :t, :c, 1, 1, :k)"), row)
    return engine


@pytest.fixture(autouse=True)
def _dest_sql(monkeypatch):
    monkeypatch.setattr(
        transforms_module,
        "DEST_ACCOUNT_SQL",
        "SELECT id, tenant_id, code, is_active, posting_allowed, account_class FROM chart_accounts",
    )


def _params(account=FALLBACK):
    return TransformParams.from_mapping({"import.fallback_expense_account": account}, TENANT)


def _build(tmp_path, *, project=True, dest_rows=(), **legacy):
    src, dst = _legacy(tmp_path, **legacy), _destination(dest_rows)
    with src.connect() as s, dst.connect() as d:
        return read_and_build(s, _params(), d, project_legacy_chart=project)


# ---- the projection is the legacy chart under the SAME rules ----


def test_empty_destination_with_the_fallback_in_the_legacy_chart_passes(tmp_path):
    build = _build(tmp_path)
    assert build.ledger.fallback_account == FALLBACK
    assert build.line_map[LINE]["posting_account_ref"] == FALLBACK


def test_without_the_projection_the_destination_only_rule_still_refuses(tmp_path):
    with pytest.raises(TransformParamsError) as err:
        _build(tmp_path, project=False)
    assert err.value.code == "fallback_expense_account_invalid:account_unknown"


@pytest.mark.parametrize(
    ("legacy", "problem"),
    [
        (dict(active=0), "account_inactive_or_not_postable"),
        (dict(postable=0), "account_inactive_or_not_postable"),
        # T-ACCOUNT-NONPOSTING: a CONTROL/STATISTICAL account lands with posting off, so it cannot be the fallback
        (dict(kind="CONTROL"), "account_inactive_or_not_postable"),
        (dict(kind="STATISTICAL"), "account_inactive_or_not_postable"),
        (dict(code="2000"), "expense_account_is_control"),
        (dict(code="2040"), "expense_account_is_control"),
        (dict(code="1410"), "expense_account_is_control"),
        (dict(code="1455"), "expense_account_is_tax_role"),
        (dict(code="1440"), "expense_account_is_tax_role"),
        (dict(klass="ASSETS"), "account_not_expense_class"),
        (dict(klass="NOT_A_CLASS"), "account_not_expense_class"),
        (dict(org=OTHER_TENANT), "account_other_tenant"),
        (dict(category_org=OTHER_TENANT), "account_unknown"),
        (dict(account=uid(99)), "account_unknown"),
    ],
)
def test_a_legacy_fallback_that_would_be_refused_on_the_destination_is_refused_before_any_write(
    tmp_path, legacy, problem
):
    with pytest.raises(TransformParamsError) as err:
        _build(tmp_path, **legacy)
    assert err.value.code == f"fallback_expense_account_invalid:{problem}"


def test_destination_rows_win_over_the_projection(tmp_path):
    dest = [dict(id=FALLBACK, t=TENANT, c="5999", k="ASSET")]
    with pytest.raises(TransformParamsError) as err:
        _build(tmp_path, dest_rows=dest)
    assert err.value.code == "fallback_expense_account_invalid:account_not_expense_class"


def test_an_unreadable_legacy_chart_is_a_named_refusal(tmp_path):
    src = _legacy(tmp_path)
    with src.begin() as c:
        c.execute(sa.text("DROP TABLE account_category"))
    with src.connect() as s, _destination().connect() as d, pytest.raises(TransformParamsError) as err:
        read_and_build(s, _params(), d, project_legacy_chart=True)
    assert err.value.code == "fallback_expense_account_legacy_chart_unreadable"


def test_the_class_table_is_the_one_of_the_categories_pairing():
    assert dict(ACCOUNT_CLASS_BY_LEGACY) == MAP_BUILDERS["account_class_by_legacy"](None, None)
    assert (
        projected_chart([dict(id=1, tenant_id=2, code="5", legacy_class="EXPENSES")])[0]["account_class"] == "EXPENSE"
    )


def test_the_legacy_chart_sql_uses_the_pairings_legacy_column_names():
    accounts = next(p for p in WAVE3_PAIRINGS if p.destination == ACCOUNTS_T)
    categories = next(p for p in WAVE3_PAIRINGS if p.destination == CATEGORIES_T)
    assert accounts.lookups["posting_allowed"] == ("account_posting_allowed", "id", "posting_allowed")
    assert "a.is_posting_allowed" in LEGACY_CHART_SQL and "a.account_type" in LEGACY_CHART_SQL
    assert categories.renames["account_class"] == "ifrs_category" and "c.ifrs_category" in LEGACY_CHART_SQL


# ---- the receipt field and the post-chart judgement (EnrolmentMaps) ----


def _maps(tmp_path, *, project, dest):
    src = _legacy(tmp_path)
    return EnrolmentMaps(src.connect(), dest.connect(), transform_params=_params(), project_legacy_chart=project)


def test_post_chart_judgement_refuses_when_the_chart_did_not_land(tmp_path):
    maps = _maps(tmp_path, project=True, dest=_destination())
    maps.transforms()  # the pre-write build passes on the projection
    assert maps.fallback_validation() == {"pre_write": "legacy_projection", "post_chart": None, "trial": None}
    with pytest.raises(TransformParamsError) as err:
        maps.get("supplier_line_transforms")
    assert err.value.code == "fallback_expense_account_invalid:account_unknown"
    assert maps.fallback_validation()["post_chart"] is None


def test_post_chart_judgement_passes_on_the_landed_chart_and_is_receipted(tmp_path):
    dest = [dict(id=FALLBACK, t=TENANT, c="5999", k="EXPENSE")]
    maps = _maps(tmp_path, project=True, dest=_destination(dest))
    maps.transforms()
    assert maps.get("supplier_line_transforms")[LINE]["posting_account_ref"] == FALLBACK
    assert maps.fallback_validation() == {"pre_write": "legacy_projection", "post_chart": "destination", "trial": None}


def test_without_the_projection_the_receipt_says_destination_and_no_second_judgement(tmp_path):
    dest = [dict(id=FALLBACK, t=TENANT, c="5999", k="EXPENSE")]
    maps = _maps(tmp_path, project=False, dest=_destination(dest))
    maps.get("supplier_line_transforms")
    assert maps.fallback_validation() == {"pre_write": "destination", "post_chart": None, "trial": None}


def test_a_dry_run_does_not_judge_the_landed_chart_and_receipts_the_trial(tmp_path):
    src = _legacy(tmp_path)
    maps = EnrolmentMaps(
        src.connect(), _destination().connect(), transform_params=_params(), project_legacy_chart=True, dry_run=True
    )
    maps.transforms()
    maps.get("supplier_line_transforms")  # the chart never lands in a dry run: no second judgement, no refusal
    assert maps.fallback_validation() == {"pre_write": "legacy_projection", "post_chart": None, "trial": None}
    trial = {"ok": True, "accounts_landed": 1, "categories_landed": 1, "chart_exceptions": 0}
    maps.record_trial(trial)
    assert maps.fallback_validation() == {
        "pre_write": "legacy_projection",
        "post_chart": "trial_landing",
        "trial": trial,
    }


class _Savepoint:
    def __init__(self):
        self.active, self.rolled_back = True, False

    @property
    def is_active(self):
        return self.active

    def rollback(self):
        self.active, self.rolled_back = False, True


class _FakeDest:
    def __init__(self):
        self.savepoint = _Savepoint()

    def begin_nested(self):
        return self.savepoint


def _trial(monkeypatch, chart_rows, written=1):
    from types import SimpleNamespace

    from erp_v2.importer import cli

    calls = {}

    def fake_run_import(source, dest, specs, **kwargs):
        calls.update(specs=[s.destination_table for s in specs], **kwargs)
        reports = [
            SimpleNamespace(destination_table=s.destination_table, written=written, exceptions=[]) for s in specs
        ]
        return SimpleNamespace(reports=reports)

    monkeypatch.setattr(cli, "run_import", fake_run_import)
    monkeypatch.setattr(cli, "read_destination_chart", lambda dest: chart_rows)
    specs = [
        SimpleNamespace(source_row_refusal=None, destination_table=t)
        for t in (CATEGORIES_T, ACCOUNTS_T, INVOICES_T, LINES_T)
    ]
    dest = _FakeDest()
    run_enrolment = EnrolmentMaps(None, None)
    outcome = cli._trial_land_chart(None, dest, specs, {"tenant_id": TENANT}, None, _params())
    return calls, dest, outcome, run_enrolment


def test_the_trial_lands_only_the_chart_with_its_own_maps_and_always_rolls_back(monkeypatch):
    rows = [
        dict(id=FALLBACK, tenant_id=TENANT, code="5999", is_active=True, posting_allowed=True, account_class="EXPENSE")
    ]
    calls, dest, outcome, run_enrolment = _trial(monkeypatch, rows)
    assert calls["specs"] == [CATEGORIES_T, ACCOUNTS_T]
    assert calls["dry_run"] is False and calls["commit_per_spec"] is False
    assert calls["enrolment"] is not run_enrolment and calls["enrolment"].summary() == {}
    assert run_enrolment.summary() == {}  # the run's caches are untouched
    assert dest.savepoint.rolled_back
    assert outcome == {"ok": True, "accounts_landed": 1, "categories_landed": 1, "chart_exceptions": 0}


def test_a_trial_that_does_not_hold_the_fallback_refuses_and_still_rolls_back(monkeypatch):
    from erp_v2.importer import cli

    with pytest.raises(cli.CliRefusal, match=r"account_unknown.*dry run, rolled back"):
        _trial(monkeypatch, [])
    # (the savepoint of the failed trial is rolled back in the finally; asserted via the stub below)
    dest = _FakeDest()
    monkeypatch.setattr(cli, "run_import", lambda *a, **k: __import__("types").SimpleNamespace(reports=[]))
    monkeypatch.setattr(cli, "read_destination_chart", lambda d: [])
    with pytest.raises(cli.CliRefusal):
        cli._trial_land_chart(None, dest, [], {}, None, _params())
    assert dest.savepoint.rolled_back


# ---- the CLI: a mid-run refusal is a named CliRefusal, not a traceback ----


def test_cli_names_a_post_chart_refusal_instead_of_a_traceback(tmp_path, monkeypatch, capsys):
    from test_importer_transforms import _cli_world

    from erp_v2.importer import cli

    dst, base, *_ = _cli_world(tmp_path, monkeypatch)
    src = sa.create_engine(f"sqlite:///{tmp_path / 'src.db'}")
    tenant = "11111111-1111-1111-1111-111111111111"
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE legacy_chart (id TEXT, tenant_id TEXT, code TEXT, is_active INTEGER, "
                "posting_allowed INTEGER, legacy_class TEXT)"
            )
        )
        c.execute(
            sa.text("INSERT INTO legacy_chart VALUES (:a, :t, '5999', 1, 1, 'EXPENSES')"), dict(a=FALLBACK, t=tenant)
        )
    monkeypatch.setattr(
        transforms_module,
        "LEGACY_CHART_SQL",
        "SELECT id, tenant_id, code, is_active, posting_allowed, legacy_class FROM legacy_chart",
    )
    # the chart never lands: the destination chart stays empty, the fake "chart specs" are the invoices spec itself
    monkeypatch.setattr(
        transforms_module,
        "DEST_ACCOUNT_SQL",
        "SELECT id, tenant_id, code, is_active, posting_allowed, account_class FROM chart_accounts WHERE 1 = 0",
    )
    monkeypatch.setattr(cli, "CHART_TABLES", frozenset({"supplier_invoices"}))
    params = tmp_path / "p.json"
    params.write_text(json.dumps({"import.fallback_expense_account": FALLBACK}))
    receipt = tmp_path / "r.json"
    argv = ["execute", *base, "--receipt", str(receipt), "--import-params-json", str(params)]
    assert cli.main([*argv, "--apply"]) == 2
    err = capsys.readouterr().err
    assert "fallback_expense_account_invalid:account_unknown" in err and "Traceback" not in err
    assert "already committed: none" in err and "start a new run from F0" in err
    with dst.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM supplier_invoices")).scalar() == 0
        assert c.execute(sa.text("SELECT count(*) FROM supplier_invoice_lines")).scalar() == 0
    assert not receipt.exists()


# ---- ordering with the REAL destination tables (chart first) ----

_COLUMNS = {
    "public.account": (
        "account_id",
        "organization_id",
        "account_code",
        "account_name",
        "account_type",
        "category_id",
        "is_active",
        "is_posting_allowed",
        "normal_balance",
        "subledger_type",
        "deferral_pair_account_id",
    ),
    "public.account_category": ("category_id", "organization_id", "category_code", "category_name", "ifrs_category"),
    "public.supplier_invoice": (
        "invoice_id",
        "organization_id",
        "supplier_id",
        "invoice_number",
        "supplier_invoice_number",
        "invoice_date",
        "received_date",
        "due_date",
        "currency_code",
        "exchange_rate",
        "ap_control_account_id",
        "subtotal",
        "tax_amount",
        "total_amount",
        "status",
        "journal_entry_id",
        "submitted_by_user_id",
        "approved_by_user_id",
        "created_at",  # the supplier-invoice unique winner orders by it
    ),
    "public.supplier_invoice_line": (
        "line_id",
        "invoice_id",
        "organization_id",
        "line_number",
        "description",
        "quantity",
        "unit_price",
        "line_amount",
        "tax_amount",
        "expense_account_id",
        "tax_code_id",
        "item_id",
        "cost_center_id",
        "project_id",
        "segment_id",
        "created_at",
    ),
}


def _real_specs():
    from erp_v2.importer.cli import _destination_tables

    tables = _destination_tables()
    wanted = (INVOICES_T, LINES_T, ACCOUNTS_T, CATEGORIES_T)  # payables declared first on purpose
    pairings = tuple(p for name in wanted for p in ALL_WAVE_PAIRINGS if p.destination == name)
    specs, generated = build_specs(pairings, _COLUMNS, tables)
    assert not generated and len(specs) == 4
    return specs, tables


def test_transform_maps_declare_the_chart_as_a_destination_dependency():
    specs, _tables = _real_specs()
    by_dest = {s.destination_table: s for s in specs}
    for table in (INVOICES_T, LINES_T):
        assert {ACCOUNTS_T, CATEGORIES_T} <= destination_dependencies((by_dest[table],))


def test_real_ordering_puts_the_chart_before_the_supplier_invoice_specs():
    specs, tables = _real_specs()
    order = [s.destination_table for s in order_specs(specs, tables)]
    assert order.index(ACCOUNTS_T) < order.index(INVOICES_T)
    assert order.index(ACCOUNTS_T) < order.index(LINES_T)
    assert order.index(CATEGORIES_T) < order.index(INVOICES_T)
    assert order.index(CATEGORIES_T) < order.index(LINES_T)


def test_payables_are_blocked_when_the_accounts_spec_is_not_runnable():
    specs, tables = _real_specs()
    runnable = tuple(s for s in specs if s.destination_table != ACCOUNTS_T)
    kept, skipped = partition_parent_blocked(specs, runnable, tables)
    assert {s.destination_table for s in skipped} >= {INVOICES_T, LINES_T}
    assert INVOICES_T not in {s.destination_table for s in kept}
