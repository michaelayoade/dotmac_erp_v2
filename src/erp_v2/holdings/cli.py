"""Operator CLI for the migration holdings (B14.5 - B14.7). Dry-run by default; env-only DSN; 0600 receipts.

    python -m erp_v2.holdings.cli t1 plan     --spec S.json --receipt P.json --operator-ref <who>
    ERP_HOLDING_APPLY=1 python -m erp_v2.holdings.cli t1 apply --spec S.json --plan-receipt P.json --plan-sha <sha> ...
    python -m erp_v2.holdings.cli plan        --spec S.json --receipt P.json --operator-ref <who>
    ERP_HOLDING_APPLY=1 python -m erp_v2.holdings.cli apply --spec S.json --plan-receipt P.json --plan-sha <sha> ...
    python -m erp_v2.holdings.cli verify      --spec S.json --receipt V.json
    python -m erp_v2.holdings.cli late-commands plan --spec S.json --extract-receipt R.json --organization-id O \
        --out-dir D --receipt P.json --operator-ref <who>
    python -m erp_v2.holdings.cli release     --spec S.json --exception <key> --owner-command C.json --seal-sha S ...
        (post-flip; the command is a sealed file from late-commands plan)
    python -m erp_v2.holdings.cli writeoff plan|apply --spec S.json --exception <key> --offset-account <code> ...

DSN: ``MIGRATION_DATABASE_URL`` only (popped); serving DSNs are refused. The write commands also need
``ERP_HOLDING_APPLY=1``. Receipts are created exclusively before any read or write and carry the plan or the outcome.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from erp_v2.holdings import apply as applying
from erp_v2.holdings import attribution as attr
from erp_v2.holdings import plan as planning
from erp_v2.holdings import release as releasing
from erp_v2.holdings import t1 as t1_mod
from erp_v2.holdings.billing import BillingReader, default_reader
from erp_v2.holdings.errors import refuse
from erp_v2.migration_ledger import cli_common
from erp_v2.migration_ledger.common import sha_text, strict_json, text

APPLY_ENV = "ERP_HOLDING_APPLY"


def billing_reader() -> BillingReader:  # patched by tests
    return default_reader()


def _reader(spec_bytes: bytes) -> BillingReader:
    """The billing reader bound to the run spec's tenant (a reader without ``for_tenant`` is used as is)."""
    reader = billing_reader()
    bind = getattr(reader, "for_tenant", None)
    if bind is None:
        return reader
    spec, _ = planning.parse_spec(spec_bytes)
    return bind(spec.tenant_id)


def _require_apply(flag: bool) -> None:
    if not flag or os.environ.get(APPLY_ENV) != "1":
        refuse("explicit_holding_apply_required")


def _read_bound(ref: planning.ReceiptRef) -> tuple[bytes, str]:
    raw = Path(ref.path).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    if sha != ref.sha256:
        refuse("input_sha_mismatch", Path(ref.path).name)
    return raw, sha


def load_receipts(spec: planning.RunSpec) -> planning.Receipts:
    shas: dict[str, str] = {}
    census = None
    census_sha = None
    if spec.census is not None:
        raw, census_sha = _read_bound(spec.census)
        body = strict_json(raw, "invalid_census")
        census = attr.parse_census(
            body.get("gl_attribution", body) if isinstance(body, dict) else {},
            census_sha,
            body.get("census_sha256") if isinstance(body, dict) else None,
        )
        shas["census"] = census_sha
    atts = {}
    manifest_ledger_sha = None
    listed: set[str] = set()
    if spec.gl_attribution:
        if spec.gl_attribution_manifest is None:
            refuse("gl_attribution_manifest_required")
        from erp_v2.migration_ledger import gl_attribution as gl_manifest

        raw, manifest_sha = _read_bound(spec.gl_attribution_manifest)
        manifest, _ = gl_manifest.parse_manifest(raw)
        if (
            manifest["tenant_scope"] != hashlib.sha256(str(spec.tenant_id).encode()).hexdigest()
            or manifest["capture_date"] != spec.capture_date.isoformat()
        ):
            refuse("attribution_manifest_other_scope", "the manifest was produced for another tenant or capture date")
        manifest_ledger_sha = manifest["v2_posted_sha256"]
        listed = {entry["receipt_sha256"] for entry in manifest["codes"].values()}
        shas[planning.MANIFEST_RECEIPT] = manifest_sha
    for code, ref in sorted(spec.gl_attribution.items()):
        raw, sha = _read_bound(ref)
        if sha not in listed:
            refuse("gl_attribution_not_in_manifest", code)
        att, _ = attr.parse_gl_attribution(raw)
        if att.code != code:
            refuse("invalid_gl_attribution", "receipt code differs from the spec")
        atts[code] = att
        shas[f"gl_attribution:{code}"] = sha
    return planning.Receipts(census, census_sha, atts, shas, manifest_ledger_sha)


def _engine():
    return cli_common.engine()


def _operator(value: str | None) -> str:
    return cli_common.operator(value)


def _plan_receipt(path: Path, sha: str) -> dict[str, Any]:
    sha_text(sha, "plan_sha_required")
    body = json.loads(path.read_bytes())
    if not isinstance(body, dict) or body.get("plan_sha256") != sha:
        refuse("plan_receipt_mismatch")
    text(body.get("planned_by"), "operator_ref_required")
    return body


def _do_plan(args) -> dict[str, Any]:
    spec_bytes = args.spec.read_bytes()
    out = applying.run_plan(
        _engine(), spec_bytes, load_receipts, _reader(spec_bytes), planned_by=_operator(args.operator_ref)
    )
    return {"ready": True, "dry_run": True, **out}


def _do_apply(args) -> dict[str, Any]:
    _require_apply(args.apply)
    spec_bytes = args.spec.read_bytes()
    spec, _ = planning.parse_spec(spec_bytes)
    approved = _plan_receipt(args.plan_receipt, args.plan_sha)
    engine = _engine()
    operator = _operator(args.operator_ref)
    with Session(engine) as db:
        from erp_v2.journals.policy import functional_currency

        prior = applying.applied_fingerprints(
            db, spec.tenant_id, spec.window_id, functional_currency(db, spec.tenant_id)
        )
        db.rollback()
    if prior and any(fp != args.plan_sha for fp in prior.values()):
        refuse("window_already_applied", "this window was applied from a different plan")
    if prior:
        return {"ready": True, "replayed": True, "plan_sha256": args.plan_sha}
    plan = applying.run_plan(engine, spec_bytes, load_receipts, _reader(spec_bytes), planned_by=approved["planned_by"])
    with Session(engine) as db, db.begin():
        return applying.apply(db, spec, plan, approved_sha=args.plan_sha, applied_by=operator)


def _do_verify(args) -> dict[str, Any]:
    spec_bytes = args.spec.read_bytes()  # read once: the tenant binding and the body come from the same bytes
    spec, _ = planning.parse_spec(spec_bytes)
    engine = _engine()
    with applying.read_only_session(engine) as db:
        out = applying.verify(db, spec, _reader(spec_bytes))
        db.rollback()
    return out


def _do_t1_plan(args) -> dict[str, Any]:
    spec_bytes = args.spec.read_bytes()
    out = t1_mod.run_t1_plan(
        _engine(),
        spec_bytes,
        load_receipts,
        _reader(spec_bytes),
        planned_by=_operator(args.operator_ref),
    )
    return {"ready": True, "dry_run": True, **out}


def _do_t1_apply(args) -> dict[str, Any]:
    _require_apply(args.apply)
    spec_bytes = args.spec.read_bytes()
    spec, _ = planning.parse_spec(spec_bytes)
    approved = _plan_receipt(args.plan_receipt, args.plan_sha)
    engine = _engine()
    plan = t1_mod.run_t1_plan(engine, spec_bytes, load_receipts, _reader(spec_bytes), planned_by=approved["planned_by"])
    if plan["plan"]["already_posted"]:
        if plan["plan"]["posted_fingerprint"] != args.plan_sha:  # L1: a replay needs the posted journal's fingerprint
            refuse("t1_already_posted_by_another_plan")
        return {"ready": True, "replayed": True, "plan_sha256": args.plan_sha}
    with Session(engine) as db, db.begin():
        return t1_mod.apply_t1(db, spec, plan, approved_sha=args.plan_sha, applied_by=_operator(args.operator_ref))


def _do_units(args) -> dict[str, Any]:
    from erp_v2.holdings import units

    mode = units.MODES[args.cmd]
    spec_bytes = args.spec.read_bytes()
    spec, _ = planning.parse_spec(spec_bytes)
    engine = _engine()
    if args.mode == "plan":
        out = units.run_plan(engine, spec_bytes, mode, planned_by=_operator(args.operator_ref))
        return {"ready": True, "dry_run": True, **out}
    if args.mode == "verify":
        with applying.read_only_session(engine) as db:
            out = units.verify(db, spec, mode)
            db.rollback()
        return out
    _require_apply(args.apply)
    approved = _plan_receipt(args.plan_receipt, args.plan_sha)
    with Session(engine) as db:
        units.window_closed(db, spec.tenant_id, mode, args.plan_sha)  # S1, before any re-plan
        db.rollback()
    plan = units.run_plan(engine, spec_bytes, mode, planned_by=approved["planned_by"])
    with Session(engine) as db, db.begin():
        return units.apply(db, spec, mode, plan, approved_sha=args.plan_sha, applied_by=_operator(args.operator_ref))


def _command(args) -> dict[str, Any]:
    raw = args.owner_command.read_bytes()
    body = strict_json(raw, "invalid_owner_command")
    if not isinstance(body, dict):
        refuse("invalid_owner_command")
    return body


def _do_release(args) -> dict[str, Any]:
    _require_apply(args.apply)
    # G1: the owner command is a sealed file from ``late-commands plan``, released with the seal sha Michael approved in
    # the manifest. A hand-typed command file has no seal and is refused; the release verifies the file against the
    # database facts it was derived from inside its own transaction.
    if not args.seal_sha:
        refuse("seal_sha_required", "the owner command is released with the approved seal sha of its manifest entry")
    sha_text(args.seal_sha, "seal_sha_required")
    spec, _ = planning.parse_spec(args.spec.read_bytes())
    out = releasing.release(
        _engine(), spec.tenant_id, args.exception, _command(args), operator=_operator(args.operator_ref),
        actor_party_id=args.actor_party_id, seal_sha256=args.seal_sha,
    )  # fmt: skip
    return out


def _seller():
    from dotmac_billing.contracts import PartyDocumentSnapshotV1, PostalAddressSnapshotV1

    seller = PartyDocumentSnapshotV1(
        legal_name=os.environ.get("ERP_SELLER_LEGAL_NAME", ""),
        address=PostalAddressSnapshotV1(line_one=os.environ.get("ERP_SELLER_ADDRESS_LINE", ""), country_code="NG"),
    )
    if not seller.legal_name or not seller.address.line_one:
        refuse("seller_identity_required")
    return seller


def _treatment_map(path: Path | None, receipt: dict[str, Any]) -> dict[str, str]:
    """The treatment map ``vat-extract`` used, bound to the extract receipt's sha (none used = none may be given)."""
    want = receipt.get("treatment_map_sha256")
    if path is None:
        if want is not None:
            refuse("treatment_map_required", "the extract used a treatment map")
        return {}
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != want:
        refuse("treatment_map_mismatch", "the map is not the one the extract used")
    return {str(k): str(v) for k, v in strict_json(raw).items()}


def _do_late_commands(args) -> dict[str, Any]:
    """Read only: derive the sealed owner command of every releasable late item. Writes the 0600 files in --out-dir."""
    import sqlalchemy as sa

    from erp_v2.billing_gl import late_bases, vat_extract
    from erp_v2.holdings import late_commands, late_legacy

    _operator(args.operator_ref)
    spec, _ = planning.parse_spec(args.spec.read_bytes())
    binding, extract = late_commands.parse_extract_receipt(args.extract_receipt.read_bytes())
    mapping = _treatment_map(args.treatment_map, extract)
    seller = _seller()
    engine, legacy_engine = _engine(), cli_common.legacy_engine()
    with applying.read_only_session(engine) as db:
        db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(spec.tenant_id)})
        carried = [c.invoice_key for c in vat_extract.read_carried(db, spec.tenant_id, extract["snapshot_sha256"])]
        wanted = {row.legacy_key for row in late_bases.effective_all(db, spec.tenant_id)}
        with legacy_engine.connect() as conn:
            conn.execute(sa.text("SET TRANSACTION READ ONLY"))
            conn.execute(sa.text("SET LOCAL row_security = off"))
            legacy = late_legacy.read(
                conn, args.organization_id, late_commands.cutoff_of(extract), carried, mapping, wanted
            )
            conn.rollback()
        plan = late_commands.build_plan(db, spec.tenant_id, legacy=legacy, binding=binding, seller=seller)
        db.rollback()
    manifest = late_commands.write_outputs(plan, args.out_dir)
    by_code: dict[str, int] = {}
    for row in manifest["refused"]:
        by_code[row["code"]] = by_code.get(row["code"], 0) + 1
    return {
        "ready": True,
        "dry_run": True,
        "manifest_sha256": manifest["manifest_sha256"],
        "debits": sum(1 for e in manifest["entries"] if e["kind"] == "debit"),
        "credits": sum(1 for e in manifest["entries"] if e["kind"] == "credit"),
        "refused": len(manifest["refused"]),
        "refused_by_code": dict(sorted(by_code.items())),
        "ignored_items": manifest["ignored_items"],
    }


def _do_writeoff(args) -> dict[str, Any]:
    spec, _ = planning.parse_spec(args.spec.read_bytes())
    allow = tuple(spec.params.get("migration.writeoff_offset_codes", []))
    operator = _operator(args.operator_ref)
    engine = _engine()
    if args.mode == "plan":
        with Session(engine) as db:
            out = releasing.plan_writeoff(
                db, spec.tenant_id, args.exception, args.offset_account, args.evidence_sha,
                allowlist=allow, planned_by=operator,
            )  # fmt: skip
            db.rollback()
        return {"ready": True, "dry_run": True, **out}
    _require_apply(args.apply)
    approved = _plan_receipt(args.plan_receipt, args.plan_sha)
    with Session(engine) as db, db.begin():
        plan = releasing.plan_writeoff(
            db, spec.tenant_id, args.exception, args.offset_account, args.evidence_sha,
            allowlist=allow, planned_by=approved["planned_by"],
        )  # fmt: skip
        return releasing.apply_writeoff(
            db, spec.tenant_id, args.exception, plan, approved_sha=args.plan_sha, applied_by=operator,
            on_date=datetime.now(UTC).date(),
        )  # fmt: skip


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="erp_v2.holdings.cli")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, *, apply: bool = False, plan_bound: bool = False):
        sp.add_argument("--spec", type=Path, required=True)
        sp.add_argument("--receipt", type=Path, required=True)
        sp.add_argument("--operator-ref")
        if apply:
            sp.add_argument("--apply", action="store_true")
        if plan_bound:
            sp.add_argument("--plan-receipt", type=Path, required=True)
            sp.add_argument("--plan-sha", required=True)

    common(sub.add_parser("plan"))
    common(sub.add_parser("apply"), apply=True, plan_bound=True)
    common(sub.add_parser("verify"))
    t1 = sub.add_parser("t1").add_subparsers(dest="mode", required=True)
    common(t1.add_parser("plan"))
    common(t1.add_parser("apply"), apply=True, plan_bound=True)
    for unit_cmd in ("straddle", "subkobo"):
        st = sub.add_parser(unit_cmd).add_subparsers(dest="mode", required=True)
        common(st.add_parser("plan"))
        common(st.add_parser("verify"))
        common(st.add_parser("apply"), apply=True, plan_bound=True)
    rel = sub.add_parser("release")
    common(rel, apply=True)
    rel.add_argument("--exception", required=True)
    rel.add_argument("--owner-command", type=Path, required=True)
    # R8 F1: the actor is a tenant person party (audit text stays --operator-ref). Required, never defaulted.
    rel.add_argument("--actor-party-id", type=UUID, required=True)
    # G1: the seal sha of the entry's sealed command file in the approved late-commands manifest (required at run time).
    rel.add_argument("--seal-sha")
    lc = sub.add_parser("late-commands").add_subparsers(dest="mode", required=True)
    plan_sp = lc.add_parser("plan")
    common(plan_sp)
    plan_sp.add_argument("--extract-receipt", type=Path, required=True)
    plan_sp.add_argument("--organization-id", type=UUID, required=True)
    plan_sp.add_argument("--out-dir", type=Path, required=True)
    plan_sp.add_argument("--treatment-map", type=Path)
    wo = sub.add_parser("writeoff").add_subparsers(dest="mode", required=True)
    for mode in ("plan", "apply"):
        sp = wo.add_parser(mode)
        common(sp, apply=mode == "apply")
        sp.add_argument("--exception", required=True)
        sp.add_argument("--offset-account", required=True)
        sp.add_argument("--evidence-sha", required=True)
        if mode == "apply":
            sp.add_argument("--plan-receipt", type=Path, required=True)
            sp.add_argument("--plan-sha", required=True)
    return p


_HANDLERS = {
    ("plan", None): _do_plan,
    ("apply", None): _do_apply,
    ("verify", None): _do_verify,
    ("t1", "plan"): _do_t1_plan,
    ("t1", "apply"): _do_t1_apply,
    ("straddle", "plan"): _do_units,
    ("straddle", "apply"): _do_units,
    ("straddle", "verify"): _do_units,
    ("subkobo", "plan"): _do_units,
    ("subkobo", "apply"): _do_units,
    ("subkobo", "verify"): _do_units,
    ("release", None): _do_release,
    ("late-commands", "plan"): _do_late_commands,
    ("writeoff", "plan"): _do_writeoff,
    ("writeoff", "apply"): _do_writeoff,
}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    handler = _HANDLERS[(args.cmd, getattr(args, "mode", None))]
    label = f"holding {args.cmd}" + (f" {args.mode}" if getattr(args, "mode", None) else "")

    return cli_common.run(args.receipt, lambda: handler(args), label)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
