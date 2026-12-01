"""The descriptor's [database] expectations against a real genesis database.

Runs only on the disposable hosted CI service (ERP_TEST_POSTGRES_URL). The
expected schemas and the isolation objects in deploy/product.toml are derived
from the migrated database here, never trusted from a hand-written list.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

SPEC = tomllib.loads((Path(__file__).resolve().parents[1] / "deploy" / "product.toml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def engine():
    raw_url = os.environ.get("ERP_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("ERP_TEST_POSTGRES_URL is required for hosted PostgreSQL qualification")
    admin_url = sa.make_url(raw_url)
    assert os.environ.get("GITHUB_ACTIONS") == "true"
    assert admin_url.host in {"localhost", "127.0.0.1", "::1"} and not admin_url.query
    assert admin_url.username == "postgres" and admin_url.database == "postgres"
    from erp_v2.migrate import upgrade_heads

    suffix = uuid4().hex
    database, owner = f"deploy_unit_{suffix}", f"du_owner_{suffix}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    owner_engine = None
    created_database = created_owner = False
    try:
        with admin.connect() as connection:
            for role, options in (("app_admin", "LOGIN BYPASSRLS"), ("app_user", "LOGIN"), ("platform_api", "LOGIN")):
                if not connection.scalar(
                    sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=:role)"), {"role": role}
                ):
                    connection.exec_driver_sql(f'CREATE ROLE "{role}" {options}')
            connection.exec_driver_sql(f'CREATE ROLE "{owner}" LOGIN BYPASSRLS CREATEROLE')
            created_owner = True
            connection.exec_driver_sql(f'GRANT app_admin, app_user, platform_api TO "{owner}" WITH ADMIN OPTION')
            connection.exec_driver_sql(f'CREATE DATABASE "{database}" OWNER "{owner}"')
            created_database = True
        schema_admin = sa.create_engine(admin_url.set(database=database), hide_parameters=True)
        try:
            with schema_admin.begin() as connection:
                connection.exec_driver_sql("ALTER SCHEMA public OWNER TO app_admin")
                connection.exec_driver_sql(f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner}"')
        finally:
            schema_admin.dispose()
        owner_url = admin_url.set(username=owner, database=database)
        upgrade_heads(owner_url.render_as_string(hide_password=False))
        owner_engine = sa.create_engine(owner_url, hide_parameters=True)
        yield owner_engine
    finally:
        if owner_engine is not None:
            owner_engine.dispose()
        with admin.connect() as connection:
            if created_database:
                connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
            if created_owner:
                connection.exec_driver_sql(f'DROP ROLE "{owner}"')
        admin.dispose()


def test_expected_schemas_equal_the_genesis_schemas(engine) -> None:
    # Every non-system schema, like the capture enumeration; no "has tables" filter.
    with engine.connect() as connection:
        found = sorted(
            connection.scalars(
                sa.text(
                    "SELECT nspname FROM pg_namespace "
                    "WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'"
                )
            )
        )
    assert sorted(SPEC["database"]["expected_schemas"]) == found


# Roles the kernel and assembly migrations create (the fixture's own roles are not evidence).
MIGRATION_ROLES = ("outbox_dispatcher", "platform_outbox_dispatcher", "erp_billing_opening_writer")


def test_migration_created_roles_match_the_declared_attributes(engine) -> None:
    declared = {r["name"]: r for r in SPEC["database"]["roles"]}
    with engine.connect() as connection:
        for name in MIGRATION_ROLES:
            row = connection.execute(
                sa.text("SELECT rolcanlogin, rolbypassrls, rolinherit, rolsuper FROM pg_roles WHERE rolname = :n"),
                {"n": name},
            ).one_or_none()
            assert row is not None, f"{name} is declared but genesis did not create it"
            assert row.rolsuper is False
            assert row.rolcanlogin is declared[name]["login"], name
            assert row.rolbypassrls is declared[name].get("bypassrls", False), name
            members = sorted(
                connection.scalars(
                    sa.text(
                        "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid "
                        "JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = :n"
                    ),
                    {"n": name},
                )
            )
            assert members == sorted(declared[name].get("member_of", [])), name


def test_no_security_definer_function_is_public_executable(engine) -> None:
    # The backup login must not gain a write path through a PUBLIC-executable SECURITY DEFINER
    # function (review b8a2a4b6 H-1b/M-2). If this lists any, they become function-scope
    # isolation denials for erp_v2_backup in deploy/product.toml.
    with engine.connect() as connection:
        found = sorted(
            connection.scalars(
                sa.text(
                    "SELECT n.nspname || '.' || p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                    "WHERE p.prosecdef AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema' "
                    "AND has_function_privilege('public', p.oid, 'EXECUTE')"
                )
            )
        )
    assert found == []


def test_isolation_objects_exist_in_the_genesis_database(engine) -> None:
    with engine.connect() as connection:
        for invariant in SPEC["database"]["isolation"]:
            for qualified in invariant["objects"]:
                schema, name = qualified.split(".", 1)
                assert connection.scalar(
                    sa.text("SELECT to_regclass(:q) IS NOT NULL"), {"q": f'"{schema}"."{name}"'}
                ), qualified
