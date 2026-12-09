"""T-ACCOUNT-NONPOSTING: legacy CONTROL/STATISTICAL accounts that allow posting land with posting disabled.

Michael's ruling (register v2638): 16 legacy accounts (15 CONTROL, 1 STATISTICAL) each allowing postings in v1 but
never posted to land in ERP v2 with posting disabled; no balance, line or opening figure changes; itemised in the
receipt. The guard: an account that would change and carries ANY legacy ledger line gets no lookup value and is a
named exception, never silently re-classed. Documentation-range style synthetic ids only.
"""

from __future__ import annotations

import json
from uuid import UUID

import pytest
import sqlalchemy as sa

from erp_v2.importer.enrolment import (
    MAP_BUILDERS,
    MAP_DESTINATION_DEPENDENCIES,
    account_posting_receipt,
    read_account_posting,
)
from erp_v2.importer.waves36 import WAVE3_PAIRINGS


def uid(n: int) -> str:
    return str(UUID(int=n))


def _source(accounts, *, ledger=(), journal=()):
    conn = sa.create_engine("sqlite://").connect()
    for stmt in (
        "CREATE TABLE account (account_id TEXT, account_code TEXT, account_type TEXT, is_posting_allowed INTEGER)",
        "CREATE TABLE posted_ledger_line (account_id TEXT)",
        "CREATE TABLE journal_entry_line (account_id TEXT)",
    ):
        conn.execute(sa.text(stmt))
    for n, (code, kind, allowed) in enumerate(accounts, start=1):
        conn.execute(sa.text("INSERT INTO account VALUES (:i, :c, :k, :p)"), dict(i=uid(n), c=code, k=kind, p=allowed))
    for table, ids in (("posted_ledger_line", ledger), ("journal_entry_line", journal)):
        for n in ids:
            conn.execute(sa.text(f"INSERT INTO {table} VALUES (:i)"), dict(i=uid(n)))  # noqa: S608
    return conn


COMBINATIONS = [
    ("CONTROL", 1, False),
    ("CONTROL", 0, False),
    ("STATISTICAL", 1, False),
    ("STATISTICAL", 0, False),
    ("POSTING", 1, True),
    ("POSTING", 0, False),
]


@pytest.mark.parametrize(("kind", "legacy", "landed"), COMBINATIONS)
def test_every_type_by_posting_combination(kind, legacy, landed):
    conn = _source([("X1", kind, legacy)])
    reading = read_account_posting(conn)
    assert reading.values == {uid(1): {"posting_allowed": landed}}
    changed = legacy == 1 and kind != "POSTING"
    assert reading.normalised == ((("X1", kind),) if changed else ())
    assert reading.withheld == ()


def test_the_map_is_registered_source_only():
    assert MAP_BUILDERS["account_posting_allowed"](_source([("A", "CONTROL", 1)]), None)
    assert "account_posting_allowed" not in MAP_DESTINATION_DEPENDENCIES


@pytest.mark.parametrize("table", ["posted_ledger_line", "journal_entry_line"])
def test_guard_an_account_that_would_change_and_has_a_ledger_line_gets_no_entry(table):
    conn = _source(
        [("C1", "CONTROL", 1), ("C2", "CONTROL", 1), ("P1", "POSTING", 1)],
        **{"ledger" if table == "posted_ledger_line" else "journal": (1, 3)},
    )
    reading = read_account_posting(conn)
    assert uid(1) not in reading.values and UUID(uid(1)).hex not in reading.values  # C1: named exception downstream
    assert reading.withheld == (("C1", "CONTROL"),)
    assert reading.normalised == (("C2", "CONTROL"),)
    # a POSTING account with lines is untouched by the guard (its value does not change)
    assert any(v == {"posting_allowed": True} for v in reading.values.values())
    assert len(reading.values) == 2


def test_an_account_that_does_not_change_is_never_guarded_even_with_lines():
    conn = _source([("C0", "CONTROL", 0)], ledger=(1,), journal=(1,))
    reading = read_account_posting(conn)
    assert next(iter(reading.values.values())) == {"posting_allowed": False}
    assert reading.withheld == reading.normalised == ()


def test_a_null_legacy_flag_is_not_guessed():
    conn = _source([("N1", "POSTING", None)])
    assert read_account_posting(conn).values == {}


def test_the_accounts_spec_takes_posting_allowed_from_the_lookup():
    accounts = next(p for p in WAVE3_PAIRINGS if p.destination == "mod_accounting.accounts")
    assert accounts.lookups["posting_allowed"] == ("account_posting_allowed", "id", "posting_allowed")
    assert "posting_allowed" not in accounts.renames
    assert "T-ACCOUNT-NONPOSTING" in accounts.note


def test_receipt_section_shape_counts_and_codes_only():
    accounts = [(f"C{n:02d}", "CONTROL", 1) for n in range(15)] + [("S01", "STATISTICAL", 1), ("P01", "POSTING", 1)]
    section = account_posting_receipt(read_account_posting(_source(accounts, ledger=(17,))))
    assert section["rule"] == "T-ACCOUNT-NONPOSTING"
    assert section["count"] == 16
    assert section["by_kind"] == {"CONTROL": 15, "STATISTICAL": 1}  # the P01 ledger line is not a guard hit
    assert set(section) == {"rule", "count", "by_kind", "account_codes", "withheld_with_ledger_lines", "sha256"}
    assert section["account_codes"] == sorted(section["account_codes"])
    assert len(section["sha256"]) == 64
    assert section == account_posting_receipt(read_account_posting(_source(accounts, ledger=(17,))))
    json.dumps(section)


def test_receipt_names_the_withheld_codes_and_the_count_excludes_them():
    accounts = [("C1", "CONTROL", 1), ("C2", "CONTROL", 1), ("S1", "STATISTICAL", 1)]
    section = account_posting_receipt(read_account_posting(_source(accounts, journal=(2,))))
    assert section["count"] == 2 and section["by_kind"] == {"CONTROL": 1, "STATISTICAL": 1}
    assert section["account_codes"] == ["C1", "S1"] and section["withheld_with_ledger_lines"] == ["C2"]


def test_the_section_is_not_in_the_exceptions_hash_and_ledger_checks_are_unchanged():
    import inspect

    from erp_v2.importer import cli, ledger_complete

    source = inspect.getsource(cli.cmd_execute)
    hashed = source.split("exceptions_sha = exceptions_sha256(")[1].split(")\n    payload")[0]
    assert "account_posting" not in hashed
    assert "account_posting" not in inspect.getsource(ledger_complete)
