"""Operator plan/apply: the reviewed FY2025 opening journal and the IAS 8 journals (B-9, Tier C).

    {"version": 1, "tenant_id": "<uuid>", "tb_sha256": "<sha of the reviewed TB file>",
     "ias8_sha256": "<sha of the IAS 8 file>",
     "evidence_ref": "<who/why, <=255>", "requester_party_id": "<uuid>", "approver_party_id": "<uuid>"}

    python -m erp_v2.migration_ledger.opening_cli plan --spec S.json --tb TB.json --ias8 IA.json \
        --receipt P.json --operator-ref <who>
    ERP_MIGRATION_LEDGER_APPLY=1 python -m erp_v2.migration_ledger.opening_cli apply ... --plan-receipt P.json \
        --approved-plan-sha256 <plan_sha256 in P.json> --receipt A.json --operator-ref <who> --apply

    python -m erp_v2.migration_ledger.opening_cli lock-fy --tenant-id <uuid> --fiscal-year <code> \
        --actor-party-id <uuid> --receipt L.json --operator-ref <who> \
        [--apply --approval-ref <ref> --expect-periods N]   # dry-run unless --apply

    python -m erp_v2.migration_ledger.opening_cli gen-tb --tenant-id <uuid> --as-of YYYY-MM-DD \
        --import-receipt IMPORT.json --receipt TB.json --operator-ref <who>

``--import-receipt`` (plan, apply, gen-tb) is the applied, complete importer execute receipt (B-13): its
``history_cutoff`` must equal the opening date (``opening_as_of_differs_from_history_cutoff``), and its sha is part of
the plan sha.

Flip-gate profile ``as_is_v1``: ``gen-tb`` WRITES the opening TB recomputed from the legacy snapshot (0600, exclusive);
plan/apply REFUSE a declared TB that differs from the recomputed one, refuse a TB that does not sum to zero, and refuse
any IAS 8 item (IAS 8 is empty before the flip). The control-account difference against the subledger opening is
REPORT-ONLY (``proof.control_differences``, E37 info): it never refuses. Plan writes nothing; apply recomputes the plan
and refuses on any drift. DSNs, environment only: ``MIGRATION_DATABASE_URL`` (destination) and
``LEGACY_DATABASE_URL`` (read-only legacy snapshot; the subledger opening is RECOMPUTED from it, never declared).
Receipts are 0600, exclusive,
and carry shas, counts and control-account tie-outs only. There is no undo: the only rollback is not to apply, and
the migration downgrade refuses once provenance exists.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from erp_v2.migration_ledger import cli_common as cli
from erp_v2.migration_ledger import legacy_subledger, lock_fy, opening
from erp_v2.migration_ledger.common import (
    ZERO,
    canonical_sha,
    day,
    fmt,
    keys_exactly,
    refuse,
    sha_text,
    strict_json,
    text,
    uuid_text,
)

_SPEC_KEYS = {
    "version",
    "tenant_id",
    "tb_sha256",
    "ias8_sha256",
    "evidence_ref",
    "requester_party_id",
    "approver_party_id",
}


def load_inputs(args) -> dict[str, Any]:
    spec_bytes, spec_sha = cli.read_bound(args.spec)
    spec = keys_exactly(strict_json(spec_bytes, "invalid_spec_json"), _SPEC_KEYS, "invalid_spec_schema")
    if spec["version"] != 1:
        refuse("invalid_spec_schema")
    tb_bytes, tb_sha = cli.read_bound(args.tb, sha_text(spec["tb_sha256"], "invalid_spec_schema"))
    ia_bytes, ia_sha = cli.read_bound(args.ias8, sha_text(spec["ias8_sha256"], "invalid_spec_schema"))
    as_of, tb = opening.parse_tb(strict_json(tb_bytes, "invalid_tb_json"), tb_sha)
    return {
        "tenant": uuid_text(spec["tenant_id"], "invalid_tenant_id"),
        "as_of": as_of,
        "tb": tb,
        "tb_sha": tb_sha,
        "ias8": opening.parse_ias8(strict_json(ia_bytes, "invalid_ias8_json")),
        "ias8_sha": ia_sha,
        "spec_sha": spec_sha,
        "requester": uuid_text(spec["requester_party_id"], "invalid_requester_party_id"),
        "approver": uuid_text(spec["approver_party_id"], "invalid_approver_party_id"),
        "evidence_ref": text(spec["evidence_ref"], "evidence_ref_required", 255),
    }


def _recompute_subledger(eng, legacy_eng, tenant, as_of) -> dict[str, Any]:
    """Sub(2000, 1400, 2040, 1410) at the opening date from the legacy snapshot (read only)."""
    from dotmac_accounting.models import Account

    from erp_v2.journals.policy import functional_currency

    with Session(eng) as db:
        functional = functional_currency(db, tenant)
        family = [
            str(i)
            for i in db.scalars(
                sa.select(Account.id).where(
                    Account.tenant_id == tenant, Account.code.in_(legacy_subledger.CLAIM_FAMILY)
                )
            )
        ]
    with legacy_eng.connect() as legacy, legacy.begin():
        legacy.execute(sa.text("SET TRANSACTION READ ONLY"))
        legacy.execute(sa.text("SET LOCAL row_security = off"))
        return legacy_subledger.recompute(legacy, as_of, family, functional)


def _recompute_tb(eng, legacy_eng, tenant, as_of) -> dict[str, Any]:
    """The opening TB from the legacy snapshot at the opening date (read only; same recompute as the bridge)."""
    from erp_v2.migration_ledger import legacy_ledger

    with Session(eng) as db, legacy_eng.connect() as legacy, legacy.begin():
        legacy.execute(sa.text("SET TRANSACTION READ ONLY"))
        legacy.execute(sa.text("SET LOCAL row_security = off"))
        net, _universe = legacy_ledger.recompute(legacy, db, tenant, opening_as_of=as_of)
    return opening.tb_from_legacy(net)


def _gen_tb(args) -> dict[str, Any]:
    if not args.tenant_id or not args.as_of or not args.import_receipt:
        refuse("gen_tb_args_required")
    tenant = uuid_text(args.tenant_id, "invalid_tenant_id")
    as_of = day(args.as_of, "invalid_as_of")
    receipt_data, _sha = cli.read_bound(args.import_receipt)
    opening.require_as_of_matches_cutoff(
        as_of, opening.parse_import_receipt(strict_json(receipt_data, "invalid_import_receipt")).cutoff
    )
    eng = cli.engine()
    legacy_eng = cli.legacy_engine()
    cli.install_registries()
    try:
        tb = _recompute_tb(eng, legacy_eng, tenant, as_of)
    finally:
        eng.dispose()
        legacy_eng.dispose()
    if sum(tb.values(), ZERO) != 0:
        refuse("opening_tb_not_zero_sum")
    return opening.tb_file_body(as_of, tb)  # exactly the parse_tb schema: the receipt IS the TB file


def _lock_fy(args) -> dict[str, Any]:
    """Lock every period of the named fiscal year (irreversible): dry-run unless ``--apply`` (plus the env switch)."""
    if not args.tenant_id or not args.fiscal_year or not args.actor_party_id:
        refuse("lock_fy_args_required")
    tenant = uuid_text(args.tenant_id, "invalid_tenant_id")
    actor = uuid_text(args.actor_party_id, "invalid_actor_party_id")
    cli.operator(args.operator_ref)
    eng = cli.engine()
    cli.install_registries()
    try:
        with Session(eng) as db:
            if not args.apply:
                db.execute(sa.text("SET TRANSACTION READ ONLY"))
            if not db.scalar(sa.text("SELECT is_active FROM tenants WHERE id = :t"), {"t": tenant}):
                refuse("tenant_missing_or_inactive")
            if not args.apply:
                out = {
                    "mode": "lock-fy",
                    "applied": False,
                    **lock_fy.check(db, tenant, args.fiscal_year, args.expect_periods),
                }
                db.rollback()
                return out
            cli.require_apply(args.apply)
            if not args.approval_ref or args.expect_periods is None:
                refuse("lock_fy_approval_and_period_count_required")
            ref = text(args.approval_ref, "approval_ref_required", 200)
            out = lock_fy.lock_fiscal_year(db, tenant, args.fiscal_year, actor, ref, args.expect_periods)
            db.commit()
            return {"mode": "lock-fy", "applied": True, **out}
    finally:
        eng.dispose()


def _run(args) -> dict[str, Any]:
    if args.mode == "gen-tb":
        return _gen_tb(args)
    if args.mode == "lock-fy":
        return _lock_fy(args)
    if not (args.spec and args.tb and args.ias8 and args.import_receipt):
        refuse("plan_inputs_required")
    applying = args.mode == "apply"
    operator = cli.operator(args.operator_ref)
    given = load_inputs(args)
    tenant, spec_sha = given["tenant"], given["spec_sha"]
    out: dict[str, Any] = {
        "mode": args.mode,
        "spec_sha256": spec_sha,
        ("applied_by" if applying else "prepared_by"): operator,
        "ready": False,
    }
    if sum(given["tb"].values(), ZERO) != 0:
        out["refusal"] = "opening_tb_not_zero_sum"  # refused before any database access
        return out
    receipt_data, import_sha = cli.read_bound(args.import_receipt)
    import_facts = opening.parse_import_receipt(strict_json(receipt_data, "invalid_import_receipt"))
    opening.require_as_of_matches_cutoff(
        given["as_of"], import_facts.cutoff
    )  # refused before any database access, i.e. before the irreversible opening post
    out["import_exceptions_sha256"] = import_facts.exceptions_sha256
    eng = cli.engine()  # the DSNs leave the environment BEFORE the assembly is imported
    legacy_eng = cli.legacy_engine()
    cli.install_registries()
    from erp_v2.governance import policy as governance

    try:
        generated = _recompute_tb(eng, legacy_eng, tenant, given["as_of"])
        opening.require_declared_tb_matches(given["tb"], generated)
        sub = _recompute_subledger(eng, legacy_eng, tenant, given["as_of"])
        inputs = opening.OpeningInputs(
            given["as_of"], given["tb"], given["tb_sha"], sub,
            canonical_sha({k: fmt(v) for k, v in sorted(sub.items())}), given["ias8"], given["ias8_sha"],
            opening.tb_canonical_sha(generated), import_sha, import_facts.exceptions_sha256,
        )  # fmt: skip
        opening.require_no_ias8_before_flip(inputs)
        proof = opening.opening_proof(inputs)
        plan = opening.plan_sha256(inputs, proof)
        out.update(plan_sha256=plan, proof=proof, ready=bool(proof["ok"]))
        planned_by = operator
        receipt_sha = ""
        if applying:
            if not args.plan_receipt or not args.approved_plan_sha256:
                refuse("plan_binding_required")
            data, receipt_sha = cli.read_bound(args.plan_receipt)
            prior = strict_json(data, "invalid_plan_receipt")
            if (
                not isinstance(prior, dict)
                or prior.get("mode") != "plan"
                or prior.get("plan_sha256") != args.approved_plan_sha256
                or prior.get("spec_sha256") != spec_sha
                or not prior.get("ready")
            ):
                refuse("plan_binding_mismatch")
            if prior.get("import_exceptions_sha256") != import_facts.exceptions_sha256:
                refuse("import_exceptions_sha256_mismatch")  # the plan was made against another itemised outcome
            if plan != args.approved_plan_sha256:
                refuse("plan_drift")
            planned_by = cli.operator(prior.get("prepared_by"))
        if not proof["ok"]:
            out["refusal"] = "opening_tb_not_zero_sum"
            return out  # control differences are report-only (E37 info in the proof); never a refusal
        with Session(eng) as db:
            if not applying:
                db.execute(sa.text("SET TRANSACTION READ ONLY"))
            if not db.scalar(sa.text("SELECT is_active FROM tenants WHERE id = :t"), {"t": tenant}):
                refuse("tenant_missing_or_inactive")
            dual = governance.dual_control(db, tenant)
            out["dual_control"] = dual
            out["state"] = opening.check_state(db, tenant, inputs)
            if not applying:
                db.rollback()
                return out
            cli.require_apply(args.apply)
            if dual and planned_by == operator:
                refuse("dual_control_same_operator")
            result = opening.apply_opening(
                db,
                tenant,
                inputs,
                opening.ApplyInputs(
                    spec_sha, plan, planned_by, operator, given["requester"], given["approver"], dual,
                    given["evidence_ref"],
                ),
            )  # fmt: skip
            db.commit()
            out["applied"] = result
            out["plan_receipt_sha256"] = receipt_sha
            out["state"] = opening.check_state(db, tenant, inputs)
            return out
    finally:
        eng.dispose()
        legacy_eng.dispose()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m erp_v2.migration_ledger.opening_cli")
    parser.add_argument("mode", choices=("plan", "apply", "gen-tb", "lock-fy"))
    for name in ("spec", "tb", "ias8", "import_receipt"):
        parser.add_argument(f"--{name.replace('_', '-')}", type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--tenant-id")
    parser.add_argument("--as-of")
    parser.add_argument("--fiscal-year", help="lock-fy: the fiscal year CODE (every period is locked; irreversible)")
    parser.add_argument(
        "--approval-ref", help="lock-fy --apply: the approval, e.g. dotmac-debt-register v<N> (required)"
    )
    parser.add_argument(
        "--expect-periods", type=int, help="lock-fy --apply: the period count the dry-run printed (required)"
    )
    parser.add_argument("--actor-party-id", help="lock-fy: the acting Finance party (an active party of the tenant)")
    parser.add_argument("--plan-receipt", type=Path)
    parser.add_argument("--approved-plan-sha256")
    parser.add_argument("--operator-ref", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    return cli.run(
        args.receipt,
        lambda: _run(args),
        "opening",
        pre=(lambda: cli.require_apply(args.apply))
        if args.mode == "apply" or (args.mode == "lock-fy" and args.apply)
        else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
