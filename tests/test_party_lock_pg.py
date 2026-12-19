"""PR-3 lock proof on real PostgreSQL: the party row lock is really taken, under the runtime role.

Two sessions. A plays the kernel suspend path (plain ``SELECT ... FOR UPDATE`` on the party, then the
``is_active`` UPDATE, uncommitted). B is the app's runtime role (member of ``app_user``, FORCE-RLS tenant GUC set)
with a short ``lock_timeout``. B's ``web_login`` and ``active_holder(lock=True)`` must BLOCK (time out) instead of
reading the stale row; after A commits the suspension, both give the suspended answer.

Runs only on the disposable hosted CI service (ERP_TEST_POSTGRES_URL).
"""

from __future__ import annotations

import hashlib
import json
import os
from uuid import uuid4

import pytest
import sqlalchemy as sa
from disposable_postgres import require_disposable_postgres
from dotmac_kernel.models import (
    AuthSession,
    Party,
    PartyPerson,
    PartyRoleGrant,
    PartyType,
    Role,
    Tenant,
    UserCredential,
)
from dotmac_kernel.security import hash_password
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from test_payee_bulk_cli import row

from erp_v2.identity_guard import active_holder
from erp_v2.web import auth_service

PASSWORD = "s3cret-pass-pg"  # noqa: S105


@pytest.fixture(scope="module")
def engines():
    raw_url = os.environ.get("ERP_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("ERP_TEST_POSTGRES_URL is required for hosted PostgreSQL qualification")
    admin_url = sa.make_url(raw_url)
    require_disposable_postgres(admin_url)
    assert admin_url.get_backend_name() == "postgresql"
    assert admin_url.host in {"localhost", "127.0.0.1", "::1"} and not admin_url.query
    assert admin_url.username == "postgres" and admin_url.database == "postgres"
    from erp_v2.migrate import upgrade_heads

    suffix = uuid4().hex
    database, owner, runtime = f"party_lock_{suffix}", f"party_owner_{suffix}", f"party_rt_{suffix}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    owner_engine = runtime_engine = None
    created_database = False
    created_roles: list[str] = []
    try:
        with admin.connect() as connection:
            for role, options in (("app_admin", "LOGIN BYPASSRLS"), ("app_user", "LOGIN"), ("platform_api", "LOGIN")):
                if not connection.scalar(
                    sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=:role)"), {"role": role}
                ):
                    connection.exec_driver_sql(f'CREATE ROLE "{role}" {options}')
            connection.exec_driver_sql(f'CREATE ROLE "{owner}" LOGIN BYPASSRLS CREATEROLE')
            created_roles.append(owner)
            connection.exec_driver_sql(f'GRANT app_admin, app_user, platform_api TO "{owner}" WITH ADMIN OPTION')
            connection.exec_driver_sql(f'CREATE ROLE "{runtime}" LOGIN')  # no BYPASSRLS, no ownership
            created_roles.append(runtime)
            connection.exec_driver_sql(f'GRANT app_user TO "{runtime}"')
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
        runtime_engine = sa.create_engine(admin_url.set(username=runtime, database=database), hide_parameters=True)
        yield owner_engine, runtime_engine
    finally:
        for engine in (owner_engine, runtime_engine):
            if engine is not None:
                engine.dispose()
        with admin.connect() as connection:
            if created_database:
                connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
            for role in reversed(created_roles):
                connection.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')
        admin.dispose()


@pytest.fixture()
def scene(engines):
    owner_engine, runtime_engine = engines
    tenant_id, party_id = uuid4(), uuid4()
    email = f"ada-{party_id.hex[:8]}@example.test"
    with Session(owner_engine) as db:
        db.add(Tenant(id=tenant_id, slug=f"t{tenant_id.hex[:24]}", name="Lock"))
        db.flush()
        role = Role(tenant_id=tenant_id, slug="finance_approver", name="Approver")
        db.add(role)
        db.add(Party(id=party_id, tenant_id=tenant_id, party_type=PartyType.person, display_name="Ada", email=email))
        db.flush()
        db.add(PartyPerson(party_id=party_id, first_name="Ada", last_name="L"))
        db.add(PartyRoleGrant(tenant_id=tenant_id, party_id=party_id, role_id=role.id))
        db.add(UserCredential(tenant_id=tenant_id, party_id=party_id, password_hash=hash_password(PASSWORD)))
        db.commit()
    return owner_engine, runtime_engine, tenant_id, party_id, email


def _runtime_session(runtime_engine, tenant_id) -> Session:
    db = Session(runtime_engine)
    db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_id)})
    db.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
    return db


def _suspender(owner_engine, party_id) -> Session:
    """Session A: the kernel suspend path. Plain FOR UPDATE on the party, then the UPDATE, uncommitted."""
    a = Session(owner_engine)
    a.execute(sa.select(Party.id).where(Party.id == party_id).with_for_update()).all()
    a.execute(sa.update(Party).where(Party.id == party_id).values(is_active=False))
    return a


def _sessions(owner_engine, tenant_id) -> int:
    with Session(owner_engine) as db:
        return db.scalar(sa.select(sa.func.count()).select_from(AuthSession).where(AuthSession.tenant_id == tenant_id))


def test_runtime_role_can_log_in_and_check_holders_unlocked_by_anyone(scene) -> None:
    owner_engine, runtime_engine, tenant_id, party_id, email = scene
    db = _runtime_session(runtime_engine, tenant_id)
    try:
        tenant = db.get(Tenant, tenant_id)
        assert auth_service.web_login(db, tenant, email, PASSWORD)
        assert active_holder(db, tenant_id, party_id, ["finance_approver"], lock=True)
        db.commit()
    finally:
        db.close()
    assert _sessions(owner_engine, tenant_id) == 1


def test_web_login_blocks_on_a_concurrent_suspension_then_sees_it(scene) -> None:
    owner_engine, runtime_engine, tenant_id, party_id, email = scene
    a = _suspender(owner_engine, party_id)
    try:
        b = _runtime_session(runtime_engine, tenant_id)
        try:
            with pytest.raises(OperationalError, match=r"lock timeout|LockNotAvailable"):
                auth_service.web_login(b, b.get(Tenant, tenant_id), email, PASSWORD)
        finally:
            b.rollback()
            b.close()
        assert _sessions(owner_engine, tenant_id) == 0
        a.commit()
    finally:
        a.close()
    b = _runtime_session(runtime_engine, tenant_id)
    try:
        assert auth_service.web_login(b, b.get(Tenant, tenant_id), email, PASSWORD) is None
        b.commit()
    finally:
        b.close()
    assert _sessions(owner_engine, tenant_id) == 0


def test_active_holder_lock_blocks_on_a_concurrent_suspension_then_sees_it(scene) -> None:
    owner_engine, runtime_engine, tenant_id, party_id, _email = scene
    a = _suspender(owner_engine, party_id)
    try:
        b = _runtime_session(runtime_engine, tenant_id)
        try:
            with pytest.raises(OperationalError, match=r"lock timeout|LockNotAvailable"):
                active_holder(b, tenant_id, party_id, ["finance_approver"], lock=True)
        finally:
            b.rollback()
            b.close()
        a.commit()
    finally:
        a.close()
    b = _runtime_session(runtime_engine, tenant_id)
    try:
        assert active_holder(b, tenant_id, party_id, ["finance_approver"], lock=True) is False
        b.commit()
    finally:
        b.close()


def test_share_lock_held_by_a_cli_blocks_the_login_and_the_suspension(scene) -> None:
    """B5: a CLI apply holding FOR SHARE makes that person's login (FOR UPDATE) wait; the lock is real."""
    owner_engine, runtime_engine, tenant_id, party_id, email = scene
    cli = Session(owner_engine)
    try:
        assert active_holder(cli, tenant_id, party_id, ["finance_approver"], lock=True)
        b = _runtime_session(runtime_engine, tenant_id)
        try:
            with pytest.raises(OperationalError, match=r"lock timeout|LockNotAvailable"):
                auth_service.web_login(b, b.get(Tenant, tenant_id), email, PASSWORD)
        finally:
            b.rollback()
            b.close()
    finally:
        cli.rollback()
        cli.close()


def test_bulk_cli_proposer_check_takes_the_lock_on_apply(scene) -> None:
    from erp_v2.payees import bulk_cli

    owner_engine, _runtime_engine, tenant_id, party_id, _email = scene
    with Session(owner_engine) as db:
        for slug in ("finance_preparer",):
            role = Role(tenant_id=tenant_id, slug=slug, name=slug)
            db.add(role)
            db.flush()
            db.add(PartyRoleGrant(tenant_id=tenant_id, party_id=party_id, role_id=role.id))
        db.commit()
    raw = json.dumps(
        dict(version=1, tenant_id=str(tenant_id), proposer_party_id=str(party_id), file_ref="b", rows=[row()])
    ).encode()
    file = bulk_cli.parse_file(raw, hashlib.sha256(raw).hexdigest())
    a = _suspender(owner_engine, party_id)
    try:
        b = Session(owner_engine)
        try:
            b.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
            # The unlocked (plan) read is not blocked by A's uncommitted change: it still sees the old row.
            bulk_cli.check_proposer(b, file, approve=False, lock=False)
            with pytest.raises(OperationalError, match=r"lock timeout|LockNotAvailable"):
                bulk_cli.check_proposer(b, file, approve=False, lock=True)
        finally:
            b.rollback()
            b.close()
        a.commit()
    finally:
        a.close()
    with Session(owner_engine) as b:
        for lock in (False, True):
            with pytest.raises(bulk_cli.BulkRefusal, match="proposer_not_authorised"):
                bulk_cli.check_proposer(b, file, approve=False, lock=lock)
