"""R8 PR-4a (plan 6A.1): the holding_release role and reader (F1), the unwired 1400 late-item adapter, the CLI actor.

Non-PG: the reader runs on a sqlite identity fixture; billing's own command code is exercised only up to its permission
refusal (which precedes any database access).
"""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_billing import ReverseOpeningLateItemV1
from dotmac_billing.commands import OPENING_LATE_ITEM_PERMISSION
from dotmac_billing.errors import BillingRuleViolation
from dotmac_billing.opening_late_items import reverse_opening_late_item
from dotmac_kernel.cache import TenantScope
from dotmac_kernel.models import Base, Party, PartyRoleGrant, PartyType, Role, Tenant
from sqlalchemy.orm import Session

from erp_v2 import access
from erp_v2.assembly import assembly
from erp_v2.holdings import cli as holdings_cli
from erp_v2.holdings import late_adapter, release
from erp_v2.holdings.errors import HoldingRefused
from erp_v2.holdings.permissions import HoldingReleaseReader


def profile():
    return next(p for p in access.ROLE_GRANT_PROFILES if p.code == access.PROFILE_CODE)


# ------------------------------------------------------------------ access.py


def test_holding_release_role_is_empty_and_has_exactly_the_one_permission() -> None:
    assert "holding_release" in access.NEW_ROLES
    role = next(r for r in assembly.role_definitions if r.code == "holding_release")
    assert role.create_if_missing
    granted = {g.permission_code for g in profile().grants if g.role_code == "holding_release"}
    assert granted == {access.HOLDING_LATE_ITEM_RECORD} == {"erp.holdings.opening_late_item.record"}
    spec = next(s for s in access.PERMISSION_SPECS if s.code == access.HOLDING_LATE_ITEM_RECORD)
    assert spec.default_roles == ("holding_release",)
    assert access.PROFILE_VERSION == 8


def test_admin_and_staff_hold_nothing_new() -> None:
    for role in ("admin", "staff"):
        assert access.HOLDING_LATE_ITEM_RECORD not in {
            g.permission_code for g in profile().grants if g.role_code == role
        }


# ---------------------------------------------------------------- the reader


@pytest.fixture()
def world():
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(
        engine, tables=[Tenant.__table__, Party.__table__, Role.__table__, PartyRoleGrant.__table__]
    )
    with Session(engine) as db:
        tenant = Tenant(id=uuid4(), slug="a", name="A")
        db.add(tenant)
        db.flush()

        def person(*, active=True, slugs=("holding_release",)):
            party = Party(
                id=uuid4(), tenant_id=tenant.id, party_type=PartyType.person, display_name="P", is_active=active
            )
            db.add(party)
            db.flush()
            for slug in slugs:
                role = db.scalar(sa.select(Role).where(Role.tenant_id == tenant.id, Role.slug == slug))
                if role is None:
                    role = Role(id=uuid4(), tenant_id=tenant.id, slug=slug, name=slug)
                    db.add(role)
                    db.flush()
                db.add(PartyRoleGrant(tenant_id=tenant.id, party_id=party.id, role_id=role.id))
            db.flush()
            return str(party.id)

        yield db, tenant.id, person
    engine.dispose()


def test_reader_grants_only_an_active_holding_release_holder(world) -> None:
    db, tenant, person = world
    reader, scope = HoldingReleaseReader(db), TenantScope(tenant)
    code = OPENING_LATE_ITEM_PERMISSION
    assert reader.holds(scope=scope, actor_ref=person(), code=code)
    # F1 deny: an ERP tenant admin (and admin+staff) without the role is refused.
    assert not reader.holds(scope=scope, actor_ref=person(slugs=("admin",)), code=code)
    assert not reader.holds(scope=scope, actor_ref=person(slugs=("admin", "staff")), code=code)
    assert not reader.holds(scope=scope, actor_ref=person(slugs=()), code=code)
    assert not reader.holds(scope=scope, actor_ref=person(active=False), code=code)  # suspended holder
    assert not reader.holds(scope=TenantScope(uuid4()), actor_ref=person(), code=code)  # another tenant


def test_reader_refuses_every_other_code_and_malformed_actors(world) -> None:
    db, tenant, person = world
    reader, scope = HoldingReleaseReader(db), TenantScope(tenant)
    holder = person()
    for code in ("billing.withholding.release", "billing.withholding.freeze", access.HOLDING_LATE_ITEM_RECORD, ""):
        assert not reader.holds(scope=scope, actor_ref=holder, code=code)
    for actor in ("", "operator-ref", holder.upper(), holder.replace("-", ""), str(uuid4())):
        assert not reader.holds(scope=scope, actor_ref=actor, code=OPENING_LATE_ITEM_PERMISSION)
    assert not reader.holds(scope=object(), actor_ref=holder, code=OPENING_LATE_ITEM_PERMISSION)  # type: ignore[arg-type]


def test_billing_refuses_an_admin_without_the_role_with_the_billing_code(world) -> None:
    db, tenant, person = world
    command = ReverseOpeningLateItemV1(TenantScope(tenant), uuid4(), person(slugs=("admin",)), "cmd-1", "test")
    with pytest.raises(BillingRuleViolation) as e:
        reverse_opening_late_item(db, scope=TenantScope(tenant), command=command, permissions=HoldingReleaseReader(db))
    assert e.value.code == "billing.opening_late_item_permission_denied"


# --------------------------------------------------------- unwired adapter


def test_1400_and_prepayment_still_refuse_and_the_late_adapter_is_not_default() -> None:
    adapters = release.default_adapters()
    for code, refusal in (("1400", "ar_release_requires_r8_vat"), ("prepayment", "prepayment_release_unavailable")):
        with pytest.raises(HoldingRefused) as e:
            adapters[code].execute(None, None, command={}, preview=None)  # type: ignore[arg-type]
        assert e.value.code == refusal
    assert not any(isinstance(a, late_adapter.OpeningLateItemAdapter) for a in adapters.values())


def test_the_command_parser_is_strict_and_supplies_scope_and_actor_itself() -> None:
    tenant = uuid4()
    for bad in ({}, {"kind": "reversal"}, {"kind": "debit", "scope": {}}):
        with pytest.raises(HoldingRefused):
            late_adapter.parse_command(tenant, bad)
    with pytest.raises(HoldingRefused) as e:
        late_adapter.parse_command(tenant, {"kind": "debit"})
    assert e.value.code == "actor_party_required"
    with pytest.raises(HoldingRefused) as e:
        late_adapter.parse_command(tenant, {"kind": "credit", "actor_ref": str(uuid4()), "amount": {}})
    assert e.value.code == "invalid_owner_command"


class _Window:
    def __init__(self, dual_control: str) -> None:
        self.dual_control, self.manifest = dual_control, type("M", (), {"receivables": []})()


def _typed_credit(tenant):
    from datetime import UTC, datetime

    from dotmac_billing import OpeningLateSourceV1, RecordOpeningLateCreditV1
    from dotmac_kernel.money import Currency, Money

    ngn = Currency("NGN", 2)
    return late_adapter.LateCommand(
        "credit",
        RecordOpeningLateCreditV1(
            scope=TenantScope(tenant),
            source=OpeningLateSourceV1("inst", "legacy", "cn-1", "CN-1"),
            source_total=Money.of("10", ngn),
            target_document_id=uuid4(),
            amount=Money.of("5", ngn),
            evidence_ref="e",
            evidence_digest="0" * 64,
            actor_ref=str(uuid4()),
            command_id="c",
            occurred_at=datetime.now(UTC),
        ),
        TenantScope(tenant),
    )


def test_precheck_refuses_dual_control_on_unsealed_and_held(monkeypatch) -> None:
    tenant, account = uuid4(), uuid4()
    adapter = late_adapter.OpeningLateItemAdapter()
    cmd = _typed_credit(tenant)
    monkeypatch.setattr(adapter, "_account_id", lambda db, t, c: account)
    state = {"window": _Window("off"), "seal": object(), "held": set()}
    monkeypatch.setattr(late_adapter, "get_opening_window", lambda db, scope: state["window"])
    monkeypatch.setattr(late_adapter, "get_opening_window_seal", lambda db, scope: state["seal"])
    monkeypatch.setattr(late_adapter, "get_opening_hold_list", lambda db, scope: state["held"])
    assert adapter._precheck(None, tenant, cmd) == account  # type: ignore[arg-type]
    for change, code in (
        ({"window": _Window("on")}, "late_dual_control_on"),
        ({"window": None}, "late_window_missing"),
        ({"seal": None}, "late_window_not_sealed"),
        ({"held": {account}}, "late_account_held"),
    ):
        state.update({"window": _Window("off"), "seal": object(), "held": set(), **change})
        with pytest.raises(HoldingRefused) as e:
            adapter._precheck(None, tenant, cmd)  # type: ignore[arg-type]
        assert e.value.code == code


# ------------------------------------------------------------------- the CLI


def test_the_cli_release_requires_a_uuid_actor_party_id() -> None:
    base = ["release", "--spec", "s", "--receipt", "r", "--exception", "k", "--owner-command", "c"]  # fmt: skip
    with pytest.raises(SystemExit):
        holdings_cli.parser().parse_args(base)
    with pytest.raises(SystemExit):
        holdings_cli.parser().parse_args([*base, "--actor-party-id", "not-a-uuid"])
    args = holdings_cli.parser().parse_args([*base, "--actor-party-id", str(uuid4())])
    assert args.actor_party_id is not None and args.operator_ref is None
