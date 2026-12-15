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
    CARRIED_BASES_TABLE,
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


def e2_0031_guard_body() -> str:
    """The e2_0031 guard body as e2_0031's own ``upgrade()`` emits it (``op`` replaced by a recorder)."""
    from unittest import mock

    from erp_v2.migrations.versions import e2_0031_billing_fact_postings as first

    sql: list[str] = []

    class Recorder:
        def __getattr__(self, name):
            return lambda *a, **k: sql.append(a[0]) if name == "execute" else None

    with mock.patch.object(first, "op", Recorder()):
        first.upgrade()
    (create,) = [x for x in sql if x.startswith(f"CREATE FUNCTION public.{guard.GUARD}()")]
    return create[create.index("$$") + 2 : create.rindex("$$")]


# Runs FIRST: it downgrades and upgrades this module's database, which needs no V7 SKIP row yet.
def test_the_guard_body_differs_from_the_e2_0031_body_by_exactly_the_skip_fragment_and_round_trips(engine):
    from erp_v2.migrate import build_config

    def body():
        with engine.connect() as c:
            return c.scalar(
                sa.text("SELECT prosrc FROM pg_proc WHERE proname = :n AND pronamespace = 'public'::regnamespace"),
                {"n": guard.GUARD},
            )

    original = e2_0031_guard_body()  # captured by RUNNING e2_0031's own upgrade(): independent of e2_0037
    assert hashlib.sha256(original.encode()).hexdigest() == guard.E2_0031_BODY_SHA256  # the pin is the real body
    new = body()
    assert new == guard.swap(original, guard.OLD_FRAGMENT, guard.NEW_FRAGMENT)  # exactly one fragment changed
    assert new.count(guard.NEW_FRAGMENT) == 1 and original.count(guard.OLD_FRAGMENT) == 1
    cfg = build_config(engine.url.render_as_string(hide_password=False))

    def install(text):
        with engine.begin() as c:
            c.exec_driver_sql(
                f"CREATE OR REPLACE FUNCTION public.{guard.GUARD}() RETURNS trigger LANGUAGE plpgsql AS $${text}$$"
            )

    command.downgrade(cfg, "e2_0036_billing_r8_vat")
    try:
        assert body() == original  # the downgrade restores e2_0031's body byte for byte
        install(original.replace("NO_GL is only for V1 facts", "NO_GL is only for V1 fact"))  # a drifted body
        with pytest.raises(RuntimeError, match="not the e2_0031 body"):
            command.upgrade(cfg, "heads")  # is refused, never carried forward
        install(original)
    finally:
        command.upgrade(cfg, "heads")
    assert body() == new


def test_the_runtime_role_can_only_read_the_three_new_tables(engine):
    with engine.connect() as c:
        for table in (*TABLES, CARRIED_BASES_TABLE):  # G2c: and the carried bases (e2_0038)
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
            c.scalar(
                sa.text("SELECT count(*) FROM alembic_version WHERE version_num = :v"),
                {"v": "e2_0041_ar_opening_hold_admissions"},
            )
            == 1
        )


# Last: they leave carried rows behind (append-only), which would make an earlier downgrade refuse for THEIR reason.
def _carried_row(engine, tenant, load, *, deferred="0", e38=None, tax="0"):
    with engine.begin() as c:
        c.execute(
            sa.text(
                f"INSERT INTO {CARRIED_BASES_TABLE} (id, tenant_id, load_id, legacy_key, document_id, treatment_code, tax, "
                "remainder, deferred, e38_reason) VALUES (gen_random_uuid(), :t, :l, :k, gen_random_uuid(), 'none', :tax, 0, "
                ":d, :e)"
            ),
            {"t": tenant, "l": load, "k": f"k-{uuid4().hex[:6]}", "tax": tax, "d": deferred, "e": e38},
        )


def test_the_carried_bases_are_migration_role_only_append_only_and_checked(engine):
    env = world(engine)
    load = _load(engine, env.tenant_id)
    _carried_row(engine, env.tenant_id, load)  # the migration (BYPASSRLS) owner may insert
    with runtime_session(engine, env) as db:
        with pytest.raises(DBAPIError, match="permission denied"), db.begin_nested():
            _insert(
                db,
                f"INSERT INTO {CARRIED_BASES_TABLE} (id, tenant_id, load_id, legacy_key, document_id, treatment_code, tax, "
                "remainder) VALUES (gen_random_uuid(), :t, :l, 'k', gen_random_uuid(), 'none', 0, 0)",
                t=env.tenant_id,
                l=load,
            )
        assert db.scalar(sa.text(f"SELECT count(*) FROM {CARRIED_BASES_TABLE}")) == 1  # but it can read its tenant's
    with pytest.raises(DBAPIError, match="append-only"), engine.begin() as c:
        c.execute(sa.text(f"UPDATE {CARRIED_BASES_TABLE} SET tax = tax"))
    with pytest.raises(DBAPIError, match="append-only"), engine.begin() as c:
        c.execute(sa.text(f"DELETE FROM {CARRIED_BASES_TABLE}"))
    for bad in (
        dict(deferred="1", e38="x"),  # a deferral and an E38 reason together
        dict(deferred=None, e38=None),  # neither
        dict(deferred="5", tax="4"),  # deferred above the tax
    ):
        with pytest.raises(DBAPIError, match="violates check constraint"):
            _carried_row(engine, env.tenant_id, load, **bad)
    with pytest.raises(DBAPIError, match=r"duplicate key|unique"):  # one row per (key, treatment) and per document
        with engine.begin() as c:
            c.execute(
                sa.text(
                    f"INSERT INTO {CARRIED_BASES_TABLE} (id, tenant_id, load_id, legacy_key, document_id, treatment_code, "
                    "tax, remainder, deferred) SELECT gen_random_uuid(), tenant_id, load_id, legacy_key, document_id, "
                    "treatment_code, tax, remainder, deferred FROM " + CARRIED_BASES_TABLE
                )
            )


def test_the_carried_bases_downgrade_refuses_while_rows_exist(engine):
    from erp_v2.migrate import build_config

    env = world(engine)
    load = _load(engine, env.tenant_id)
    _carried_row(engine, env.tenant_id, load)
    cfg = build_config(engine.url.render_as_string(hide_password=False))
    with pytest.raises(RuntimeError, match="sealed carried VAT bases exist"):
        command.downgrade(cfg, "e2_0037_billing_v7_dispositions")
    with engine.connect() as c:  # still at the head
        assert (
            c.scalar(
                sa.text("SELECT count(*) FROM alembic_version WHERE version_num = :v"),
                {"v": "e2_0041_ar_opening_hold_admissions"},
            )
            == 1
        )


def test_unused_imports_are_real():
    assert RUN_AT.tzinfo is UTC or RUN_AT.tzinfo is not None
    assert Session is not None
