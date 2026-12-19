"""Bootstrap CLI end to end on real PostgreSQL: real genesis, real kernel bootstrap, the real ``erp_v2_platform`` login.

Runs only on the disposable hosted CI service (ERP_TEST_POSTGRES_URL). Every case gets its own database cloned from one
genesis template (the command refuses any database that already holds a tenant), and every command runs in a SPAWNED
subprocess because the kernel's runtime binding seal is process-global. Passwords travel in 0600 files, never argv/env.
"""

import contextlib
import io
import json
import multiprocessing
import os
import stat
from dataclasses import dataclass
from uuid import uuid4

import pytest
import sqlalchemy as sa
from disposable_postgres import require_disposable_postgres
from sqlalchemy.orm import Session

PASSWORD = "Pg-Sentinel-Pw-3f9a21"  # noqa: S105 - test sentinel
EMAIL = "Ada.Owner@Example.test"
FORBIDDEN_ENV = ("DATABASE_URL", "PLATFORM_DATABASE_URL", "MIGRATION_DATABASE_URL", "LEGACY_DATABASE_URL")
IDENTITY_TABLES = ("tenants", "parties", "party_persons", "roles", "party_role_grants", "user_credentials")
ALL_TABLES = (*IDENTITY_TABLES, "audit_events", "tenant_domains")


def test_kernel_identity_provisioning_is_importable():
    """First assert: the installed kernel wheel carries the offline bootstrap this command is built on."""
    import dotmac_kernel.identity_provisioning as module

    assert callable(module.bootstrap_tenant) and callable(module.install_identity_provisioning)


def _child(argv, env, login, barrier, queue):
    """Runs in a spawned interpreter: a clean process with no inherited runtime binding."""
    for name in FORBIDDEN_ENV:
        os.environ.pop(name, None)
    os.environ.update(env)
    out, err = io.StringIO(), io.StringIO()
    from erp_v2 import bootstrap, bootstrap_cli

    # Test seam: the production 10s lock timeout would expire while the second spawned run is still importing.
    bootstrap.LOCK_TIMEOUT = "300s"
    if login is not None:
        bootstrap_cli.REQUIRED_LOGIN = login  # test seam: aim the command at a wrong identity
    if barrier is not None:
        barrier.wait(60)
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = bootstrap_cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    queue.put((code, out.getvalue(), err.getvalue()))


@dataclass
class Scene:
    admin_url: sa.URL
    database: str
    admin_engine: sa.Engine
    owner: str
    tmp_path: object
    counter: int = 0

    def url(self, username) -> str:
        return self.admin_url.set(username=username, database=self.database).render_as_string(hide_password=False)

    def count(self, table) -> int:
        with self.admin_engine.connect() as connection:
            return connection.scalar(sa.text(f"SELECT count(*) FROM public.{table}"))  # noqa: S608 - fixed names

    def counts(self) -> dict[str, int]:
        return {table: self.count(table) for table in ALL_TABLES}

    def argv(self, *, slug="dotmac", email=EMAIL, password=PASSWORD, name="receipt"):
        self.counter += 1
        pw = self.tmp_path / f"pw{self.counter}"
        pw.write_text(password + "\n")
        pw.chmod(0o600)
        self.receipt = self.tmp_path / f"{name}{self.counter}.json"
        return [
            "tenant",
            "--slug",
            slug,
            "--name",
            "Dotmac Technologies",
            "--admin-email",
            email,
            "--admin-first-name",
            "Ada",
            "--admin-last-name",
            "Owner",
            "--password-file",
            str(pw),
            "--receipt",
            str(self.receipt),
            "--operator-ref",
            "ops-1",
        ], pw

    def spawn(self, argv, *, login_user="erp_v2_platform", wrong_login=None, barrier=None, env=None):
        ctx = multiprocessing.get_context("spawn")
        queue = ctx.Queue()
        environment = {"ERP_BOOTSTRAP_DATABASE_URL": self.url(login_user), "PLATFORM_ROOT_DOMAIN": "localhost"}
        environment.update(env or {})
        process = ctx.Process(target=_child, args=(argv, environment, wrong_login, barrier, queue))
        process.start()
        return process, queue

    def finish(self, process, queue):
        result = queue.get(timeout=600)
        process.join(60)
        return result

    def run(self, argv, **kwargs):
        return self.finish(*self.spawn(argv, **kwargs))


@pytest.fixture(scope="module")
def template():
    raw_url = os.environ.get("ERP_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("ERP_TEST_POSTGRES_URL is required for hosted PostgreSQL qualification")
    admin_url = sa.make_url(raw_url)
    require_disposable_postgres(admin_url)
    assert admin_url.get_backend_name() == "postgresql"
    assert admin_url.host in {"localhost", "127.0.0.1", "::1"} and not admin_url.query
    assert admin_url.username == "postgres" and admin_url.database == "postgres"
    from erp_v2.migrate import upgrade_heads

    suffix = uuid4().hex[:16]
    database, owner, appuser = f"bootstrap_tpl_{suffix}", f"bootstrap_owner_{suffix}", f"bootstrap_app_{suffix}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    created_roles = [owner, appuser]
    created_database = False
    try:
        with admin.connect() as connection:
            for role, options in (("app_admin", "LOGIN BYPASSRLS"), ("app_user", "LOGIN"), ("platform_api", "LOGIN")):
                if not connection.scalar(
                    sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=:role)"), {"role": role}
                ):
                    connection.exec_driver_sql(f'CREATE ROLE "{role}" {options}')
            if not connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='erp_v2_platform')")):
                connection.exec_driver_sql("CREATE ROLE erp_v2_platform LOGIN NOBYPASSRLS")
                created_roles.append("erp_v2_platform")
            connection.exec_driver_sql(
                "ALTER ROLE erp_v2_platform NOSUPERUSER NOCREATEROLE NOREPLICATION NOBYPASSRLS LOGIN INHERIT"
            )
            connection.exec_driver_sql("GRANT platform_api TO erp_v2_platform")
            connection.exec_driver_sql(f'CREATE ROLE "{owner}" LOGIN BYPASSRLS CREATEROLE')
            connection.exec_driver_sql(f'GRANT app_admin, app_user, platform_api TO "{owner}" WITH ADMIN OPTION')
            connection.exec_driver_sql(f'CREATE ROLE "{appuser}" LOGIN NOBYPASSRLS')
            connection.exec_driver_sql(f'GRANT app_user TO "{appuser}"')
            connection.exec_driver_sql(f'CREATE DATABASE "{database}" OWNER "{owner}"')
            created_database = True
        schema_admin = sa.create_engine(admin_url.set(database=database), hide_parameters=True)
        try:
            with schema_admin.begin() as connection:
                connection.exec_driver_sql("ALTER SCHEMA public OWNER TO app_admin")
                connection.exec_driver_sql(f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner}"')
        finally:
            schema_admin.dispose()
        upgrade_heads(admin_url.set(username=owner, database=database).render_as_string(hide_password=False))
        yield admin_url, admin, database, owner, appuser
    finally:
        with admin.connect() as connection:
            if created_database:
                connection.exec_driver_sql(f'DROP DATABASE "{database}" WITH (FORCE)')
            for role in reversed(created_roles):
                connection.exec_driver_sql(f'DROP ROLE IF EXISTS "{role}"')
        admin.dispose()


@pytest.fixture()
def scene(template, tmp_path):
    admin_url, admin, tpl, owner, appuser = template
    clone = f"bootstrap_{uuid4().hex[:20]}"
    with admin.connect() as connection:
        connection.execute(
            sa.text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :tpl AND pid <> pg_backend_pid()"
            ),
            {"tpl": tpl},
        )
        connection.exec_driver_sql(f'CREATE DATABASE "{clone}" TEMPLATE "{tpl}" OWNER "{owner}"')
    engine = sa.create_engine(admin_url.set(database=clone), hide_parameters=True)
    holder = Scene(admin_url, clone, engine, owner, tmp_path)
    holder.appuser = appuser
    try:
        yield holder
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE "{clone}" WITH (FORCE)')


def receipt_of(scene) -> dict:
    assert stat.S_IMODE(os.stat(scene.receipt).st_mode) == 0o600
    text = scene.receipt.read_text()
    assert PASSWORD not in text and EMAIL.lower() not in text.lower() and "postgresql" not in text
    return json.loads(text)


def test_happy_path_writes_exactly_the_designed_state(scene):
    from dotmac_kernel.security import verify_password

    argv, _ = scene.argv()
    code, out, err = scene.run(argv)
    assert code == 0, (out, err)
    assert PASSWORD not in out + err and EMAIL.lower() not in (out + err).lower()
    assert scene.counts() == {
        "tenants": 1,
        "parties": 1,
        "party_persons": 1,
        "roles": 2,
        "party_role_grants": 1,
        "user_credentials": 1,
        "audit_events": 1,
        "tenant_domains": 0,
    }
    with scene.admin_engine.connect() as connection:
        tenant = connection.execute(sa.text("SELECT id, slug, is_active FROM public.tenants")).one()
        party = connection.execute(sa.text("SELECT id, email, display_name FROM public.parties")).one()
        roles = {r[0] for r in connection.execute(sa.text("SELECT slug FROM public.roles"))}
        granted = connection.scalar(
            sa.text("SELECT r.slug FROM public.party_role_grants g JOIN public.roles r ON r.id = g.role_id")
        )
        credential = connection.execute(
            sa.text("SELECT id, party_id, password_hash FROM public.user_credentials")
        ).one()
        audit = connection.execute(
            sa.text("SELECT action, actor_type, source_application, details FROM public.audit_events")
        ).one()
    assert (tenant.slug, tenant.is_active) == ("dotmac", True)
    assert party.email == EMAIL.lower() and party.display_name == "Ada Owner"
    assert roles == {"admin", "staff"} and granted == "admin"
    assert credential.party_id == party.id and verify_password(PASSWORD, credential.password_hash)
    assert (audit.action, audit.actor_type, audit.source_application) == (
        "credential.password.assigned",
        "system",
        "dotmac_erp",
    )
    assert audit.details["effective_role"]["name"] == "erp_v2_platform"
    receipt = receipt_of(scene)
    assert receipt["outcome"] == "created" and receipt["refusal_code"] is None
    assert receipt["tenant_id"] == str(tenant.id) and receipt["owner_party_id"] == str(party.id)
    assert receipt["credential_id"] == str(credential.id) and receipt["database_role"] == "erp_v2_platform"
    assert receipt["slug"] == "dotmac" and receipt["operator_ref"] == "ops-1"
    assert {"audit_ref", "correlation_ref", "authority_evidence_ref", "started_at", "finished_at"} <= set(receipt)
    assert "host=dotmac.localhost" in out
    # check, after the fact: read-only, no password
    code, out, _ = scene.run(["check", "--receipt", str(scene.receipt)])
    assert code == 0 and "status=already_bootstrapped" in out and "tenants=1" in out


def test_the_first_admin_can_log_in_and_holds_no_finance_superpower(scene, template):
    from erp_v2 import access
    from erp_v2.identity_guard import active_holder
    from erp_v2.web import auth_service

    argv, _ = scene.argv()
    assert scene.run(argv)[0] == 0
    runtime = f"bootstrap_rt_{uuid4().hex[:12]}"
    with template[1].connect() as connection:
        connection.exec_driver_sql(f'CREATE ROLE "{runtime}" LOGIN NOBYPASSRLS')
        connection.exec_driver_sql(f'GRANT app_user TO "{runtime}"')
    engine = sa.create_engine(scene.admin_url.set(username=runtime, database=scene.database), hide_parameters=True)
    try:
        from dotmac_kernel.models import Party, Tenant

        with scene.admin_engine.connect() as connection:
            tenant_id = connection.scalar(sa.text("SELECT id FROM public.tenants"))
        with Session(engine) as db:
            db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_id)})
            tenant = db.get(Tenant, tenant_id)
            token = auth_service.web_login(db, tenant, EMAIL, PASSWORD)
            assert token
            party = db.scalar(sa.select(Party).where(Party.tenant_id == tenant_id))
            assert active_holder(db, tenant_id, party.id, ["admin"], lock=False)
            for spec in access.PERMISSION_SPECS:  # approve, post, treasury, payroll finalize: named roles only
                assert not active_holder(db, tenant_id, party.id, spec.default_roles, lock=False), spec.code
            db.rollback()
    finally:
        engine.dispose()
        with template[1].connect() as connection:
            connection.exec_driver_sql(f'DROP OWNED BY "{runtime}"')
            connection.exec_driver_sql(f'DROP ROLE "{runtime}"')


def test_rerun_with_the_same_slug_is_already_bootstrapped_and_never_reads_the_password(scene):
    argv, _ = scene.argv()
    assert scene.run(argv)[0] == 0
    before = scene.counts()
    argv, pw = scene.argv()
    pw.unlink()  # a password source that cannot be read: proves the refusal precedes the read
    code, out, _ = scene.run(argv)
    assert code == 3 and "already_bootstrapped" in out
    assert receipt_of(scene)["refusal_code"] == "already_bootstrapped"
    assert scene.counts() == before


def test_other_slug_and_preseeded_tenant_refuse_with_zero_writes(scene):
    argv, _ = scene.argv()
    assert scene.run(argv)[0] == 0
    before = scene.counts()
    argv, _ = scene.argv(slug="second")
    code, out, _ = scene.run(argv)
    assert code == 3 and "tenant_exists" in out and scene.counts() == before


def test_preseeded_import_destination_tenant_refuses(scene):
    with scene.admin_engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO public.tenants (id, slug, name) VALUES (:id, 'imported', 'Imported')"),
            {"id": uuid4()},
        )
    before = scene.counts()
    argv, _ = scene.argv()
    code, out, _ = scene.run(argv)
    assert code == 3 and "tenant_exists" in out and scene.counts() == before
    assert receipt_of(scene)["outcome"] == "refused"


def test_two_concurrent_bootstraps_create_exactly_one_tenant(scene):
    """Deterministic: an admin holds the tenants lock while BOTH runs queue on it, then releases it.

    Both prechecks only read, so both reach the lock. With the LOCK removed nobody ever queues and this test fails at
    the wait below, so it cannot pass on the unlocked precheck alone.
    """
    import time

    waiting_sql = sa.text(
        "SELECT count(*) FROM pg_catalog.pg_locks l JOIN pg_catalog.pg_stat_activity a ON a.pid = l.pid "
        "WHERE l.locktype = 'relation' AND NOT l.granted AND l.relation = 'public.tenants'::regclass "
        "AND a.application_name = 'dotmac-erp-v2-bootstrap'"
    )
    receipts = []
    runs = []
    holder = scene.admin_engine.connect()
    try:
        holder.exec_driver_sql("LOCK TABLE public.tenants IN SHARE ROW EXCLUSIVE MODE")
        for slug in ("alpha", "beta"):
            argv, _ = scene.argv(slug=slug, name=f"r-{slug}-")
            receipts.append(scene.receipt)
            runs.append(scene.spawn(argv))
        deadline = time.monotonic() + 240
        queued = 0
        with scene.admin_engine.connect() as watcher:
            while queued < 2 and time.monotonic() < deadline:
                queued = watcher.scalar(waiting_sql)
                if queued < 2:
                    time.sleep(0.5)
        assert queued == 2, "both runs must queue on the tenants lock"
    finally:
        holder.rollback()  # release the lock (also on failure)
        holder.close()
    codes = sorted(scene.finish(*run)[0] for run in runs)
    assert codes == [0, 3]
    assert scene.count("tenants") == 1 and scene.count("user_credentials") == 1
    outcomes = sorted(json.loads(path.read_text())["refusal_code"] or "created" for path in receipts)
    assert outcomes == ["created", "tenant_exists"]


def test_wrong_database_identities_are_refused_with_zero_writes(scene):
    argv, _ = scene.argv()
    # The owner (BYPASSRLS): refused by the ERP posture the kernel does not check.
    code, out, _ = scene.run(argv, login_user=scene.owner, wrong_login=scene.owner)
    assert code == 2 and "role_posture_refused" in out
    # A runtime-style login (member of app_user): the kernel's identity/catalog admission or the tenants lock refuses.
    argv, _ = scene.argv()
    code, out, _ = scene.run(argv, login_user=scene.appuser, wrong_login=scene.appuser)
    assert code == 2
    # The superuser.
    argv, _ = scene.argv()
    code, out, _ = scene.run(argv, login_user="postgres", wrong_login="postgres")
    assert code == 2 and "role_posture_refused" in out
    # The command itself refuses any DSN that is not erp_v2_platform.
    argv, _ = scene.argv()
    code, out, _ = scene.run(argv, login_user=scene.owner)
    assert code == 2 and "wrong_database_login" in out
    assert all(value == 0 for value in scene.counts().values())


def test_weak_password_refuses_and_nothing_persists(scene):
    argv, _ = scene.argv(password="short")  # noqa: S106
    code, out, _ = scene.run(argv)
    assert code == 2 and "short" not in out
    assert all(value == 0 for value in scene.counts().values())  # the tenant insert was rolled back too


def test_a_user_trigger_on_parties_is_refused_by_the_kernel_census(scene):
    with scene.admin_engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE FUNCTION public.bootstrap_tamper() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$"
        )
        connection.exec_driver_sql(
            "CREATE TRIGGER bootstrap_tamper BEFORE INSERT ON public.parties "
            "FOR EACH ROW EXECUTE FUNCTION public.bootstrap_tamper()"
        )
    argv, _ = scene.argv()
    code, _, _ = scene.run(argv)
    assert code == 2
    assert all(value == 0 for value in scene.counts().values())
