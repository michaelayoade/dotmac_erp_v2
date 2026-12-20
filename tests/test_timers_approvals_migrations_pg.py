"""durable-timers dt_0004 and approvals ap_0004 as the real migration identity, ``erp_owner``.

Built from ``deploy/erp-v2-db/role-closure.sql`` (the roles ERP v2 really has: ``erp_owner`` is a
non-superuser LOGIN BYPASSRLS member of ``app_admin``), on a disposable server only. Two starting
points: a fresh database, and a database sitting at the previous release's revisions (timers dt_0001,
approvals ap_0003), reached by downgrading the two lineages one step at a time.
"""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from disposable_postgres import require_disposable_postgres

from erp_v2.migrate import EXPECTED_STAMPED_HEADS, build_config, current_heads, upgrade_heads

CLOSURE = Path(__file__).resolve().parents[1] / "deploy" / "erp-v2-db" / "role-closure.sql"
PINNED = ["search_path=pg_catalog, pg_temp"]
OWNER = "erp_owner"


@pytest.fixture(scope="module")
def owner_url():
    raw_url = os.environ.get("ERP_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("ERP_TEST_POSTGRES_URL is required for hosted PostgreSQL qualification")
    admin_url = sa.make_url(raw_url)
    require_disposable_postgres(admin_url)
    assert admin_url.username == "postgres" and admin_url.database == "postgres"
    database = f"tmr_apr_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    created = False
    try:
        with admin.connect() as connection:
            # The file is several statements and its own transaction: send it as one simple query.
            connection.connection.driver_connection.execute(CLOSURE.read_text())
            connection.exec_driver_sql(f'CREATE DATABASE "{database}" OWNER {OWNER} TEMPLATE template0')
            created = True
        schema = sa.create_engine(admin_url.set(database=database), hide_parameters=True)
        try:
            with schema.begin() as connection:
                connection.exec_driver_sql("ALTER SCHEMA public OWNER TO app_admin")
                connection.exec_driver_sql(f"GRANT CREATE, USAGE ON SCHEMA public TO {OWNER}")
        finally:
            schema.dispose()
        yield admin_url.set(username=OWNER, database=database).render_as_string(hide_password=False)
    finally:
        if created:
            with admin.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
        admin.dispose()


def _scalar(url: str, sql: str):
    engine = sa.create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as connection:
            return connection.scalar(sa.text(sql))
    finally:
        engine.dispose()


def _rows(url: str, sql: str, **params):
    engine = sa.create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as connection:
            return connection.execute(sa.text(sql), params).all()
    finally:
        engine.dispose()


def _functions(url: str, schema: str):
    return _rows(
        url,
        "SELECT p.proname, p.proconfig, pg_catalog.pg_get_userbyid(p.proowner), p.prosecdef "
        "FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = :schema ORDER BY 1",
        schema=schema,
    )


def _assert_pinned(url: str) -> None:
    # Every function the two modules own, definers and trigger functions alike.
    for schema, count in (("mod_timers", 3), ("mod_approvals", 7)):
        rows = _functions(url, schema)
        assert len(rows) == count, (schema, rows)
        assert all(list(config) == PINNED for _, config, _, _ in rows), (schema, rows)


def test_the_migration_role_is_the_real_one(owner_url) -> None:
    assert _scalar(owner_url, "SELECT current_user") == OWNER
    assert _scalar(owner_url, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user") is False
    assert _scalar(owner_url, "SELECT pg_has_role(current_user, 'app_admin', 'USAGE')") is True


def test_fresh_database_reaches_the_expected_heads_as_erp_owner(owner_url) -> None:
    upgrade_heads(owner_url)
    assert current_heads(owner_url) == tuple(sorted(EXPECTED_STAMPED_HEADS))
    _assert_pinned(owner_url)
    # dt_0004 runs as, and leaves ownership with, app_admin; ap_0004's functions stay with erp_owner.
    assert {o for _, _, o, definer in _functions(owner_url, "mod_timers") if definer} == {"app_admin"}
    assert {o for _, _, o, definer in _functions(owner_url, "mod_approvals") if definer} == {OWNER}


def test_database_at_the_previous_release_upgrades_as_erp_owner(owner_url) -> None:
    config = build_config(owner_url)
    command.downgrade(config, "dt_0001_durable_timers")
    command.downgrade(config, "ap_0003_withdrawals")
    heads = set(current_heads(owner_url))
    assert {"dt_0001_durable_timers", "ap_0003_withdrawals"} <= heads
    assert "dt_0004_definer_pg_temp" not in heads and "ap_0004_definer_pg_temp" not in heads
    assert _scalar(owner_url, "SELECT to_regclass('mod_timers.job_states') IS NULL") is True

    upgrade_heads(owner_url)

    assert current_heads(owner_url) == tuple(sorted(EXPECTED_STAMPED_HEADS))
    _assert_pinned(owner_url)
    assert _scalar(owner_url, "SELECT to_regclass('mod_timers.job_states') IS NOT NULL") is True
