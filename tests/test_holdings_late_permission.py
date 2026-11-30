"""R8 PR-4a (plan 6A.1): the opening_late_item_recorder role and reader (F1), the unwired adapter, the CLI actor.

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


def test_opening_late_item_recorder_role_is_empty_and_has_exactly_the_one_permission() -> None:
    assert "opening_late_item_recorder" in access.NEW_ROLES
    role = next(r for r in assembly.role_definitions if r.code == "opening_late_item_recorder")
    assert role.create_if_missing
    granted = {g.permission_code for g in profile().grants if g.role_code == "opening_late_item_recorder"}
    assert granted == {access.HOLDING_LATE_ITEM_RECORD} == {"erp.holdings.opening_late_item.record"}
    spec = next(s for s in access.PERMISSION_SPECS if s.code == access.HOLDING_LATE_ITEM_RECORD)
    assert spec.default_roles == ("opening_late_item_recorder",)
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

        def person(*, active=True, slugs=("opening_late_item_recorder",)):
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


def test_reader_grants_only_an_active_opening_late_item_recorder_holder(world) -> None:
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


def test_prepayment_still_refuses_and_1400_binds_the_late_adapter_without_a_reader_parameter() -> None:
    import inspect

    adapters = release.default_adapters()
    with pytest.raises(HoldingRefused) as e:
        adapters["prepayment"].execute(None, None, command={}, preview=None)  # type: ignore[arg-type]
    assert e.value.code == "prepayment_release_unavailable"
    assert isinstance(adapters["1400"], late_adapter.OpeningLateItemAdapter)
    assert "__init__" not in vars(late_adapter.OpeningLateItemAdapter)  # L5: no constructor, so nothing is injected
    source = inspect.getsource(late_adapter)
    assert "HoldingReleaseReader(db)" in source and "reader_factory" not in source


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


# ---------------------------------------------------- reader derives its role


def test_the_reader_takes_its_role_from_the_permission_spec_and_it_is_the_renamed_role() -> None:
    from erp_v2.holdings.permissions import LATE_ITEM_ROLES

    spec = next(s for s in access.PERMISSION_SPECS if s.code == access.HOLDING_LATE_ITEM_RECORD)
    assert LATE_ITEM_ROLES == spec.default_roles == ("opening_late_item_recorder",)


# ------------------------------------------------- M1: the actor branch in release_once


class _Stop(Exception):
    pass


class _FakeAdapter:
    control_code = "1400"

    def __init__(self, uses_actor: bool) -> None:
        self.uses_actor, self.seen = uses_actor, None

    def preview(self, db, tenant, *, command):
        self.seen = command
        raise _Stop


@pytest.fixture()
def release_env(monkeypatch):
    item = type("I", (), {"reclass": type("R", (), {"control_code": "1400"})(), "party": None})()
    monkeypatch.setattr(release.governance, "dual_control", lambda db, tenant: False)
    monkeypatch.setattr(release, "lock_item", lambda db, tenant, key: item)


def _once(adapter, command, **kw):
    return release.release_once(
        None,
        uuid4(),
        "k",
        command,
        adapters={"1400": adapter},
        operator="op",
        on_date=None,
        **kw,  # type: ignore[arg-type]
    )


def test_an_actor_adapter_refuses_a_missing_actor_and_an_actor_in_the_file(release_env) -> None:
    adapter = _FakeAdapter(True)
    with pytest.raises(HoldingRefused) as e:
        _once(adapter, {"kind": "debit"})
    assert e.value.code == "actor_party_required" and adapter.seen is None
    with pytest.raises(HoldingRefused) as e:
        _once(adapter, {"kind": "debit", "actor_ref": str(uuid4())}, actor_party_id=uuid4())
    assert e.value.code == "invalid_owner_command" and adapter.seen is None


def test_the_injected_actor_is_the_cli_value_and_part_of_the_command_hash(release_env) -> None:
    from erp_v2.migration_ledger.common import canonical_sha

    adapter, actor, other = _FakeAdapter(True), uuid4(), uuid4()
    original = {"kind": "debit"}
    with pytest.raises(_Stop):
        _once(adapter, original, actor_party_id=actor)
    assert adapter.seen == {"kind": "debit", "actor_ref": str(actor)} and original == {"kind": "debit"}
    # release_once hashes the same (rebound) command it hands the adapter, so the actor is bound into the receipt.
    assert canonical_sha(adapter.seen) != canonical_sha({**adapter.seen, "actor_ref": str(other)})


def test_a_non_actor_adapter_gets_the_command_unchanged_even_with_an_actor_flag(release_env) -> None:
    adapter, command = _FakeAdapter(False), {"owner": "x"}
    with pytest.raises(_Stop):
        _once(adapter, command, actor_party_id=uuid4())
    assert adapter.seen is command
    with pytest.raises(_Stop):
        _once(adapter, command)
    assert adapter.seen is command


# ------------------------------------------------ M2: parse round trips, key and party refusals


def _encode(value):
    import dataclasses
    from datetime import datetime
    from decimal import Decimal
    from enum import Enum
    from uuid import UUID

    from dotmac_kernel.money import Money

    if isinstance(value, Money):
        return {"amount": str(value.amount), "currency": value.currency.code, "minor_units": value.currency.minor_units}
    if dataclasses.is_dataclass(value):
        return {f.name: _encode(getattr(value, f.name)) for f in dataclasses.fields(value) if f.name not in ("scope",)}
    if isinstance(value, tuple):
        return [_encode(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal | UUID):
        return str(value)
    return value


def _debit(tenant):
    from datetime import UTC, datetime

    from dotmac_billing import OpeningLateSourceV1, RecordOpeningLateDebitV1
    from dotmac_billing.contracts import (
        AppliedTaxSnapshotV1,
        DueDateBasisStatus,
        DueDateBasisV1,
        PartyDocumentSnapshotV1,
        PaymentInstructionsSnapshotV1,
        PostalAddressSnapshotV1,
        PresentationAssetReferenceV1,
        ServicePeriodEvidenceV1,
        ServicePeriodStatus,
    )
    from dotmac_billing.opening_receivable_contracts import OpeningCollectionEvidenceV1, OpeningOriginalDocumentV1
    from dotmac_kernel.money import Currency, Money

    ngn, at = Currency("NGN", 2), datetime(2026, 1, 1, tzinfo=UTC)
    party = PartyDocumentSnapshotV1("Seller", PostalAddressSnapshotV1("1 Road", "NG"))
    original = OpeningOriginalDocumentV1(
        document_number="INV-1", issued_at=at, documentary_reference="ref", documentary_digest="0" * 64,
        subtotal=Money.of("100", ngn), tax_total=Money.of("7.5", ngn), grand_total=Money.of("107.5", ngn),
        seller=party, customer=party, party_tax_identities=(),
        tax_snapshots=(
            AppliedTaxSnapshotV1("vat", "NG", "pol", "1", Decimal("0.075"), Money.of("100", ngn), Money.of("7.5", ngn)),
        ),
        fx_snapshot=None, tax_evidence_ref="t", fx_evidence_ref="f", document_profile_code="p",
        document_profile_version="1", payment_instructions=PaymentInstructionsSnapshotV1("bank"),
        brand_asset=PresentationAssetReferenceV1("none"), locale="en", timezone="Africa/Lagos",
    )  # fmt: skip
    collection = OpeningCollectionEvidenceV1(
        status="unknown_unverified", subject_ref=None, service_ref=None, collection_timing=None,
        service_period=ServicePeriodEvidenceV1(ServicePeriodStatus.UNKNOWN_UNVERIFIED), due_at=None,
        due_date_basis=DueDateBasisV1(DueDateBasisStatus.UNKNOWN_UNVERIFIED, "src", "ev"),
        source_authority="legacy", evidence_ref="ev", mapping_version="1",
    )  # fmt: skip
    return RecordOpeningLateDebitV1(
        scope=TenantScope(tenant), billing_account_id=uuid4(),
        source=OpeningLateSourceV1("inst", "legacy", "inv-1"), original=original, amount=Money.of("107.5", ngn),
        collection=collection, evidence_ref="e", evidence_digest="1" * 64, actor_ref="PLACEHOLDER",
        command_id="c1", occurred_at=at,
    )  # fmt: skip


from decimal import Decimal  # noqa: E402


def test_a_valid_debit_command_round_trips_into_the_billing_command() -> None:
    tenant, actor = uuid4(), uuid4()
    want = _debit(tenant)
    body = _encode(want)
    body.pop("actor_ref")
    parsed = late_adapter.parse_command(tenant, {"kind": "debit", "actor_ref": str(actor), **body})
    assert parsed.kind == "debit" and parsed.scope == TenantScope(tenant)
    import dataclasses

    assert parsed.typed == dataclasses.replace(want, actor_ref=str(actor))


def test_a_valid_credit_command_round_trips_into_the_billing_command() -> None:
    import dataclasses

    tenant, actor = uuid4(), uuid4()
    want = _typed_credit(tenant).typed
    body = _encode(want)
    body.pop("actor_ref")
    parsed = late_adapter.parse_command(tenant, {"kind": "credit", "actor_ref": str(actor), **body})
    assert parsed.kind == "credit" and parsed.typed == dataclasses.replace(want, actor_ref=str(actor))


def test_malformed_leaves_are_refused_as_owner_command_errors_not_raw_exceptions() -> None:
    tenant, actor = uuid4(), uuid4()
    good = _encode(_typed_credit(tenant).typed)
    good.pop("actor_ref")
    base = {"kind": "credit", "actor_ref": str(actor)}
    for field, bad in (
        ("target_document_id", "not-a-uuid"),
        ("occurred_at", "yesterday"),
        ("amount", {"amount": "NaN", "currency": "NGN", "minor_units": 2}),
        ("amount", {"amount": "Infinity", "currency": "NGN", "minor_units": 2}),
        ("amount", {"amount": "1e3", "currency": "NGN", "minor_units": 2}),
        ("amount", {"amount": "5", "currency": "NG", "minor_units": 2}),
        ("evidence_digest", 5),
    ):
        with pytest.raises(HoldingRefused) as e:
            late_adapter.parse_command(tenant, {**base, **good, field: bad})
        assert e.value.code == "invalid_owner_command", (field, bad)


def test_precheck_refuses_a_debit_key_in_the_sealed_population(monkeypatch) -> None:
    tenant = uuid4()
    adapter = late_adapter.OpeningLateItemAdapter()
    cmd = late_adapter.LateCommand("debit", _debit(tenant), TenantScope(tenant))
    window = _Window("off")
    window.manifest = type("M", (), {"receivables": [type("It", (), {"source_invoice_key": "inv-1"})()]})()
    monkeypatch.setattr(late_adapter, "get_opening_window", lambda db, scope: window)
    monkeypatch.setattr(late_adapter, "get_opening_window_seal", lambda db, scope: object())
    monkeypatch.setattr(late_adapter, "get_opening_hold_list", lambda db, scope: set())
    with pytest.raises(HoldingRefused) as e:
        adapter._precheck(None, tenant, cmd)  # type: ignore[arg-type]
    assert e.value.code == "late_debit_key_in_opening_population"
    window.manifest = type("M", (), {"receivables": []})()
    assert adapter._precheck(None, tenant, cmd) == cmd.typed.billing_account_id  # type: ignore[arg-type]


class _KeysDb:
    """Stands in for the admission read (the table's CHECKs use PG regex operators, so no sqlite DDL)."""

    def __init__(self, keys) -> None:
        self.keys = keys

    def scalars(self, statement):
        from types import SimpleNamespace

        return iter(SimpleNamespace(source_account_key=k, billing_account_id=uuid4()) for k in self.keys)


def test_party_resolution_needs_exactly_one_admission() -> None:
    tenant, account = uuid4(), uuid4()
    adapter = late_adapter.OpeningLateItemAdapter()
    assert adapter._party(_KeysDb(["C1"]), tenant, account).key == "C1"  # type: ignore[arg-type]
    for keys in ([], ["C1", "C2"]):
        with pytest.raises(HoldingRefused) as e:
            adapter._party(_KeysDb(keys), tenant, account)  # type: ignore[arg-type]
        assert e.value.code == "late_party_unresolved"


def test_a_credit_target_that_does_not_resolve_is_refused(monkeypatch) -> None:
    tenant = uuid4()
    adapter = late_adapter.OpeningLateItemAdapter()
    cmd = _typed_credit(tenant)

    class _Db:
        def scalar(self, statement):
            return None

    with pytest.raises(HoldingRefused) as e:
        adapter._account_id(_Db(), tenant, cmd)  # type: ignore[arg-type]
    assert e.value.code == "late_target_unresolved"
