"""Governed role revocation takes effect on the operator's NEXT protected request (real PostgreSQL).

Hosted CI only (ERP_TEST_POSTGRES_URL), like test_journals_pg. The operation is "prepare a manual journal"
(POST /finance/journals, permission ``erp.finance.journals.prepare``, bound to the ``finance_preparer`` role), whose
durable side effect is one ``erp_manual_journals`` row, one accounting journal with its lines and one audit row.

Contract under test (Starter ``dotmac_kernel`` 0.1.0a111, deps.py ``authenticate_request`` / ``_holds_any_role``):
the session is validated and the role grants are re-read from the database on every request; nothing is cached, so
removing a grant refuses the very next request even though the signed-in session cookie is still valid. The
refusal is 403 (authenticated but not permitted), not a login redirect.

No authentication, permission, tenant-resolution or CSRF dependency is replaced. The only substitution is the
database-session provider, which hands each request its own committed-visibility session on the test engine
(the production runtime does the same through ``resolve_database_runtime``).

Not covered here: other protected routes (the guard is the same ``permission_guard`` seam), token/session expiry,
and ``Party.is_active`` suspension (see test_grant_reads_guard for the holder reader).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_accounting.models import JournalEntry, JournalLine
from dotmac_kernel import create_app
from dotmac_kernel.audit import AuditEvent
from dotmac_kernel.audit_actions import AuditActionRegistry, install_audit_actions
from dotmac_kernel.config import settings
from dotmac_kernel.deps import get_db
from dotmac_kernel.features import FeatureManifest
from dotmac_kernel.middleware import tenant as tenant_middleware
from dotmac_kernel.models import AuthSession, PartyRoleGrant, Role, Tenant
from dotmac_kernel.security import hash_token, issue_access_token
from dotmac_kernel.setting_domains import SettingDomainRegistry, install_setting_domains
from dotmac_kernel.setting_scopes import ScopeKindRegistry, install_scope_kinds
from dotmac_kernel.setting_value_types import SettingValueTypeRegistry, install_setting_value_types
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from test_access_cli_pg import Runner
from test_journals_pg import DAY
from test_journals_pg import seed as journal_seed
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2 import access
from erp_v2.access import access_feature
from erp_v2.assembly import assembly
from erp_v2.journals import service
from erp_v2.journals.models import ManualJournal
from erp_v2.journals.routes import journals_web_feature

PATH = "/finance/journals"


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


@pytest.fixture(autouse=True, scope="module")
def _registries():
    manifests = [journals_web_feature, access_feature, FeatureManifest(name="kernel_stub")]
    install_audit_actions(AuditActionRegistry.from_manifests(manifests))
    install_setting_domains(SettingDomainRegistry.from_manifests(manifests))
    install_setting_value_types(SettingValueTypeRegistry.from_manifests(manifests))
    install_scope_kinds(ScopeKindRegistry.from_manifests(manifests))


class World:
    def __init__(self, engine, env, slug, tokens, operator, control):
        self.engine, self.env, self.slug, self.tokens = engine, env, slug, tokens
        self.operator, self.control = operator, control

    def counts(self) -> dict[str, int]:
        t = self.env.tenant_id
        with Session(self.engine) as db:

            def n(model, *where):
                return db.scalar(sa.select(sa.func.count()).select_from(model).where(model.tenant_id == t, *where))

            return {
                "manual_journals": n(ManualJournal),
                "journals": n(JournalEntry),
                "journal_lines": n(JournalLine),
                "prepared_audits": n(AuditEvent, AuditEvent.action == service.AUDIT_PREPARED),
            }

    def held(self, party_id) -> set[str]:
        with Session(self.engine) as db:
            return set(
                db.scalars(
                    sa.select(Role.slug)
                    .join(PartyRoleGrant, PartyRoleGrant.role_id == Role.id)
                    .where(PartyRoleGrant.tenant_id == self.env.tenant_id, PartyRoleGrant.party_id == party_id)
                )
            )

    def revoke_audits(self) -> list[AuditEvent]:
        with Session(self.engine) as db:
            return list(
                db.scalars(
                    sa.select(AuditEvent).where(
                        AuditEvent.tenant_id == self.env.tenant_id, AuditEvent.action == access.AUDIT_ROLE_REVOKED
                    )
                )
            )


@pytest.fixture()
def world(engine, monkeypatch):
    env = journal_seed(engine)
    with Session(engine) as db:
        slug = db.scalar(sa.select(Tenant.slug).where(Tenant.id == env.tenant_id))
        roles = {}
        for role_slug in ("staff", "finance_preparer"):
            roles[role_slug] = Role(tenant_id=env.tenant_id, slug=role_slug, name=role_slug)
            db.add(roles[role_slug])
        db.flush()
        operator, control = env.parties["preparer"], env.parties["requester"]
        tokens = {}
        for name, party_id in (("operator", operator), ("control", control)):
            for role_slug in ("staff", "finance_preparer"):
                db.add(PartyRoleGrant(tenant_id=env.tenant_id, party_id=party_id, role_id=roles[role_slug].id))
            token, expires_at = issue_access_token(party_id, env.tenant_id)
            db.add(
                AuthSession(
                    tenant_id=env.tenant_id, party_id=party_id, token_hash=hash_token(token), expires_at=expires_at
                )
            )
            tokens[name] = token
        db.commit()

    host = f"{slug}.erp.test"
    monkeypatch.setattr(settings, "csrf_enabled", True)
    monkeypatch.setattr(settings, "platform_root_domain", "erp.test")
    monkeypatch.setattr(settings, "trusted_hosts", host)
    monkeypatch.setattr(settings, "rate_limit_requests", 10000)

    @contextmanager
    def resolver_session():
        with Session(engine) as db:
            yield db

    def request_session():
        with Session(engine) as db:  # a fresh session per request, committed on success
            yield db
            db.commit()

    monkeypatch.setattr(tenant_middleware, "resolver_session", resolver_session)
    app = create_app(replace(assembly, web_enabled=True, database_runtime=None, require_database_runtime=False))
    app.dependency_overrides[get_db] = request_session
    client = TestClient(app, base_url=f"http://{host}", follow_redirects=False)
    try:
        yield World(engine, env, slug, tokens, operator, control), client
    finally:
        client.close()
        app.dependency_overrides.clear()


def sign_in(client: TestClient, token: str) -> str:
    client.cookies.clear()
    client.cookies.set("access_token", token)
    assert client.get("/login").status_code == 200  # issues the CSRF cookie the way a browser would
    return client.cookies.get("csrf_token")


def prepare(client: TestClient, w: World, csrf: str):
    return client.post(
        PATH,
        data={
            "csrf_token": csrf,
            "request_id": str(uuid4()),
            "posting_date": DAY.isoformat(),
            "kind": "STANDARD",
            "description": "Access revocation probe",
            "evidence_ref": "SUB-REPORT-1",
            "account_1": str(w.env.accounts["1000"]),
            "debit_1": "100",
            "account_2": str(w.env.accounts["4000"]),
            "credit_2": "100",
        },
    )


def test_revoked_operator_is_refused_on_the_next_request_with_no_new_side_effect(world, runner_factory):
    w, client = world
    runner = runner_factory(w.engine)

    # (a) allowed use: the signed-in operator prepares a journal (303 to the new journal page).
    csrf = sign_in(client, w.tokens["operator"])
    first = prepare(client, w, csrf)
    assert first.status_code == 303 and first.headers["location"].startswith(PATH + "/"), (
        "falsifies: a finance_preparer cannot use the route at all, so every later refusal would be vacuous"
    )
    after_first = w.counts()
    assert after_first == {"manual_journals": 1, "journals": 1, "journal_lines": 2, "prepared_audits": 1}

    # (b) governed revocation through the real CLI path, with its audit record. The session is NOT revoked.
    code, receipt = runner.run("revoke-apply", w.env.tenant_id, [(w.operator, "finance_preparer")])
    assert code == 0 and receipt["access"]["revokes"] == 1, (
        "falsifies: the revoke path did not remove the grant, so the refusal below proves nothing about revocation"
    )
    assert w.held(w.operator) == {"staff"}
    events = w.revoke_audits()
    assert len(events) == 1 and events[0].entity_id == str(w.operator)
    assert events[0].details["role"] == "finance_preparer", "falsifies: revoke audits the wrong role"
    with Session(w.engine) as db:
        live = db.scalar(
            sa.select(sa.func.count())
            .select_from(AuthSession)
            .where(AuthSession.party_id == w.operator, AuthSession.revoked_at.is_(None))
        )
    assert live == 1, "falsifies: the refusal comes from session revocation rather than from the permission re-read"

    # (c) the SAME cookie, on the NEXT request, is refused as 403 (authenticated, not permitted); not a login bounce.
    second = prepare(client, w, csrf)
    assert second.status_code == 403, (
        "falsifies: permissions are cached (or the session outlives its roles) so a revoked operator keeps working"
    )
    assert client.get(PATH).status_code == 403, "falsifies: only the write is guarded and the register still opens"

    # (d) no new side effect: exact row counts equal the post-first-call state.
    assert w.counts() == after_first, "falsifies: a refused request still wrote a journal, line or audit row"

    # (e) the unaffected control operator can still perform the operation.
    control_csrf = sign_in(client, w.tokens["control"])
    ok = prepare(client, w, control_csrf)
    assert ok.status_code == 303, "falsifies: revocation of one party removed access for others (over-broad revoke)"
    assert w.counts() == {"manual_journals": 2, "journals": 2, "journal_lines": 4, "prepared_audits": 2}
    assert w.held(w.control) == {"staff", "finance_preparer"}


@pytest.fixture()
def runner_factory(tmp_path, monkeypatch):
    return lambda engine: Runner(engine, tmp_path, monkeypatch)
