"""A suspended person never counts as a holder: one locked reader of party_role_grants (PR-3, F-C/F-D)."""

from __future__ import annotations

import re
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Base, Party, PartyRoleGrant, PartyType, Role, Tenant
from sqlalchemy.orm import Session

from erp_v2.identity_guard import active_holder

SRC = Path(__file__).resolve().parents[1] / "src" / "erp_v2"
ALLOWED = {"identity_guard.py", "access_cli.py", "importer/identity.py"}
TOKENS = re.compile(r"\b(PartyRoleGrant|party_role_grants|lock_grants)\b")


def test_only_the_guard_and_the_writers_touch_grants() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if str(path.relative_to(SRC)) not in ALLOWED and TOKENS.search(path.read_text())
    ]
    assert offenders == []


@pytest.fixture()
def world():
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[Tenant.__table__, Party.__table__, Role.__table__, PartyRoleGrant.__table__]
    )
    with Session(engine) as db:
        tenant, other = Tenant(id=uuid4(), slug="a", name="A"), Tenant(id=uuid4(), slug="b", name="B")
        db.add_all([tenant, other])
        db.flush()

        def person(tenant_id, *, active=True, kind=PartyType.person, slugs=("finance_approver",)):
            party = Party(id=uuid4(), tenant_id=tenant_id, party_type=kind, display_name="P", is_active=active)
            db.add(party)
            db.flush()
            for slug in slugs:
                role = db.scalar(sa.select(Role).where(Role.tenant_id == tenant_id, Role.slug == slug))
                if role is None:
                    role = Role(id=uuid4(), tenant_id=tenant_id, slug=slug, name=slug)
                    db.add(role)
                    db.flush()
                db.add(PartyRoleGrant(tenant_id=tenant_id, party_id=party.id, role_id=role.id))
            db.flush()
            return party.id

        yield db, tenant.id, other.id, person
    engine.dispose()


@pytest.mark.parametrize("lock", [False, True])
def test_active_holder_semantics(world, lock) -> None:
    db, tenant, other, person = world
    holder = person(tenant)
    assert active_holder(db, tenant, holder, ["finance_approver"], lock=lock)
    assert active_holder(db, tenant, holder, ["staff", "finance_approver"], lock=lock)
    assert not active_holder(db, tenant, holder, ["staff"], lock=lock)
    assert not active_holder(db, tenant, holder, [], lock=lock)  # fails closed on no roles
    assert not active_holder(db, other, holder, ["finance_approver"], lock=lock)  # another tenant
    assert not active_holder(db, tenant, uuid4(), ["finance_approver"], lock=lock)
    suspended = person(tenant, active=False)
    assert not active_holder(db, tenant, suspended, ["finance_approver"], lock=lock)
    assert not active_holder(db, tenant, person(tenant, kind=PartyType.organization), ["finance_approver"], lock=lock)
    db.execute(sa.update(Party).where(Party.id == holder).values(is_active=False))
    assert not active_holder(db, tenant, holder, ["finance_approver"], lock=lock)


def test_lock_takes_a_share_lock_on_the_party_only_when_asked(world, monkeypatch) -> None:
    from sqlalchemy.dialects import postgresql

    db, tenant, _other, person = world
    holder = person(tenant)
    seen: list[str] = []
    real = db.scalar

    def spy(statement, *a, **kw):
        seen.append(str(statement.compile(dialect=postgresql.dialect())))
        return real(statement, *a, **kw)

    monkeypatch.setattr(db, "scalar", spy)
    active_holder(db, tenant, holder, ["finance_approver"], lock=False)
    assert not any("FOR SHARE" in text for text in seen)
    seen.clear()
    active_holder(db, tenant, holder, ["finance_approver"], lock=True)
    assert "FOR SHARE OF parties" in seen[0] or "FOR SHARE" in seen[0]
    assert "FOR SHARE" not in seen[1]
