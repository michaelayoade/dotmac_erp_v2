# ruff: noqa: E501
"""Holding configuration (B14.2): account keys from the run-spec, validated against the tenant chart.

Each ``migration.holding_account.<code>`` value is an account CODE or exact account NAME that must resolve to exactly
one active, postable account that is neither a control account nor a tax-role account. The value is, in order: the
run-spec param, else the tenant SETTING of the same key (DR6/B5; default = the name in ``DEFAULTS``). So when the default
names exist after import they are used as they are; otherwise Finance maps each key to an existing account by setting
(or param). Nothing here creates an account: a key that resolves to nothing usable refuses ``holding_account_invalid``.
The resolved accounts (id and code) are part of the plan body, so the plan sha binds them: a setting changed between
plan and apply fails the plan-sha binding. The settings are written only through ``billing_gl.settings_cli``. A holding account may be shared
only across the code groups ``SHARING`` allows; any other sharing refuses ``holding_account_invalid``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from dotmac_accounting.contracts import AccountKind
from dotmac_accounting.models import Account
from dotmac_kernel.setting_scopes import SettingScope
from dotmac_kernel.settings_models import SettingValueType
from dotmac_kernel.settings_resolver import SettingSpec, StrictSettingResolutionError, register_specs, resolve_strict
from sqlalchemy import select
from sqlalchemy.orm import Session

from erp_v2.holdings.errors import refuse
from erp_v2.holdings.models import HOLDING_CODES, PREPAYMENT
from erp_v2.ledger_roles import CONTROL_ACCOUNT_CODES, tax_role_account_ids
from erp_v2.ledger_settings import (
    LEDGER_POLICY_DOMAIN,
    PREPAID_FUNDING_SPEC,
    PREPAYMENT_SPEC,
    account_ref_matches,
    account_ref_validator,
)

KEY_PREFIX: Final = "migration.holding_account."
# Control accounts the tie covers. 1400 and 2045 are in CONTROL_ACCOUNT_CODES since S9b (the union is kept explicit);
# the prepayment account joins by resolution (``ledger_roles.prepayment_account_ids``), not by code.
TIE_CONTROL_CODES: Final = frozenset(CONTROL_ACCOUNT_CODES | {"1400", "2045"})
DEFAULTS: Final = {
    "2000": "AP migration clearing",
    "1400": "AR migration clearing",
    PREPAYMENT: "AR migration clearing",
    "2040": "Employee liabilities migration clearing",
    "2045": "Employee liabilities migration clearing",
    "1410": "Staff-loan migration clearing",
}

HOLDING_SPECS: Final = {
    code: SettingSpec(
        domain=LEDGER_POLICY_DOMAIN,
        key=f"{KEY_PREFIX}{code}",
        value_type=SettingValueType.string,
        default=DEFAULTS[code],
        label=f"Migration holding account for {code}",
        description=(
            "Existing active, postable, non-control account (code or exact name) that holds the migration "
            "difference for this control code. The default name is used when that account exists after import; "
            "otherwise map it to an existing account. No account is created."
        ),
        required_at=None,
        inherits=False,
        validator=account_ref_validator,
    )
    for code in DEFAULTS
}
register_specs(list(HOLDING_SPECS.values()))
# Allowed sharing: {1400, prepayment}; {2040, 2045}. Every other code owns its account.
SHARING: Final = (frozenset({"1400", PREPAYMENT}), frozenset({"2040", "2045"}))


@dataclass(frozen=True, slots=True)
class AccountRef:
    id: UUID
    code: str
    name: str


def resolve_account(db: Session, tenant: UUID, reference: object, *, what: str) -> AccountRef:
    """The one active, postable account whose code or exact name is ``reference``; anything else refuses."""
    if not isinstance(reference, str) or not reference.strip() or reference != reference.strip():
        refuse("holding_account_invalid", f"{what}: reference is not text")
    # the shared resolver (id, else code, else every exact name): the same order the mapper and the guard use
    found = account_ref_matches(db, tenant, reference)
    if len(found) != 1:
        refuse("holding_account_invalid", f"{what}: does not resolve to exactly one account")
    a = db.scalar(select(Account).where(Account.tenant_id == tenant, Account.id == found[0]))
    if not a.is_active or not a.posting_allowed or a.kind != AccountKind.POSTING:
        refuse("holding_account_invalid", f"{what}: account is not active and postable")
    return AccountRef(a.id, a.code, a.name)


def control_account_id(db: Session, tenant: UUID, code: str) -> AccountRef:
    row = db.scalar(select(Account).where(Account.tenant_id == tenant, Account.code == code))
    if row is None:
        refuse("control_account_missing", code)
    return AccountRef(row.id, row.code, row.name)


def prepayment_account(db: Session, tenant: UUID) -> AccountRef:
    """The runtime ``ar.prepayment_liability_account`` (default "Customer prepayments"); it is the control account of the
    ``prepayment`` tie code."""
    try:
        value = resolve_strict(db, PREPAYMENT_SPEC, scope=SettingScope.tenant(tenant))
    except StrictSettingResolutionError:
        return refuse("prepayment_account_unset")
    if value is None:
        refuse("prepayment_account_unset")
    ref = resolve_account(db, tenant, value, what="ar.prepayment_liability_account")
    return ref


def prepaid_funding_account(db: Session, tenant: UUID) -> AccountRef | None:
    try:
        value = resolve_strict(db, PREPAID_FUNDING_SPEC, scope=SettingScope.tenant(tenant))
    except StrictSettingResolutionError:
        return None
    if value is None:
        return None
    return resolve_account(db, tenant, value, what="ar.prepaid_funding_account")


@dataclass(frozen=True, slots=True)
class HoldingConfig:
    accounts: dict[str, AccountRef]  # control code -> holding account
    writeoff_offset_codes: tuple[str, ...]

    def as_body(self) -> dict[str, Any]:
        return {
            "holding_accounts": {c: {"id": str(a.id), "code": a.code} for c, a in sorted(self.accounts.items())},
            "writeoff_offset_codes": list(self.writeoff_offset_codes),
        }


def holding_reference(db: Session, tenant: UUID, code: str, params: dict[str, Any]) -> object:
    """The run-spec param, else the tenant setting (default = the name in ``DEFAULTS``); an unreadable stored value
    refuses rather than degrading to the default."""
    key = f"{KEY_PREFIX}{code}"
    if key in params:
        return params[key]
    try:
        return resolve_strict(db, HOLDING_SPECS[code], scope=SettingScope.tenant(tenant))
    except StrictSettingResolutionError:
        return refuse("holding_account_invalid", f"{key}: stored setting is not readable")


def resolve_config(db: Session, tenant: UUID, params: dict[str, Any]) -> HoldingConfig:
    """Resolve and validate the holding accounts from the run-spec ``params`` (keys ``migration.holding_account.<c>``)."""
    unknown = [k for k in params if k.startswith(KEY_PREFIX) and k[len(KEY_PREFIX) :] not in HOLDING_CODES]
    if unknown:
        refuse("holding_account_invalid", "unknown holding account key")
    tax_roles = tax_role_account_ids(db, tenant)
    resolved: dict[str, AccountRef] = {}
    for code in HOLDING_CODES:
        ref = resolve_account(db, tenant, holding_reference(db, tenant, code, params), what=f"{KEY_PREFIX}{code}")
        if ref.code in TIE_CONTROL_CODES or str(ref.id) in tax_roles:
            refuse("holding_account_invalid", f"{KEY_PREFIX}{code}: a control or tax-role account cannot hold")
        resolved[code] = ref
    prepayment = prepayment_account(db, tenant)
    owners: dict[UUID, set[str]] = {}
    for code, ref in resolved.items():
        owners.setdefault(ref.id, set()).add(code)
        if ref.id == prepayment.id:
            refuse("holding_account_invalid", "a holding account cannot be the prepayment account")
    for codes in owners.values():
        if len(codes) > 1 and not any(codes <= group for group in SHARING):
            refuse("holding_account_invalid", "holding account shared across codes that may not share")
    raw = params.get("migration.writeoff_offset_codes", [])
    if not isinstance(raw, list) or any(not isinstance(c, str) or not c for c in raw):
        refuse("holding_account_invalid", "migration.writeoff_offset_codes must be a list of codes")
    return HoldingConfig(resolved, tuple(sorted(set(raw))))
