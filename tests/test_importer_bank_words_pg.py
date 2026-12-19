# ruff: noqa: S608, F811
"""Bank accounts and statements on real PostgreSQL (review: wanted soon, 13 and 736 rows): the words v2 holds land; the
words it has no place for (`inactive`, `processing`) are refused by name, and what hangs on an inactive account is
refused too. Hosted CI only (ERP_TEST_POSTGRES_URL)."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.waves36 import build_specs

ACCOUNTS, STATEMENTS = "mod_banking.bank_accounts", "mod_banking.bank_statements"
COLUMNS = {
    "bank_accounts": (
        "bank_account_id uuid, organization_id uuid, account_name text, account_number text, account_type text, "
        "currency_code text, gl_account_id uuid, bank_name text, bank_code text, status text"
    ),
    "bank_statements": (
        "statement_id uuid, organization_id uuid, bank_account_id uuid, period_start date, period_end date, "
        "total_credits numeric, total_debits numeric, currency_code text, status text, total_lines int, "
        "matched_lines int, imported_by uuid, imported_at timestamptz"
    ),
}


import pytest  # noqa: E402


@pytest.fixture(scope="module")
def engine(_bridge_engine):
    return _bridge_engine


def test_inactive_accounts_and_processing_statements_are_refused_by_name(engine) -> None:
    schema = f"bank_{uuid4().hex[:12]}"
    tenant, institution = uuid4(), uuid4()
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-bank"))
        db.commit()
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO mod_banking.bank_institutions (id, tenant_id, code, name, country_code, status) "
                "VALUES (:i, :t, 'ZBK', 'Zenith', 'NG', 'active')"
            ),
            {"i": institution, "t": tenant},
        )
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        for table, ddl in COLUMNS.items():
            c.exec_driver_sql(f"CREATE TABLE {schema}.{table} ({ddl})")
    accounts = {w: uuid4() for w in ("active", "inactive", "suspended", "closed")}
    statements = {}
    with engine.begin() as c:
        for number, (word, key) in enumerate(accounts.items(), 1):
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.bank_accounts "
                    "VALUES (:i, :t, :n, :num, 'CURRENT', 'NGN', :g, 'Zenith', 'ZBK', :s)"
                ),
                {"i": key, "t": tenant, "n": f"Account {word}", "num": f"00000{number}", "g": uuid4(), "s": word},
            )
        for account_word, statement_word in (
            ("active", "imported"),
            ("active", "processing"),
            ("active", "reconciled"),
            ("closed", "closed"),
            ("inactive", "imported"),
        ):
            key = statements[(account_word, statement_word)] = uuid4()
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.bank_statements VALUES (:i, :t, :a, '2026-01-01', '2026-01-31', 10, 10, "
                    "'NGN', :s, 2, 0, :u, '2026-02-01 09:00+00')"
                ),
                {"i": key, "t": tenant, "a": accounts[account_word], "s": statement_word, "u": uuid4()},
            )
    pairings = [
        replace(p, source=f"{schema}.{p.source.split('.')[1]}")
        for p in cli._ALL_PAIRINGS
        if p.destination in (ACCOUNTS, STATEMENTS)
    ]
    legacy = {f"{schema}.{t}": tuple(part.split()[0] for part in ddl.split(", ")) for t, ddl in COLUMNS.items()}
    specs, _ = build_specs(pairings, legacy, cli._destination_tables())
    by = {s.destination_table: s for s in specs}
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    dest = engine.connect()
    try:
        constants = {"tenant_id": tenant, "minor_units": 2, "source_version": "test", "imported_by_id": "importer"}
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                name: execute_transform(src, dest, by[name], id_maps=maps.for_spec(by[name]), run_constants=constants)
                for name in (ACCOUNTS, STATEMENTS)
            }
        names = {str(v): k for k, v in accounts.items()}
        assert {names[e.source_key]: e.reason for e in reports[ACCOUNTS].exceptions} == {
            "inactive": "transform_queue:bank_account_status_unmapped"
        }
        assert reports[ACCOUNTS].written == 3
        by_statement = {str(v): k for k, v in statements.items()}
        refused = {by_statement[e.source_key]: e.reason for e in reports[STATEMENTS].exceptions}
        assert refused[("active", "processing")] == "transform_queue:bank_statement_status_unmapped"
        # a statement of an account that did not land is refused too (named by the missing parent), never landed
        assert ("inactive", "imported") in refused and refused[("inactive", "imported")] != ""
        assert set(refused) == {("active", "processing"), ("inactive", "imported")}
        assert reports[STATEMENTS].written == 3
        landed = dict(
            dest.execute(
                sa.text("SELECT account_name, status FROM mod_banking.bank_accounts WHERE tenant_id = :t"),
                {"t": tenant},
            ).all()
        )
        assert landed == {"Account active": "active", "Account suspended": "suspended", "Account closed": "closed"}
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
            c.execute(sa.text("DELETE FROM mod_banking.bank_institutions WHERE id = :i"), {"i": institution})
