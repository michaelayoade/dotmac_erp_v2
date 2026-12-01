"""Operator plan/apply: write an allow-listed tenant setting (DR7/B6, the stated exception to "values in the UI").

No settings surface is mounted and a raw SQL upsert is refused. This CLI is the one governed write path. It is typed
(``ALLOWED``: (domain, key) -> value type and check kind; adding a key is a reviewed change to this table AND to the
settings-writer pin table in the tests), dry-run by default, validates with the kernel's own
write-path gate (``validate_spec_value``), runs the SAME validity checks as the key's consumer, and audits twice (the
kernel settings history row, and the ``erp.billing_gl.setting_set`` event carrying the value sha256 only). Output shows
KEY NAMES only, never a value, an account id or the tenant id.

Allow-list:
  * ``billing_gl.tax_accounts``: treatment -> {current, deferral}. Each account must be an active, postable tenant
    account that is not a control, migration-holding or prepayment account; current != deferral; the treatment must be
    one of the tax module's treatment codes.
  * ``accounting_policy.ar.prepayment_liability_account``: resolves (``account_ref_matches``) to exactly one active,
    postable account that is not a control, tax-role or holding account.
  * ``accounting_policy.migration.holding_account.<code>``: the holdings consumer's check (``resolve_account``: exactly
    one active, postable account; not control, not tax-role, not the prepayment account; shared only where allowed).
  * ``holdings_late_credit.target_rule`` / ``order`` / ``split_across_targets``: how ``holdings late-commands plan``
    targets a late credit (typed: the rule and order are one of the allowed values, the split flag a real boolean). A
    change (or a first create of a non-default value) refuses ``settings_change_after_use`` once a late credit has
    been recorded.

    {"version": 1, "tenant_id": "<uuid>", "domain": "...", "key": "...", "value": ..., "evidence_ref": "<why, <=255>"}

    python -m erp_v2.billing_gl.settings_cli plan  --spec S.json --receipt R.json
    ERP_SETTINGS_APPLY=1 python -m erp_v2.billing_gl.settings_cli apply --spec S.json --receipt R.json \
        --approved-spec-sha256 <sha256 of S.json> --expected-current-sha256 <plan's current_value_sha256 | absent> \
        --operator-ref <who>

DSN is environment-only (``MIGRATION_DATABASE_URL``; ``DATABASE_URL`` and ``PLATFORM_DATABASE_URL`` are refused). The
receipt is 0600, created exclusively (no symlink, ``O_NOFOLLOW``) before any read or write, fsynced, and never carries
the tenant id or a value. Apply refuses if the stored value changed after the plan was reviewed
(``current_changed_since_review``). An UPDATE of a mapping that is already in use (the mapper enabled, or VAT
positions or late bases exist) refuses ``settings_change_after_use`` (for the prepayment key, applied holdings
count too); an UPDATE of a holding key whose account a holdings run already persisted refuses
``holding_account_pinned``. A first CREATE is always allowed.
Re-applying the stored value is a no-op.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

_EVIDENCE_MAX: Final = 255
ABSENT: Final = "absent"
# The tax module's treatment codes (dotmac_tax: ck_tax_rules_treatment, contracts._KNOWN_TREATMENTS). Pinned to the
# installed tax module by tests/test_billing_gl_settings_cli_units.py.
TAX_TREATMENTS: Final = frozenset({"standard_rated", "zero_rated", "exempt", "out_of_scope"})
_HOLDING_PREFIX: Final = "migration.holding_account."
_HOLDING_CODES: Final = (
    "1400",
    "2000",
    "2040",
    "2045",
    "1410",
    "prepayment",
)  # pinned to holdings.models.HOLDING_CODES


@dataclass(frozen=True, slots=True)
class Rule:
    value_type: str
    check: str  # tax_accounts | prepayment | holding | late_credit
    freeze_after_use: bool  # an UPDATE refuses once the mapping is in use


ALLOWED: Final = {
    ("billing_gl", "tax_accounts"): Rule("json", "tax_accounts", True),
    ("accounting_policy", "ar.prepayment_liability_account"): Rule("string", "prepayment", True),
    **{("accounting_policy", f"{_HOLDING_PREFIX}{c}"): Rule("string", "holding", False) for c in _HOLDING_CODES},
    ("holdings_late_credit", "target_rule"): Rule("string", "late_credit", True),
    ("holdings_late_credit", "order"): Rule("string", "late_credit", True),
    ("holdings_late_credit", "split_across_targets"): Rule("boolean", "late_credit", True),
}


class SettingsRefusal(ValueError):
    """Sanitized refusal; ``code`` only."""


def _refuse(code: str):
    raise SettingsRefusal(code)


@dataclass(frozen=True, slots=True)
class SettingSpecInput:
    tenant_id: UUID
    domain: str
    key: str
    value: object
    evidence_ref: str

    @property
    def name(self) -> str:
        return f"{self.domain}.{self.key}"


def value_sha256(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def parse_spec(raw_bytes: bytes) -> SettingSpecInput:
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                _refuse("duplicate_json_key")
            out[key] = value
        return out

    try:
        raw = json.loads(raw_bytes, object_pairs_hook=unique)
    except SettingsRefusal:
        raise
    except (ValueError, UnicodeDecodeError):
        _refuse("invalid_spec_json")
    if not isinstance(raw, dict) or set(raw) != {"version", "tenant_id", "domain", "key", "value", "evidence_ref"}:
        _refuse("invalid_spec_schema")
    if type(raw["version"]) is not int or raw["version"] != 1:
        _refuse("invalid_spec_schema")
    try:
        tenant = UUID(str(raw["tenant_id"]))
    except ValueError:
        _refuse("invalid_tenant_id")
    if str(tenant) != raw["tenant_id"]:
        _refuse("invalid_tenant_id")
    domain, key = raw["domain"], raw["key"]
    if not isinstance(domain, str) or not isinstance(key, str) or (domain, key) not in ALLOWED:
        _refuse("setting_not_allow_listed")  # the key is never echoed
    evidence = raw["evidence_ref"]
    if not isinstance(evidence, str) or not evidence.strip() or evidence != evidence.strip():
        _refuse("evidence_ref_required")
    if len(evidence) > _EVIDENCE_MAX:
        _refuse("evidence_ref_required")
    return SettingSpecInput(tenant, domain, key, raw["value"], evidence)


# --- account checks (the consumer's own rules) ----------------------------------------------------------------------


def _holding_ids(db, tenant_id: UUID, *, skip: str | None = None) -> dict[str, UUID]:
    """The account each holding key CURRENTLY resolves to (setting or default); a key resolving to anything but exactly
    one account is left out (it is not yet mapped)."""
    from erp_v2.holdings.config import KEY_PREFIX, holding_reference
    from erp_v2.holdings.errors import HoldingRefused
    from erp_v2.ledger_settings import account_ref_matches

    out: dict[str, UUID] = {}
    for code in _HOLDING_CODES:
        if f"{KEY_PREFIX}{code}" == skip:
            continue
        try:
            found = account_ref_matches(db, tenant_id, holding_reference(db, tenant_id, code, {}))
        except HoldingRefused:
            continue
        if len(found) == 1:
            out[code] = found[0]
    return out


def _reserved_ids(db, tenant_id: UUID) -> set[UUID]:
    """Accounts a VAT account must never be: control codes, migration-holding accounts, the prepayment account(s)."""
    from dotmac_accounting.models import Account
    from sqlalchemy import select

    from erp_v2.holdings.config import TIE_CONTROL_CODES
    from erp_v2.ledger_roles import CONTROL_ACCOUNT_CODES, prepayment_account_ids

    codes = set(CONTROL_ACCOUNT_CODES) | set(TIE_CONTROL_CODES)
    reserved = set(db.scalars(select(Account.id).where(Account.tenant_id == tenant_id, Account.code.in_(codes))))
    reserved |= set(_holding_ids(db, tenant_id).values())
    reserved |= set(prepayment_account_ids(db, tenant_id))
    return reserved


def _check_tax_accounts(db, tenant_id: UUID, value: object) -> None:
    from dotmac_accounting.contracts import AccountKind
    from dotmac_accounting.models import Account
    from sqlalchemy import select

    if not isinstance(value, dict):  # the kernel validator already proved the shape
        _refuse("invalid_value")
    if any(t not in TAX_TREATMENTS for t in value):
        _refuse("unknown_treatment")
    if any(a["current"] == a["deferral"] for a in value.values()):
        _refuse("vat_accounts_identical")
    wanted = {UUID(str(a)) for accounts in value.values() for a in accounts.values()}
    rows = {a.id: a for a in db.scalars(select(Account).where(Account.tenant_id == tenant_id, Account.id.in_(wanted)))}
    if set(rows) != wanted:
        _refuse("account_not_found")
    if any(not a.is_active or not a.posting_allowed or a.kind != AccountKind.POSTING for a in rows.values()):
        _refuse("account_not_postable")
    if wanted & _reserved_ids(db, tenant_id):
        _refuse("vat_account_reserved")


def _resolve_one(db, tenant_id: UUID, value: object, what: str):
    from erp_v2.holdings.config import resolve_account
    from erp_v2.holdings.errors import HoldingRefused

    try:
        return resolve_account(db, tenant_id, value, what=what)
    except HoldingRefused:
        _refuse("account_ref_invalid")


def _check_prepayment(db, tenant_id: UUID, value: object) -> None:
    from erp_v2.holdings.config import TIE_CONTROL_CODES
    from erp_v2.ledger_roles import CONTROL_ACCOUNT_CODES, tax_role_account_ids

    ref = _resolve_one(db, tenant_id, value, "ar.prepayment_liability_account")
    if ref.code in CONTROL_ACCOUNT_CODES | TIE_CONTROL_CODES or str(ref.id) in tax_role_account_ids(db, tenant_id):
        _refuse("prepayment_account_reserved")
    if ref.id in _holding_ids(db, tenant_id).values():
        _refuse("prepayment_account_reserved")


def _check_holding(db, tenant_id: UUID, key: str, value: object) -> None:
    from erp_v2.holdings.config import SHARING, TIE_CONTROL_CODES
    from erp_v2.ledger_roles import prepayment_account_ids, tax_role_account_ids

    ref = _resolve_one(db, tenant_id, value, key)
    if ref.code in TIE_CONTROL_CODES or str(ref.id) in tax_role_account_ids(db, tenant_id):
        _refuse("holding_account_reserved")
    if ref.id in prepayment_account_ids(db, tenant_id):
        _refuse("holding_account_reserved")
    code = key[len(_HOLDING_PREFIX) :]
    for other, account in _holding_ids(db, tenant_id, skip=key).items():
        if account == ref.id and not any({code, other} <= group for group in SHARING):
            _refuse("holding_account_shared")


def _check_late_credit(key: str, raw: object, value: object) -> None:
    from erp_v2.holdings import late_settings

    allowed = {
        "target_rule": {late_settings.TARGET_OLDEST, late_settings.TARGET_HOLD},
        "order": {late_settings.ORDER_OLDEST, late_settings.ORDER_NEWEST},
    }
    if key == "split_across_targets":
        if type(raw) is not bool or type(value) is not bool:  # the kernel coerces "yes"/1; this flag is a real bool
            _refuse("invalid_value")
    elif value not in allowed[key]:
        _refuse("invalid_value")


def _late_credit_in_use(db, tenant_id: UUID) -> bool:
    """A late credit has been recorded (its VAT evidence row exists): the targeting policy has been used."""
    from sqlalchemy import select

    from erp_v2.billing_gl.models import EVIDENCE_CREDIT, LateItemVat

    return (
        db.scalar(
            select(LateItemVat.id)
            .where(LateItemVat.tenant_id == tenant_id, LateItemVat.kind == EVIDENCE_CREDIT)
            .limit(1)
        )
        is not None
    )


def _validated(db, spec: SettingSpecInput):
    from dotmac_kernel.settings_models import SettingDomain
    from dotmac_kernel.settings_resolver import get_spec, validate_spec_value

    import erp_v2.holdings.config
    import erp_v2.holdings.late_settings  # noqa: F401  (registers the holdings_late_credit specs)

    rule = ALLOWED[(spec.domain, spec.key)]
    domain = SettingDomain(spec.domain)
    try:
        registered = get_spec(domain, spec.key)
    except KeyError:
        _refuse("setting_not_registered")
    if registered.value_type.value != rule.value_type:
        _refuse("setting_type_mismatch")
    try:
        value = validate_spec_value(registered, spec.value)
    except Exception:  # BadRequestError: the message may echo the value, so only the code leaves
        _refuse("invalid_value")
    if rule.check == "tax_accounts":
        _check_tax_accounts(db, spec.tenant_id, value)
    elif rule.check == "prepayment":
        _check_prepayment(db, spec.tenant_id, value)
    elif rule.check == "late_credit":
        _check_late_credit(spec.key, spec.value, value)
    else:
        _check_holding(db, spec.tenant_id, spec.key, value)
    return domain, value, rule


def _typed_stored(domain, key: str, raw: object) -> object:
    """The stored value in its typed form (the kernel stores a boolean as 'true'), so compare-and-set and the unchanged
    no-op compare like with like. A value that does not validate is compared as stored."""
    from dotmac_kernel.settings_resolver import get_spec, validate_spec_value

    try:
        return validate_spec_value(get_spec(domain, key), raw)
    except Exception:  # BadRequestError or a missing spec: never echo, compare the raw value
        return raw


def _default_of(domain, key: str) -> object:
    from dotmac_kernel.settings_resolver import get_spec

    return get_spec(domain, key).default


def _pinned(db, tenant_id: UUID, code: str) -> bool:
    """A holdings run already persisted this control code's holding account (``erp_migration_holding_accounts``)."""
    from sqlalchemy import select

    from erp_v2.holdings.models import HoldingAccount

    return (
        db.scalar(
            select(HoldingAccount.id).where(HoldingAccount.tenant_id == tenant_id, HoldingAccount.control_code == code)
        )
        is not None
    )


def _in_use(db, tenant_id: UUID, *, holdings: bool = False) -> bool:
    """The mapping is live: the mapper is enabled, or a VAT position or late basis exists. For the prepayment key,
    applied holdings (holding rows or persisted holding accounts) also count."""
    from dotmac_kernel.settings_resolver import resolve_value
    from sqlalchemy import select

    from erp_v2.billing_gl import settings as bg_settings
    from erp_v2.billing_gl.models import LateBasis, VatPosition

    if resolve_value(db, bg_settings.DOMAIN, "enabled", tenant_id=tenant_id, default=False) is True:
        return True
    from erp_v2.holdings.models import Holding, HoldingAccount

    models = (VatPosition, LateBasis, *((Holding, HoldingAccount) if holdings else ()))
    return any(db.scalar(select(model.id).where(model.tenant_id == tenant_id).limit(1)) is not None for model in models)


def _write_audit(db, *, spec: SettingSpecInput, action: str, new_sha: str, spec_sha256: str, operator_ref: str) -> None:
    from dotmac_kernel.audit import write_audit_event

    from erp_v2.billing_gl.feature import AUDIT_SETTING_SET

    write_audit_event(
        db,
        tenant_id=spec.tenant_id,
        actor_type="service",
        actor_id=operator_ref,
        actor_label="erp_v2.billing_gl.settings_cli",
        source_application="dotmac_erp",
        action=AUDIT_SETTING_SET,
        entity_type="setting",
        entity_id=spec.name,
        is_success=True,
        details={"setting": spec.name, "change": action, "value_sha256": new_sha, "spec_sha256": spec_sha256,
                 "evidence_ref": spec.evidence_ref},
    )  # fmt: skip


def observe(
    db,
    spec: SettingSpecInput,
    *,
    write: bool,
    spec_sha256: str = "",
    operator_ref: str = "",
    expected_current_sha256: str | None = None,
) -> dict:
    """Plan (write=False) or apply (write=True) inside the caller's transaction. Returns a names-only report."""
    from dotmac_kernel.models import Tenant
    from dotmac_kernel.setting_scopes import SettingScope
    from dotmac_kernel.settings_resolver import SettingChangeContext, stored_at, upsert_by_key
    from sqlalchemy import select, text

    tenant = db.scalar(select(Tenant).where(Tenant.id == spec.tenant_id))
    if tenant is None or not tenant.is_active:
        _refuse("tenant_missing_or_inactive")
    db.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(spec.tenant_id)})
    domain, value, rule = _validated(db, spec)
    stored = stored_at(db, domain, spec.key, scope=SettingScope.tenant(spec.tenant_id))
    current_sha = ABSENT if stored is None else value_sha256(_typed_stored(domain, spec.key, stored.raw))
    if write:
        if expected_current_sha256 is None:
            _refuse("expected_current_sha256_required")
        if expected_current_sha256 != current_sha:
            _refuse("current_changed_since_review")  # a value written after the review is never overwritten
    new_sha = value_sha256(value)
    if stored is None:
        action = "create"
    elif current_sha == new_sha:
        action = "unchanged"
    else:
        action = "update"
    # An absent late-credit key means the spec default is in force, so once a late credit exists a first create of any
    # OTHER value is a change of the policy that was used (a create of the default changes nothing).
    changes_default = action == "create" and rule.check == "late_credit" and value != _default_of(domain, spec.key)
    if (action == "update" or changes_default) and rule.freeze_after_use:
        used = (
            _late_credit_in_use(db, spec.tenant_id)
            if rule.check == "late_credit"
            else _in_use(db, spec.tenant_id, holdings=rule.check == "prepayment")
        )
        if used:
            _refuse("settings_change_after_use")
    if action == "update" and rule.check == "holding" and _pinned(db, spec.tenant_id, spec.key[len(_HOLDING_PREFIX) :]):
        _refuse("holding_account_pinned")  # a flip run already persisted this code's account
    if write and action != "unchanged":
        upsert_by_key(
            db,
            domain,
            spec.key,
            value,
            tenant_id=spec.tenant_id,
            changed_by=SettingChangeContext(
                reason=f"billing_gl.settings_cli spec_sha256={spec_sha256} by {operator_ref}"
            ),
        )
        _write_audit(db, spec=spec, action=action, new_sha=new_sha, spec_sha256=spec_sha256, operator_ref=operator_ref)
    return {
        "setting": spec.name,
        "change": action,
        "changes": action != "unchanged",
        "value_sha256": new_sha,
        "current_value_sha256": current_sha,
    }


def _receipt_fd(path: Path) -> int:
    if path.is_symlink() or path.parent.resolve(strict=True) != Path(os.path.abspath(path.parent)):
        _refuse("receipt_symlink_forbidden")
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def _run(args) -> dict:
    raw = args.spec.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    applying = args.mode == "apply"
    spec = parse_spec(raw)
    if applying and args.approved_spec_sha256 != sha:
        _refuse("spec_review_binding_required")
    operator_ref = (args.operator_ref or "").strip()
    if applying and (not operator_ref or len(operator_ref) > 120):
        _refuse("operator_ref_required")
    if applying and not args.expected_current_sha256:
        _refuse("expected_current_sha256_required")
    url = os.environ.pop("MIGRATION_DATABASE_URL", "")
    if not url:
        _refuse("operator_database_materials_required")
    if "DATABASE_URL" in os.environ or "PLATFORM_DATABASE_URL" in os.environ:
        _refuse("serving_database_materials_forbidden")
    import sqlalchemy as sa
    from dotmac_kernel.audit_actions import AuditActionRegistry, install_audit_actions
    from dotmac_kernel.setting_domains import SettingDomainRegistry, install_setting_domains
    from dotmac_kernel.setting_scopes import ScopeKindRegistry, install_scope_kinds
    from dotmac_kernel.setting_value_types import SettingValueTypeRegistry, install_setting_value_types
    from sqlalchemy.orm import Session

    from erp_v2.assembly import assembly

    install_audit_actions(AuditActionRegistry.from_manifests(assembly.modules))
    install_setting_domains(SettingDomainRegistry.from_manifests(assembly.modules))
    install_setting_value_types(SettingValueTypeRegistry.from_manifests(assembly.modules))
    install_scope_kinds(ScopeKindRegistry.from_manifests(assembly.modules))

    engine = sa.create_engine(url, echo=False, hide_parameters=True)
    try:
        if engine.dialect.name != "postgresql":
            _refuse("postgresql_required")
        with Session(engine) as db, db.begin():
            report = observe(
                db,
                spec,
                write=applying,
                spec_sha256=sha,
                operator_ref=operator_ref,
                expected_current_sha256=args.expected_current_sha256,
            )
            if not applying:
                db.rollback()
            return {"mode": args.mode, "spec_sha256": sha, "ready": True, **report}
    finally:
        engine.dispose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m erp_v2.billing_gl.settings_cli")
    parser.add_argument("mode", choices=("plan", "apply"))
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--approved-spec-sha256")
    parser.add_argument("--expected-current-sha256", help="the plan's current_value_sha256 (or 'absent')")
    parser.add_argument("--operator-ref", help="who is applying (recorded in the audit event)")
    args = parser.parse_args(argv)
    try:
        if args.mode == "apply" and os.environ.get("ERP_SETTINGS_APPLY") != "1":
            _refuse("explicit_settings_apply_required")
        fd = _receipt_fd(args.receipt)
    except Exception:
        print("settings command refused: apply authorization or receipt path")
        return 2
    with os.fdopen(fd, "w") as stream:
        try:
            payload, code = _run(args), 0
        except SettingsRefusal as exc:
            payload, code = {"ready": False, "refusal": str(exc)}, 2
        except Exception:
            payload, code = {"ready": False, "refusal": "settings_command_refused"}, 2
        json.dump(payload, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    print(
        f"settings {args.mode} done (see private receipt)"
        if code == 0
        else "settings command refused; see private receipt"
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
