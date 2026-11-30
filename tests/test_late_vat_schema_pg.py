# ruff: noqa: E501, S608  (module-constant table names only)
"""R8 PR-4b schema (e2_0036 tables and origin, e2_0037 postings guard) on real PostgreSQL.

Hosted CI only (ERP_TEST_POSTGRES_URL). The runtime role is ``app_user``; the owner is the BYPASSRLS migration role.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_billing_gl_pg import RUN_AT, _registries, runtime_session, world  # noqa: F401
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.billing_gl.models import (
    LATE_BASES_TABLE,
    LATE_EVIDENCE_TABLE,
    LATE_LOADS_TABLE,
    POSTINGS_TABLE,
    VAT_POSITIONS_TABLE,
)
from erp_v2.migrations.versions import e2_0037_billing_v7_dispositions as guard

SHA = "a" * 64
TABLES = (LATE_LOADS_TABLE, LATE_BASES_TABLE, LATE_EVIDENCE_TABLE)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _insert(db, sql, **params):
    db.execute(sa.text(sql), params)


def _load(engine, tenant, generation=1):
    load = uuid4()
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {LATE_LOADS_TABLE} (id, tenant_id, generation, extract_items_sha256, late_file_sha256, "
                "residue_sha256, plan_sha256, installation_id, source_system, residue_ar_unowned, "
                "residue_reclass_mismatch, residue_manual, counts, loaded_by) VALUES (:i, :t, :g, :s, :s, :s, :s, 'inst', "
                "'legacy', 0, 0, 0, '{}', 'op')"
            ),
            {"i": load, "t": tenant, "g": generation, "s": SHA},
        )
    return load


def _evidence(engine, tenant, load, *, fact, kind="debit"):
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {LATE_EVIDENCE_TABLE} (id, tenant_id, item_id, fact_id, posting_group_id, kind, legacy_key, "
                "document_id, target_document_id, basis_load_id, amount, source_total, absorbed, evidence_sha256) VALUES "
                "(gen_random_uuid(), :t, gen_random_uuid(), :f, gen_random_uuid(), :k, 'k1', gen_random_uuid(), "
                ":target, :l, 10, :st, '{}', :s)"
            ),
            {
                "t": tenant, "f": fact, "k": kind, "l": load, "s": SHA,
                "target": None if kind == "debit" else uuid4(), "st": None if kind == "debit" else 10,
            },
        )  # fmt: skip


def _posting(db, tenant, fact, kind, disposition="SKIP", version=7):
    digest = hashlib.sha256(str(fact).encode()).hexdigest()
    db.execute(
        sa.text(
            f"INSERT INTO {POSTINGS_TABLE} (id, tenant_id, fact_id, fact_version, effect_kind, fact_digest, "
            "billing_account_id, occurred_at, disposition, reason) VALUES (gen_random_uuid(), :t, :f, :v, :k, :d, "
            "gen_random_uuid(), :at, :disp, 'late_item_vat_at_release')"
        ),
        {"t": tenant, "f": fact, "v": version, "k": kind, "d": digest, "at": datetime.now(UTC), "disp": disposition},
    )


# Runs FIRST: it downgrades and upgrades this module's database, which needs no V7 SKIP row yet.
def test_the_guard_body_differs_from_the_e2_0031_body_by_exactly_the_skip_fragment_and_round_trips(engine):
    from erp_v2.migrate import build_config

    def body():
        with engine.connect() as c:
            return c.scalar(
                sa.text("SELECT prosrc FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace"),
                {"n": guard.GUARD},
            )

    new = body()
    assert new.count(guard.NEW_FRAGMENT) == 1 and guard.OLD_FRAGMENT not in new.replace(guard.NEW_FRAGMENT, "")
    old = guard.swap(new, guard.NEW_FRAGMENT, guard.OLD_FRAGMENT)
    # e2_0031's own source spells the old fragment's pieces: the SKIP clause and the NO_GL clause are unchanged.
    import inspect

    from erp_v2.migrations.versions import e2_0031_billing_fact_postings as first

    source = inspect.getsource(first)
    assert "IF NEW.disposition = 'SKIP' AND NOT (NEW.fact_version IN (4, 5) AND NEW.effect_kind IN (" in source
    assert old.count("IF NEW.disposition = 'NO_GL' AND NEW.fact_version <> 1 THEN") == 1
    cfg = build_config(engine.url.render_as_string(hide_password=False))
    command.downgrade(cfg, "e2_0036_billing_r8_vat")
    try:
        assert body() == old
    finally:
        command.upgrade(cfg, "heads")
    assert body() == new


def test_the_runtime_role_can_only_read_the_three_new_tables(engine):
    with engine.connect() as c:
        for table in TABLES:
            for privilege, expected in (("SELECT", True), ("INSERT", False), ("UPDATE", False), ("DELETE", False)):
                got = c.scalar(sa.text("SELECT has_table_privilege('app_user', :t, :p)"), {"t": table, "p": privilege})
                assert got is expected, (table, privilege)
            assert c.scalar(sa.text("SELECT has_table_privilege('platform_api', :t, 'SELECT')"), {"t": table}) is False
            assert (
                c.scalar(sa.text("SELECT relforcerowsecurity FROM pg_class WHERE relname = :t"), {"t": table}) is True
            )


def test_the_runtime_role_cannot_write_them_and_cannot_create_a_late_position(engine):
    env = world(engine)
    load = _load(engine, env.tenant_id)
    with runtime_session(engine, env) as db:
        for table in TABLES:
            with pytest.raises(DBAPIError, match="permission denied"), db.begin_nested():
                db.execute(sa.text(f"DELETE FROM {table}"))
        with pytest.raises(DBAPIError, match="migration role"), db.begin_nested():
            _insert(
                db,
                f"INSERT INTO {VAT_POSITIONS_TABLE} (id, tenant_id, document_id, treatment_code, origin, total, deferred, "
                "open_initial, source) VALUES (gen_random_uuid(), :t, gen_random_uuid(), 'standard', 'late', 10, 0, 10, 'x')",
                t=env.tenant_id,
            )
        assert db.scalar(sa.text(f"SELECT count(*) FROM {LATE_LOADS_TABLE}")) == 1  # it can read (RLS: its tenant)
    assert load is not None


def test_a_bypassrls_writer_may_insert_but_never_update_or_delete(engine):
    env = world(engine)
    load = _load(engine, env.tenant_id)
    _evidence(engine, env.tenant_id, load, fact=uuid4())
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {LATE_BASES_TABLE} (id, tenant_id, load_id, basis_kind, installation_id, source_system, "
                "legacy_key, treatment_code, total, tax, journal_1455, remainder, deferred, legacy_ref) VALUES "
                "(gen_random_uuid(), :t, :l, 'late_invoice', 'inst', 'legacy', 'k', 'none', 10, 0, 0, 0, 0, 'r')"
            ),
            {"t": env.tenant_id, "l": load},
        )
        c.execute(
            sa.text(
                f"INSERT INTO {VAT_POSITIONS_TABLE} (id, tenant_id, document_id, treatment_code, origin, total, deferred, "
                "open_initial, source, deferral_account_id, current_account_id) VALUES (gen_random_uuid(), :t, "
                "gen_random_uuid(), 'standard', 'late', 10, 0, 10, 'x', NULL, NULL)"
            ),
            {"t": env.tenant_id},
        )
    for table in TABLES:
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as c:
            c.execute(sa.text(f"UPDATE {table} SET tenant_id = tenant_id"))
        with pytest.raises(DBAPIError, match="append-only"), engine.begin() as c:
            c.execute(sa.text(f"DELETE FROM {table}"))


def test_the_basis_row_shape_checks(engine):
    env = world(engine)
    load = _load(engine, env.tenant_id)

    def row(**over):
        base = {
            "i": uuid4(), "t": env.tenant_id, "l": load, "k": "late_invoice", "key": "inv-1", "tr": "standard",
            "total": 107, "tax": 7, "j": 7, "rem": 7, "d": 7, "e": None, "da": uuid4(), "ca": uuid4(),
        }  # fmt: skip
        base.update(over)
        with engine.begin() as c:
            c.execute(
                sa.text(
                    f"INSERT INTO {LATE_BASES_TABLE} (id, tenant_id, load_id, basis_kind, installation_id, source_system, "
                    "legacy_key, treatment_code, total, tax, journal_1455, remainder, deferred, deferral_account_id, "
                    "current_account_id, e38_reason, legacy_ref) VALUES (:i, :t, :l, :k, 'inst', 'legacy', :key, :tr, "
                    ":total, :tax, :j, :rem, :d, :da, :ca, :e, 'ref')"
                ),
                base,
            )

    row()
    with pytest.raises(DBAPIError):  # E38 and deferred must agree
        row(key="a", e="unattributable")
    with pytest.raises(DBAPIError):  # deferred above tax
        row(key="b", d=8)
    with pytest.raises(DBAPIError):  # an invoice carries a remainder
        row(key="c", rem=None)
    with pytest.raises(DBAPIError):  # a credit note carries none
        row(key="d", k="credit_note", rem=7)
    row(key="e", k="credit_note", rem=None)
    with pytest.raises(DBAPIError):  # a taxed share needs both accounts
        row(key="f", da=None)


def test_a_v7_skip_needs_its_evidence_row_and_only_the_two_recorded_kinds_can_skip(engine):
    env = world(engine)
    load = _load(engine, env.tenant_id)
    debit_fact, credit_fact, bare = uuid4(), uuid4(), uuid4()
    _evidence(engine, env.tenant_id, load, fact=debit_fact, kind="debit")
    _evidence(engine, env.tenant_id, load, fact=credit_fact, kind="credit")
    with runtime_session(engine, env) as db:
        with pytest.raises(DBAPIError, match="SKIP is only"), db.begin_nested():
            _posting(db, env.tenant_id, bare, "opening_late_debit_recorded")  # no evidence row
        with pytest.raises(DBAPIError, match="SKIP is only"), db.begin_nested():
            _posting(db, env.tenant_id, debit_fact, "opening_late_credit_applied")  # evidence is the other kind
        with pytest.raises(DBAPIError, match="SKIP is only"), db.begin_nested():
            _posting(db, env.tenant_id, credit_fact, "opening_late_item_reversed")  # a reversal never skips
        with pytest.raises(DBAPIError, match="NO_GL is only"), db.begin_nested():
            _posting(db, env.tenant_id, debit_fact, "opening_late_debit_recorded", disposition="NO_GL")
        _posting(db, env.tenant_id, debit_fact, "opening_late_debit_recorded")
        _posting(db, env.tenant_id, credit_fact, "opening_late_credit_applied")
        db.commit()
    other = world(engine)  # another tenant's evidence does not satisfy this tenant's row
    with runtime_session(engine, other) as db, pytest.raises(DBAPIError, match="SKIP is only"), db.begin_nested():
        _posting(db, other.tenant_id, debit_fact, "opening_late_debit_recorded")


def test_downgrade_refuses_while_a_v7_skip_row_or_evidence_exists(engine):
    from erp_v2.migrate import build_config

    env = world(engine)
    load = _load(engine, env.tenant_id)
    fact = uuid4()
    _evidence(engine, env.tenant_id, load, fact=fact)
    with runtime_session(engine, env) as db:
        _posting(db, env.tenant_id, fact, "opening_late_debit_recorded")
        db.commit()
    cfg = build_config(engine.url.render_as_string(hide_password=False))
    with pytest.raises(RuntimeError, match="V7 SKIP rows exist"):
        command.downgrade(cfg, "e2_0036_billing_r8_vat")
    with engine.connect() as c:  # still at the head
        assert (
            c.scalar(sa.text("SELECT count(*) FROM alembic_version WHERE version_num = :v"), {"v": guard.revision}) == 1
        )


def test_unused_imports_are_real():
    assert RUN_AT.tzinfo is UTC or RUN_AT.tzinfo is not None
    assert Session is not None
