"""Operator plan/apply: write the allow-listed ``billing_gl.tax_accounts`` tenant setting (DR7/B6).

This is the stated exception to "values in the UI": no settings surface is mounted, and a raw SQL upsert is refused.
The CLI is typed (an allow-list of (domain, key) pairs, each with its expected value type), dry-run by default,
validates the value with the kernel's own write-path gate (``validate_spec_value``: the spec's type, allowed, range
and validator), checks that every referenced account is an active, postable account of the tenant, and audits the
change twice: the kernel settings history row (``upsert_by_key``, reason carries the spec sha) and the
``erp.billing_gl.setting_set`` audit event (value sha256 only). Output shows KEY NAMES only, never a value.

    {"version": 1, "tenant_id": "<uuid>", "domain": "billing_gl", "key": "tax_accounts",
     "value": {...}, "evidence_ref": "<who/why, <=255>"}

    python -m erp_v2.billing_gl.settings_cli plan  --spec S.json --receipt R.json
    ERP_SETTINGS_APPLY=1 python -m erp_v2.billing_gl.settings_cli apply --spec S.json --receipt R.json \
        --approved-spec-sha256 <sha256 of S.json> --operator-ref <who>

DSN is environment-only (``MIGRATION_DATABASE_URL``); the receipt is 0600, created exclusively before any read or write,
and never carries the tenant id or a value. Re-applying the stored value is a no-op (no write, no audit row).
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
# (domain, key) -> expected SettingValueType name. Adding a key here is a reviewed code change, never a flag.
ALLOWED: Final = {("billing_gl", "tax_accounts"): "json"}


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


def _account_ids(value: object) -> set[UUID]:
    """Every account id a validated ``tax_accounts`` value references."""
    ids: set[UUID] = set()
    if isinstance(value, dict):
        for accounts in value.values():
            if isinstance(accounts, dict):
                ids.update(UUID(str(a)) for a in accounts.values())
    return ids


def _check_accounts(db, tenant_id: UUID, value: object) -> None:
    from dotmac_accounting.contracts import AccountKind
    from dotmac_accounting.models import Account
    from sqlalchemy import select

    wanted = _account_ids(value)
    if not wanted:
        return
    rows = {a.id: a for a in db.scalars(select(Account).where(Account.tenant_id == tenant_id, Account.id.in_(wanted)))}
    if set(rows) != wanted:
        _refuse("account_not_found")
    if any(not a.is_active or not a.posting_allowed or a.kind != AccountKind.POSTING for a in rows.values()):
        _refuse("account_not_postable")


def _validated(db, spec: SettingSpecInput):
    from dotmac_kernel.settings_models import SettingDomain
    from dotmac_kernel.settings_resolver import get_spec, validate_spec_value

    domain = SettingDomain(spec.domain)
    try:
        registered = get_spec(domain, spec.key)
    except KeyError:
        _refuse("setting_not_registered")
    if registered.value_type.value != ALLOWED[(spec.domain, spec.key)]:
        _refuse("setting_type_mismatch")
    try:
        value = validate_spec_value(registered, spec.value)
    except Exception:  # BadRequestError: the message may echo the value, so only the code leaves
        _refuse("invalid_value")
    _check_accounts(db, spec.tenant_id, value)
    return domain, value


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


def observe(db, spec: SettingSpecInput, *, write: bool, spec_sha256: str = "", operator_ref: str = "") -> dict:
    """Plan (write=False) or apply (write=True) inside the caller's transaction. Returns a names-only report."""
    from dotmac_kernel.models import Tenant
    from dotmac_kernel.settings_resolver import SettingChangeContext, stored_at, upsert_by_key
    from sqlalchemy import select, text

    tenant = db.scalar(select(Tenant).where(Tenant.id == spec.tenant_id))
    if tenant is None or not tenant.is_active:
        _refuse("tenant_missing_or_inactive")
    db.execute(text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(spec.tenant_id)})
    domain, value = _validated(db, spec)
    from dotmac_kernel.setting_scopes import SettingScope

    stored = stored_at(db, domain, spec.key, scope=SettingScope.tenant(spec.tenant_id))
    current = None if stored is None else stored.raw
    new_sha = value_sha256(value)
    if stored is None:
        action = "create"
    elif current is not None and value_sha256(current) == new_sha:
        action = "unchanged"
    else:
        action = "update"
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
    return {"setting": spec.name, "change": action, "changes": action != "unchanged", "value_sha256": new_sha}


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
    url = os.environ.pop("MIGRATION_DATABASE_URL", "")
    if not url:
        _refuse("operator_database_materials_required")
    if "DATABASE_URL" in os.environ:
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
            report = observe(db, spec, write=applying, spec_sha256=sha, operator_ref=operator_ref)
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
    parser.add_argument("--operator-ref", help="who is applying (recorded in the audit event)")
    args = parser.parse_args(argv)
    try:
        if args.mode == "apply" and os.environ.get("ERP_SETTINGS_APPLY") != "1":
            _refuse("explicit_settings_apply_required")
        fd = os.open(args.receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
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
    print(
        f"settings {args.mode} done (see private receipt)"
        if code == 0
        else "settings command refused; see private receipt"
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
