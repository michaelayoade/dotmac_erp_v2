"""AR opening operator boundary: census / mint / plan / apply over dotmac-billing's opening window and lane.

Same discipline as the payables historical CLIs: env-only DSNs (`LEGACY_DATABASE_URL`, read only;
`MIGRATION_DATABASE_URL`), receipts created 0600 BEFORE any database action, plan then apply, every step bound to
the snapshot sha, the census sha and the plan sha. Dry-run by default: `apply` needs `ERP_AR_OPENING_APPLY=1` AND
the approved plan sha.

Flow (AS-IS migration replan, section 2):
- `census`  read-only: bucket every legacy invoice/payment exactly once; writes the census receipt (the input of the
            register source `ar_census`: E35 partitions and documents, unapplied credit notes, E36b variances).
- `mint`    (apply-gated) one billing account per customer x currency for the CARRYABLE partitions. It REUSES the
            wave-4 `customer_accounts` (the importer preserves the legacy customer id as the account id) and
            refuses `customer_not_imported`; it never creates a customer.
- `plan`    census -> the ONE manifest -> `preview_opening_account_import_batch_v2` (expect 0 blockers); every
            variance listed and sha-bound; plan sha over the manifest fingerprint, the variances and every
            partition's command digest. Writes nothing.
- `apply`   provision the window (as app_admin, by billing's trigger) with the ERP two-person policy passed
            explicitly (`dual_control`, a13), import every partition as the restricted `erp_billing_opening_writer`
            (operator `SET ROLE` membership is granted by Michael for the window only), then seal. Resumable.
            There is NO hold path: an operational hold or any refusal aborts the run for a re-plan. 0 GL.

Variances: billing records them only from the manifest. A ledger-lane PARTITION variance emits its V6 fact inside
that partition's import transaction (so before the seal for an original, at hold admission for a held partition); a
batch variance is recorded at the seal and a memo-basis one emits no fact. FQ3 (Michael, 16 Dec): only a variance that
would emit a V6 fact is UNRESOLVED (fail closed): the plan reports it (`unresolved_variances`, `plan_ok` false) and
`apply` and `admit-holds` refuse `opening_variances_unresolved` BEFORE their first write, so no V6 fact can be created
by this CLI. Memo-basis and batch variances do not block: they are listed as `exceptions_register_items` in the plan
and the receipts, each an open exceptions-register item. FQ4: nothing marks a variance resolved or edits a plan; a
variance leaves only through a source-side correction and a rebuilt plan from a fresh extract.

Seams (not built here): T1 `ar_opening_credit` reclass journal and the holding reclass (B-14, e2_0030), the live
mapper T2/T3 (B-15). `t1_credit_by_currency` gives B-14 the sealed-manifest amounts (T1 anchoring).
"""

from __future__ import annotations

# The only f-string SQL interpolates closed module literals (the table and role names).
# ruff: noqa: S608
import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa
from sqlalchemy.orm import Session

from erp_v2.importer import ar_opening_pause as pause
from erp_v2.importer import ar_opening_role as role_guard
from erp_v2.importer.ar_census import CensusError, CurrencyRelabelError, parse_relabel_keys
from erp_v2.importer.ar_opening_models import TABLE, WRITER_ROLE
from erp_v2.importer.billing_opening import HEADER_RATE_ROUNDING

# A BillingError at import that is an OPERATIONAL HOLD (billing a17 `OPERATIONAL_HOLD_REASONS`): the partition is left
# out of the seal, listed on the sealed hold list with its typed reason, and admitted after the seal (ruling L-5).
# Closed mapping; every other BillingError still aborts the run for a re-plan.
# Keys are billing's REAL codes: `BillingError.code` is `billing.<code>` (a17 and a18 errors.py).
HOLD_CODES = {
    "billing.opening_target_not_pristine": "target_not_pristine",
    "billing.opening_target_changed": "import_refused",
}
# What billing's post-seal hold admission raises for an account that has activity (a18 service.py, `admit`).
HOLD_ACTIVITY_CODE = "billing.opening_hold_post_seal_activity"
FUNCTIONAL_CURRENCY = "NGN"  # P-4/P-7: non-functional AR is refused until ruled on
ADDRESS_NOT_RECORDED = "Not recorded in legacy ERP"
# v1's table is `ar.customer` (model schema "ar"); the legacy reader's search_path does not include it.
CUSTOMER_SQL = "SELECT customer_id AS customer_key, legal_name, trading_name, dotmac_sub_id FROM ar.customer"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class OperatorRefusal(ValueError):
    def __init__(self, reason: str, receipt: dict | None = None):
        self.reason = reason
        self.receipt = receipt  # apply: what was admitted before the refusal (an abort never loses its evidence)
        super().__init__(reason)


def _require(ok: bool, reason: str) -> None:
    if not ok:
        raise OperatorRefusal(reason)


def parse_header_standard_rate(raw: str | None) -> Decimal | None:
    """The `--header-standard-rate` setting: None (off) or a fraction in (0, 1], e.g. 0.075. Anything else refuses."""

    if raw is None or str(raw).strip() == "":
        return None
    try:
        rate = Decimal(str(raw).strip())
    except ArithmeticError:
        rate = Decimal("NaN")
    if not rate.is_finite() or not 0 < rate <= 1:
        raise OperatorRefusal("header_standard_rate_invalid")
    return rate


def treatment_map_input(args) -> tuple[dict[str, str], str]:
    """The required `--treatment-map` file (legacy tax code -> dotmac_tax code, the F7 map), bound by its sha.

    Absent refuses `treatment_map_required` (without it every taxed invoice would be silently unresolved and its
    customer sent to manual review); unreadable refuses `treatment_map_unreadable`; not a JSON object of string ->
    string, or a value outside the four dotmac_tax codes, refuses `treatment_map_invalid`."""

    from erp_v2.importer.tax_treatment import load_treatment_map

    path = getattr(args, "treatment_map", None)
    if path is None:
        raise OperatorRefusal("treatment_map_required")
    try:
        return load_treatment_map(Path(path))
    except OSError as exc:
        raise OperatorRefusal("treatment_map_unreadable") from exc
    except ValueError as exc:
        raise OperatorRefusal("treatment_map_invalid") from exc


def customer_snapshot_from(rows):
    """Documentary customer snapshot per legacy customer key (legal name; address is not held by legacy)."""

    from dotmac_billing.contracts import PartyDocumentSnapshotV1, PostalAddressSnapshotV1

    by_key = {}
    for row in rows:
        name = str(row.get("legal_name") or row.get("trading_name") or "").strip()
        if name:
            by_key[str(row["customer_key"])] = PartyDocumentSnapshotV1(
                legal_name=name, address=PostalAddressSnapshotV1(line_one=ADDRESS_NOT_RECORDED, country_code="NG")
            )
    return by_key.get


def plan_sha256(
    manifest_fingerprint: str,
    command_digests: dict[str, str],
    variances: list[dict] | None = None,
    dual_control: str = "on",
    gl_attribution_sha256: str = "",
) -> str:
    """The plan sha binds the manifest, every command digest, every variance, the window's two-person policy and the
    sha of the census `gl_attribution` block (the per-party split B-14 itemises)."""

    body = json.dumps(
        {
            "domain": "erp.ar-opening.plan.v4",
            "manifest": manifest_fingerprint,
            "commands": command_digests,
            "variances": variances or [],
            "dual_control": dual_control,
            "gl_attribution": gl_attribution_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode()).hexdigest()


def manifest_variances(manifest) -> list[dict]:
    """Every variance of the manifest as plain data (the plan lists them; the E36b work items come from this)."""

    return sorted(
        (
            {
                "partition": v.partition.source_account_key if v.partition else None,
                "currency": v.currency,
                "reason": v.reason_code,
                "basis": v.basis,
                "amount_minor": v.amount_minor,
                "source_key": v.source.key,
            }
            for v in manifest.variances
        ),
        key=lambda v: (str(v["partition"]), v["source_key"], v["basis"]),
    )


def classify_variances(variances: list[dict]) -> list[dict]:
    """Every listed variance with what it would create at Billing, for the plan (C1). `emits_v6`: a ledger-lane,
    partition-level variance (Billing emits a V6 fact in the partition's import transaction); it BLOCKS.
    `memo_or_batch`: a memo basis or a batch-level variance (no V6 fact); per FQ3 (Michael, 16 Dec) it does NOT block
    and is an open exceptions-register item. Nothing here marks a variance resolved: it leaves only through a rebuilt
    plan from a fresh extract (FQ4)."""

    return [{**v, "kind": "emits_v6" if pause.variance_emits_v6(v) else "memo_or_batch"} for v in variances]


def blocking_variances(variances: list[dict]) -> list[dict]:
    """The variances that would emit a V6 fact (FQ3): the only ones that stop `apply`, `admit-holds` and F7."""

    return [v for v in classify_variances(variances) if v["kind"] == "emits_v6"]


def exceptions_register_items(variances: list[dict]) -> list[dict]:
    """The itemised non-blocking variances (FQ3): memo-basis and batch-level, each an open exceptions-register item.
    Reported in the plan and in the apply / admit-holds receipts; never a gate."""

    return [v for v in classify_variances(variances) if v["kind"] == "memo_or_batch"]


def require_no_unresolved_variances(plan: dict) -> None:
    """C2: refuse `opening_variances_unresolved` before the first write, only for a variance that would emit a V6 fact
    (FQ3). The sha-bound `variances` list is the truth and is re-classified here (a stored `kind` is never trusted);
    `unresolved_variances` and `plan_ok` (C1) are checked as well when the plan carries them."""

    _require(
        not blocking_variances(plan.get("variances") or [])
        and not blocking_variances(plan.get("unresolved_variances") or [])
        and plan.get("plan_ok") is not False,
        "opening_variances_unresolved",
    )


def partition_opening_amounts(manifest, partition) -> tuple[int, int]:
    """(receivable_minor, credit_minor) of ONE partition from the manifest the window is bound to: the lane control's
    collectible receivable and available cash credit. These are the opening amounts the census split carries, never a
    live position and never native activity (C5 evidence; N1 ties the census to Billing's position separately)."""

    matches = [
        c
        for c in manifest.controls
        if c.partition.source_account_key == partition.source_account_key and c.partition.currency == partition.currency
    ]
    _require(len(matches) == 1, "hold_evidence_amounts_unavailable")
    return int(matches[0].collectible_receivable_minor), int(matches[0].available_cash_credit_minor)


def t1_credit_by_currency(manifest) -> dict[str, int]:
    """T1 seam: the Dr 1400 / Cr prepayment amount per currency = sum of cash-lot `residual_minor` of the admitted
    partitions, read from the manifest the window sealed (never from operator input). The B-14 `ar_opening_credit`
    journal kind consumes this; it may be cross-checked against R1 `available_credit_minor` ONLY between the seal
    and the opening of the app (writer fence held). Built here as a pure function; no journal is posted."""

    out: dict[str, int] = {}
    for lot in manifest.cash_lots:
        out[lot.partition.currency] = out.get(lot.partition.currency, 0) + lot.residual_minor
    return dict(sorted(out.items()))


# --- accounts (mint) ----------------------------------------------------------------------------------------------


def wave4_account_id(db, *, scope, legacy_customer_key: str) -> UUID:
    """The wave-4 `customer_accounts` row of a legacy customer (the importer preserves the legacy id as the account
    id). A key that is not a UUID or has no account is `customer_not_imported`: this CLI never creates a customer."""

    from dotmac_customers.models import CustomerAccount

    try:
        candidate = UUID(str(legacy_customer_key))
    except ValueError:
        raise OperatorRefusal("customer_not_imported") from None
    found = db.scalar(
        sa.select(CustomerAccount.id).where(
            CustomerAccount.tenant_id == scope.tenant_id, CustomerAccount.id == candidate
        )
    )
    if found is None:
        raise OperatorRefusal("customer_not_imported")
    return found


def mint_billing_accounts(db, *, scope, partitions, precision: int = 2):
    """One billing account per customer x currency over the imported wave-4 customer. Idempotent.

    Returns {(key, currency): billing account id}. Refuses `customer_not_imported` for any partition whose customer
    the wave-4 import did not land (checked for ALL partitions before any account is created)."""

    from dotmac_billing import service as billing

    customer_ids = {key: wave4_account_id(db, scope=scope, legacy_customer_key=key) for key, _c in sorted(partitions)}
    minted: dict[tuple[str, str], UUID] = {}
    for key, currency in sorted(partitions):
        billing_account = billing.create_billing_account(
            db, scope=scope, external_account_ref=str(customer_ids[key]), currency=currency, minor_units=precision
        )
        minted[(key, currency)] = billing_account.id
    return minted


def existing_account_ids(db, *, scope, partitions) -> dict[tuple[str, str], UUID]:
    """Read-only lookup of the minted billing accounts (the plan needs the real ids)."""

    found: dict[tuple[str, str], UUID] = {}
    for key, currency in sorted(partitions):
        try:
            customer = wave4_account_id(db, scope=scope, legacy_customer_key=key)
        except OperatorRefusal:
            continue
        account = db.scalar(
            sa.text(
                "SELECT id FROM mod_billing.billing_accounts "
                "WHERE tenant_id = :t AND external_account_ref = :ref AND currency = :c"
            ),
            {"t": scope.tenant_id, "ref": str(customer), "c": currency},
        )
        if account is not None:
            found[(key, currency)] = account
    return found


# --- plan ----------------------------------------------------------------------------------------------------------


def build_plan(
    assembly,
    db,
    *,
    scope,
    migration_authority_ref: str,
    occurred_at: datetime,
    params: dict,
    dual_control: str,
    gl_attribution_sha256: str,
) -> dict:
    """Pure over the assembly plus read-only target lookups. Writes nothing.

    Fail closed on FX (replan T5): any partition whose currency is not the functional one is refused BEFORE anything
    is imported or sealed (the seal is irreversible); lifted only by an explicit P-4/P-7 ruling."""

    if any(p.currency != FUNCTIONAL_CURRENCY for p in assembly.partitions()):
        raise OperatorRefusal("ar_opening_fx_unsupported")

    from dotmac_billing import get_opening_cash_target, opening_account_command_digest_v2
    from dotmac_billing.opening_receivable_validation import preview_opening_account_import_batch_v2

    commands = []
    for partition in assembly.partitions():
        target = get_opening_cash_target(db, scope=scope, billing_account_id=partition.account_id)
        commands.append(
            assembly.command(
                partition, target=target, migration_authority_ref=migration_authority_ref, occurred_at=occurred_at
            )
        )
    batch = preview_opening_account_import_batch_v2(commands, verifier=None)
    manifest_blockers = [(b.code, b.count) for b in batch.manifest_blockers]
    partition_blockers = sorted(
        (c.partition.source_account_key, b.code, b.count)
        for c, item in zip(commands, batch.items, strict=True)
        for b in item.partition_blockers
    )
    digests = {str(c.partition.account_id): opening_account_command_digest_v2(c) for c in commands}
    fingerprint = assembly.fingerprint()
    manifest = assembly.manifest()
    variances = manifest_variances(manifest)
    unresolved = blocking_variances(variances)
    exceptions = exceptions_register_items(variances)
    preview_ok = not manifest_blockers and not partition_blockers
    return {
        "kind": "ar-opening-plan",
        "params": params,
        "snapshot_sha256": assembly.census.snapshot_sha256,
        "census_sha256": assembly.census.sha256,
        "manifest_fingerprint": fingerprint,
        "dual_control": dual_control,
        "gl_attribution_sha256": gl_attribution_sha256,
        "plan_sha256": plan_sha256(fingerprint, digests, variances, dual_control, gl_attribution_sha256),
        "command_digests": digests,
        "partitions": len(commands),
        "excluded_partitions": len(assembly.census.excluded),
        "collection_block": assembly.census.collection_block(assembly.account_ids),
        "unapplied_credit_notes": sum(1 for r in assembly.census.rows if r.bucket == "UNAPPLIED_CREDIT_NOTE"),
        "receivable_items": len(manifest.receivables),
        "cash_lots": len(manifest.cash_lots),
        "open_ar_minor": sum(c.open_ar_minor for c in manifest.controls),
        "available_credit_minor": sum(c.available_cash_credit_minor for c in manifest.controls),
        "variances": variances,
        "t1_credit_by_currency": t1_credit_by_currency(manifest),
        "manifest_blockers": manifest_blockers,
        "partition_blockers": partition_blockers,
        "preview_ok": preview_ok,
        # C1/FQ3: a variance that would emit a V6 fact is unresolved (blocks). Memo and batch variances are itemised
        # exceptions-register items and do not block. `preview_ok` keeps its meaning (blockers only).
        "unresolved_variances": unresolved,
        "exceptions_register_items": exceptions,
        "plan_ok": preview_ok and not unresolved,
    }


# --- apply ---------------------------------------------------------------------------------------------------------


def _set_tenant(db, tenant_id: UUID) -> None:
    db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_id)})


def _verify_window_dual_control(window, wanted: str) -> None:
    """Read-back: the window's bound `dual_control` (billing a13, immutable once provisioned) must equal the ERP
    policy."""

    _require(window is not None, "window_missing")
    _require(window.dual_control == wanted, "window_dual_control_differs_from_policy")


def role_oid(db, name: str = WRITER_ROLE) -> int:
    oid = db.scalar(sa.text("SELECT oid::bigint FROM pg_catalog.pg_roles WHERE rolname = :n"), {"n": name})
    _require(oid is not None, "restricted_role_missing")
    return int(oid)


def _cash_lot_split(manifest) -> dict[str, int]:
    """Per billing account: sum of the cash-lot residuals (the T1 split B-14 needs)."""

    out: dict[str, int] = {}
    for lot in manifest.cash_lots:
        key = str(lot.partition.account_id)
        out[key] = out.get(key, 0) + lot.residual_minor
    return dict(sorted(out.items()))


def apply_opening(engine, **kwargs) -> dict:
    """Provision -> import every partition -> seal. A refusal or failure keeps the partial receipt (what was COMMITTED)
    on the raised OperatorRefusal, so an abort never loses its evidence.

    `receipt["outcome"]` is always set on return or raise: `sealed`, `budget_hold` (returned, UNSEALED), `refused` or
    `commit_uncertain` (both raised). Only `sealed` may advance to F7, and then only after the database seal check."""

    receipt: dict = {"kind": "ar-opening-apply", "admitted": [], "held": [], "sealed": False, "in_flight": None}
    try:
        return _apply_opening(engine, receipt=receipt, **kwargs)
    except OperatorRefusal as exc:
        exc.receipt = receipt
        _fail(receipt)
        raise
    except role_guard.WriterRoleRefused as exc:
        _fail(receipt)
        raise OperatorRefusal(str(exc), receipt) from exc
    except Exception as exc:
        _fail(receipt)
        prefix = "commit_uncertain" if receipt["outcome"] == "commit_uncertain" else "apply_failed"
        raise OperatorRefusal(f"{prefix}:{type(exc).__name__}", receipt) from exc


def _fail(receipt: dict) -> None:
    if receipt.get("outcome") not in pause.UNCERTAIN_OUTCOMES:
        receipt["outcome"] = "refused"


def _apply_opening(
    engine,
    *,
    receipt: dict,
    assembly,
    authority,
    plan: dict,
    approved_plan_sha256: str,
    occurred_at: datetime,
    applied_by: str,
    coupled_watermark: str,
    dual_control: bool | None = None,
    env: dict | None = None,
    budget: pause.BudgetPolicy | None = None,
    progress=None,
    prior_progress: Sequence[Path] = (),
    run_id: str = "run",
    clock: Callable[[], float] = time.monotonic,
    run_started: float | None = None,
) -> dict:
    """Provision -> import every partition -> seal. Raises OperatorRefusal on any refusal (aborts for a re-plan).

    `budget` is the in-process F6.5 gate (None = no gate; the CLI always passes one for `apply`). `progress` is the
    fsync'd JSONL sidecar (None = in-memory evidence only). `prior_progress` are the sidecars of earlier runs of the
    same plan, read for the budget evidence."""

    from dotmac_billing import (
        get_opening_cash_target,
        get_opening_window,
        get_opening_window_admissions,
        get_opening_window_seal,
        opening_queries,
    )
    from dotmac_billing import service as billing
    from dotmac_billing.errors import BillingError
    from dotmac_billing.opening_lane import import_opening_lane_partition, seal_opening_lane
    from dotmac_billing.opening_variance_contracts import OpeningOperationalHoldV1
    from dotmac_billing.opening_window_contracts import OpeningWindowV1, ProvisionOpeningWindowV1, SealOpeningWindowV1

    env = os.environ if env is None else env
    _require(env.get("ERP_AR_OPENING_APPLY") == "1", "explicit_apply_authorization_required")
    _require(_HEX64.fullmatch(approved_plan_sha256 or "") is not None, "approved_plan_sha_required")
    _require(plan["plan_sha256"] == approved_plan_sha256, "approved_plan_sha_mismatch")
    _require(plan["census_sha256"] == assembly.census.sha256, "census_sha_mismatch")
    _require(plan["manifest_fingerprint"] == assembly.fingerprint(), "manifest_fingerprint_mismatch")
    _require(plan["preview_ok"] is True, "plan_has_blockers")
    # Every variance must be listed in the plan (so sha-bound, plan_sha256 covers them) and equal the manifest's own.
    _require(plan["variances"] == manifest_variances(assembly.manifest()), "variances_not_listed_in_plan")
    # C2/FQ3: a variance that would emit a V6 fact is unresolved. Refused BEFORE provisioning (the first write).
    require_no_unresolved_variances(plan)
    _require(
        plan["plan_sha256"]
        == plan_sha256(
            plan["manifest_fingerprint"],
            plan["command_digests"],
            plan["variances"],
            plan["dual_control"],
            plan["gl_attribution_sha256"],
        ),
        "plan_sha_not_self_consistent",
    )
    # `opening_apply_scope` is dotmac-billing >= 0.1.0a17 (a16 lacks it). Refuse here, BEFORE the window is provisioned
    # (a write), rather than fail at the loop with an AttributeError or run unscoped (about 3 h slower over 2,565
    # partitions, outside the 10 h budget).
    _require(hasattr(opening_queries, "opening_apply_scope"), "billing_opening_apply_scope_unavailable")
    started = clock() if run_started is None else run_started
    # Decisions are durable (88 F-2): a recorded budget_hold makes the same plan refuse BEFORE any write; only a re-plan
    # or a go-bound override approval id (named in the receipt) releases it.
    entries: list[dict] = pause.read_progress(prior_progress, approved_plan_sha256)
    override = budget.override_approval_id if budget is not None else None
    if budget is not None and pause.decision_state(entries)["hold"] and not override:
        raise OperatorRefusal("budget_hold_recorded")
    if override:  # one-shot (88 M-3): an approval id is consumed by its first use for this plan
        _require(
            not any(
                e.get("kind") == "decision" and e.get("outcome") == "override" and e.get("approval_id") == override
                for e in entries
            ),
            "override_approval_id_reused",
        )

    def emit(entry: dict) -> None:
        """One durable line (fsync'd by the sidecar) and the in-memory copy the gate reads."""
        row = {"run": run_id, "plan_sha256": approved_plan_sha256, "ts": datetime.now(UTC).isoformat(), **entry}
        entries.append(row)
        if progress is not None:
            progress.append(row)

    scope = assembly.scope
    manifest = assembly.manifest()
    window_id = pause.window_id_for(approved_plan_sha256)
    epoch = uuid5(NAMESPACE_URL, f"erp-ar-opening-epoch:{assembly.census.sha256}")
    receipt.update(
        {
            "plan_sha256": approved_plan_sha256,
            "variances": plan["variances"],  # each is an E36b work item; recognise/confirm are post-flip (app_user)
            "exceptions_register_items": exceptions_register_items(plan["variances"]),  # FQ3: open, non-blocking
            "t1_credit_by_currency": t1_credit_by_currency(manifest),
            "cash_lot_residual_by_account": _cash_lot_split(manifest),
            "budget": budget.receipt() if budget is not None else None,  # typed operator inputs, bound to the receipt
            "progress_log": getattr(getattr(progress, "path", None), "name", None),
            "run_id": run_id,
        }
    )

    # 1. provision (billing's trigger insists current_user = 'app_admin'; never the restricted principal)
    with Session(engine) as db, db.begin():
        _set_tenant(db, scope.tenant_id)
        # The ERP two-person policy (#62; default OFF per tenant) is bound at provision and immutable afterwards
        # (billing a13 `dual_control`). Read it here and pass it EXPLICITLY; never rely on billing's default.
        if dual_control is None:
            from erp_v2.governance.policy import dual_control as read_dual_control

            dual_control = read_dual_control(db, scope.tenant_id)
        wanted = "on" if dual_control else "off"
        receipt["dual_control"] = wanted
        _require(
            plan["dual_control"] == wanted, "plan_dual_control_differs_from_policy"
        )  # policy flipped since approval
        _require(authority.expected_dual_control == wanted, "authority_dual_control_differs_from_policy")
        # The writer role is re-checked now, not trusted from the migration: no SET/INHERIT member except this
        # session's operator (SET only), no owned objects, exact R5 privileges.
        role_guard.preflight(
            db.connection(),
            WRITER_ROLE,
            operator=db.scalar(sa.text("SELECT session_user")),
            include_projection=True,
        )
        existing = get_opening_window(db, scope=scope)
        if existing is None:
            # DR3/B2: name any grant app_admin lacks BEFORE the first write (read-only; grants nothing, no migration).
            missing = role_guard.provision_grant_problems(db.connection())
            _require(not missing, "app_admin_grants_missing:" + ";".join(missing))
            db.execute(sa.text("SET LOCAL ROLE app_admin"))
            window = OpeningWindowV1(
                scope=scope,
                window_id=window_id,
                epoch=epoch,
                manifest_version=2,
                manifest_fingerprint=assembly.fingerprint(),
                manifest=manifest,
                principal_name=WRITER_ROLE,
                principal_oid=role_oid(db),
                provision_authority_ref=authority.migration_authority_ref,
                recorded_at=occurred_at,
                dual_control=wanted,  # explicit: never billing's default
            )
            billing.provision_opening_window(
                db, scope=scope, command=ProvisionOpeningWindowV1(window), verifier=authority.provision_verifier()
            )
            receipt["window"] = "provisioned"
        else:
            _require(
                existing.window_id == window_id and existing.manifest_fingerprint == assembly.fingerprint(),
                "existing_window_differs",
            )
            # Reconcile first (88 F-7): a window the DB already shows SEALED is never re-run; read it with
            # `status --require-f7` (the DB-only F7 check) instead.
            _require(get_opening_window_seal(db, scope=scope) is None, "window_already_sealed_run_status")
            receipt["window"] = "resumed"
        _verify_window_dual_control(get_opening_window(db, scope=scope), wanted)
    receipt["window_id"] = str(window_id)
    setup_seconds = clock() - started  # load + re-plan + provision: reported SEPARATELY (88 F-6)
    emit({"kind": "setup_done", "seconds": setup_seconds})
    receipt["setup_seconds"] = setup_seconds
    if budget is not None and override:
        emit({"kind": "decision", "outcome": "override", "approval_id": override, "budget": budget.receipt()})
        receipt["override_approval_id"] = override

    # 2. import every partition as the restricted principal (committed ones are skipped on a re-run, never replayed)
    # ONE scope around the whole partition loop so the window manifest decodes once per run, not once per partition.
    # The seal below stays OUTSIDE the scope (billing's gate times the loop under the scope and the seal separately);
    # the scope's exit drops the decode cache on success and on any raise.
    partitions = list(assembly.partitions())
    units = pause.partition_units(manifest)
    plan_accounts = {str(p.account_id) for p in partitions}
    with Session(engine) as db, db.begin():
        _set_tenant(db, scope.tenant_id)
        committed_rows = pause.admission_rows(db, scope.tenant_id, window_id, approved_plan_sha256)  # DB = truth
    # Committed progress is rebuilt from the DATABASE by (window, plan), never from a log or a receipt. A committed
    # partition is NEVER replayed (a rebuilt command carries a moved cash target and Billing refuses it as a different
    # request on the same key): it is SKIPPED, and only after the live Billing admission is shown to be exactly the one
    # this plan's ERP row names. Any mismatch is a refusal, never a skip.
    _require(set(committed_rows) <= plan_accounts, "admission_outside_the_approved_plan")
    with Session(engine) as db, db.begin():
        _set_tenant(db, scope.tenant_id)
        live = get_opening_window_admissions(db, scope=scope)
    mismatches = pause.verify_committed(
        committed_rows, live, scope=scope, window_id=window_id, plan_sha256=approved_plan_sha256
    )
    _require(not mismatches, "committed_admission_mismatch:" + ";".join(mismatches))
    done = set(committed_rows)
    start_count = len(done)
    logged = {e["account_id"] for e in entries if e.get("kind", "partition") == "partition"}
    unlogged = done - logged
    if budget is not None:  # more than one committed account in no log = evidence moved or lost (88 H-1)
        _require(len(unlogged) <= 1, "prior_progress_missing")
    unlogged_units = sum(pause.weight(units.get(a, (0, 0))) for a in unlogged)
    receipt.update(
        {
            "start_count": start_count,
            "skipped_admitted": start_count,
            "plan_partitions": len(partitions),
            "projections": [],
        }
    )
    new_commits = since_eval = 0
    start_deferred: list[bool] = []
    held: dict[str, dict] = {}  # account -> {partition, reason_code, code}: left out of the seal, admitted AFTER it

    def evaluate(reason: str) -> bool:
        """Project, record the decision durably, and report whether the run must hold (UNSEALED)."""
        remaining = sum(
            pause.weight(units.get(str(p.account_id), (0, 0)))
            for p in partitions
            if str(p.account_id) not in done and str(p.account_id) not in held
        )
        setup = pause.setup_seconds_from(entries)
        try:
            projection = pause.project(
                pause.samples_from(entries),
                remaining_units=remaining,
                policy=budget,
                current_run=run_id,
                unlogged_units=unlogged_units,
                setup_seconds=setup,
                held_actual=len(held),
            )
        except ValueError as exc:
            if reason == "start":
                # Nothing is measured yet (the one committed partition was never logged): record NO decision and let
                # the N-gate decide once this run has its own samples. A hold here would strand the window, because
                # every override would hit the same empty evidence.
                start_deferred.append(True)
                return False
            # later decision points: no timing evidence at all is fail closed, a hold, never a guess
            projection = {"over_budget": True, "total_seconds": None, "error": str(exc)}
        projection.update({"reason": reason, "committed_total": len(done), "new_commits": new_commits})
        receipt["projections"].append(projection)
        hold = projection["over_budget"]
        emit(
            {
                "kind": "decision",
                "outcome": "budget_hold" if hold else "continue",
                "reason": reason,
                "committed_total": len(done),
                "projection": projection,
                "budget": budget.receipt(),
            }
        )
        if hold:  # the deliberate pause: window provisioned, UNSEALED; a restart refuses until re-plan or override
            receipt["outcome"] = "budget_hold"
            receipt["hold"] = {
                "reason": reason,
                "committed_total": len(done),
                "projected_seconds": projection["total_seconds"],
                "budget_seconds": budget.budget_seconds,
            }
        return hold

    # A decision at the START of every run, before any new admission, from ALL prior evidence (88 H-2): a stale
    # `continue` is never trusted. A fresh run with nothing committed has no evidence yet; the N-gate covers it.
    if budget is not None and start_count > 0 and evaluate("start"):
        return receipt
    gate_pending = budget is not None and (start_count < budget.gate_after or bool(start_deferred))

    with opening_queries.opening_apply_scope():
        for partition in partitions:
            account = str(partition.account_id)
            if account in done:
                continue  # committed and verified at the start of the run: skipped, never replayed
            # The N-gate rules BEFORE the admission that follows the N-th commit (88 F-1), then every
            # `reproject_every` new commits.
            if budget is not None:
                if gate_pending and len(done) >= budget.gate_after:
                    gate_pending, since_eval = False, 0
                    if evaluate("gate"):
                        return receipt
                elif not gate_pending and since_eval >= budget.reproject_every:
                    since_eval = 0
                    if evaluate("reproject"):
                        return receipt
            started_at = clock()
            receipt["in_flight"] = {
                "partition": partition.source_account_key,
                "started_at": datetime.now(UTC).isoformat(),
                "status": "open",
            }
            work_done = False  # True once every statement ran: an error after it is an error AT the commit
            try:
                with Session(engine) as db, db.begin():
                    _set_tenant(db, scope.tenant_id)
                    target = get_opening_cash_target(db, scope=scope, billing_account_id=partition.account_id)
                    command = assembly.command(
                        partition,
                        target=target,
                        migration_authority_ref=authority.migration_authority_ref,
                        occurred_at=occurred_at,
                        idempotency_key=f"erp-ar-opening:{approved_plan_sha256[:16]}:{partition.account_id}",
                    )
                    from dotmac_billing import opening_account_command_digest_v2

                    # The plan bound each partition's command digest at approval (built WITHOUT an idempotency key).
                    # Re-derive it now from the live target: a different digest means the partition (or its target)
                    # moved since approval, so this import is not the approved one.
                    plain = opening_account_command_digest_v2(
                        assembly.command(
                            partition,
                            target=target,
                            migration_authority_ref=authority.migration_authority_ref,
                            occurred_at=occurred_at,
                        )
                    )
                    _require(plan["command_digests"].get(account) == plain, "partition_digest_differs_from_plan")
                    digest = opening_account_command_digest_v2(command)
                    db.execute(sa.text(f"SET LOCAL ROLE {WRITER_ROLE}"))
                    result = import_opening_lane_partition(db, scope=scope, command=command, authority=authority)
                    db.execute(sa.text("RESET ROLE"))
                    db.execute(
                        sa.text(
                            f"INSERT INTO public.{TABLE} (id, tenant_id, source_account_key, currency, "
                            "billing_account_id, billing_receipt_id, posting_group_id, window_id, command_digest, "
                            "manifest_fingerprint, "
                            "census_sha256, snapshot_sha256, plan_sha256, applied_by) VALUES "
                            "(:id, :t, :k, :c, :a, :r, :g, :w, :d, :m, :cs, :ss, :p, :by) "
                            "ON CONFLICT (tenant_id, billing_account_id) DO NOTHING"
                        ),
                        {
                            "id": uuid5(NAMESPACE_URL, f"erp-ar-opening-admission:{result.receipt_id}"),
                            "t": scope.tenant_id,
                            "k": partition.source_account_key,
                            "c": partition.currency,
                            "a": result.billing_account_id,
                            "r": result.receipt_id,
                            "g": result.posting_group_id,
                            "w": window_id,
                            "d": digest,
                            "m": assembly.fingerprint(),
                            "cs": assembly.census.sha256,
                            "ss": assembly.census.snapshot_sha256,
                            "p": approved_plan_sha256,
                            "by": applied_by,
                        },
                    )
                    # DO NOTHING also swallows a CONFLICTING row. Read back what is persisted and require it to be
                    # exactly this partition's admission (window, plan, account, receipt, digest); an exact retry
                    # passes and added no second row, a mismatch is refused and never counts toward progress.
                    persisted = pause.persisted_admission(db, scope.tenant_id, result.billing_account_id)
                    expected = {
                        "account": str(result.billing_account_id),
                        "receipt_id": str(result.receipt_id),
                        "command_digest": digest,
                        "window_id": str(window_id),
                        "plan_sha256": approved_plan_sha256,
                    }
                    _require(persisted == expected, "admission_conflict_differs_from_expected")
                    work_done = True
                # The block exited cleanly: the transaction COMMITTED. Only now is the partition evidence.
            except BillingError as exc:
                # Only under dual_control "off" can a hold be admitted later (an "on" window needs an Approvals port the
                # ERP does not have), so under "on" a hold is a refusal that aborts for a re-plan (A3-3).
                if not work_done and exc.code in HOLD_CODES and wanted == "off":
                    # An operational hold: this partition's own transaction rolled back, nothing was admitted. It is
                    # recorded as HELD and the run continues; it seals OUT and is admitted after the seal (L-5).
                    held[account] = {
                        "partition": partition.source_account_key,
                        "reason_code": HOLD_CODES[exc.code],
                        "code": exc.code,
                    }
                    # Cap (A3-2): more holds than the approved H is a plan that no longer matches the approval. Abort
                    # BEFORE the seal rather than seal out an unbounded set.
                    if budget is not None and len(held) > budget.held_count:
                        receipt["aborted"] = {"partition": partition.source_account_key, "code": exc.code}
                        receipt["held_exceeds_approved"] = {"held": len(held), "approved": budget.held_count}
                        raise OperatorRefusal("held_exceeds_approved_h") from exc
                    receipt["held"].append({"account_id": account, **held[account]})
                    receipt["in_flight"] = None
                    emit({"kind": "held", "account_id": account, **held[account]})
                    continue
                # any other refusal aborts for a re-plan
                _in_flight_failed(receipt, work_done, exc)
                receipt["aborted"] = {"partition": partition.source_account_key, "code": exc.code}
                raise OperatorRefusal(f"import_refused:{exc.code}") from exc
            except Exception as exc:
                _in_flight_failed(receipt, work_done, exc)
                raise
            seconds = clock() - started_at
            lines, receipts = units.get(account, (0, 0))
            receipt["in_flight"] = None
            receipt["admitted"].append(
                {
                    "partition": partition.source_account_key,
                    "currency": partition.currency,
                    "receipt_id": str(result.receipt_id),
                    "posting_group_id": str(result.posting_group_id),
                    "command_digest": digest,
                    "seconds": seconds,
                    "units": {"lines": lines, "receipts": receipts},
                }
            )
            done.add(account)
            emit(  # after the COMMIT, so the log can never name a partition the DB lacks
                {
                    "kind": "partition",
                    "window_id": str(window_id),
                    "partition": partition.source_account_key,
                    "account_id": account,
                    "receipt_id": str(result.receipt_id),
                    "start_monotonic": started_at,
                    "end_monotonic": started_at + seconds,
                    "duration_seconds": seconds,
                    "units": {"lines": lines, "receipts": receipts},
                }
            )
            new_commits += 1
            since_eval += 1
        # Mandatory pre-seal check (88 F-4): a short plan or a short final segment is still compared with the budget
        # before the irreversible seal, with the seal floor and the held admissions included.
        if budget is not None and evaluate("pre_seal"):
            return receipt

    # 3. seal with the coupled watermark and the full admissions population
    seal_done = False
    seal_started = clock()
    receipt["in_flight"] = {"phase": "seal", "started_at": datetime.now(UTC).isoformat(), "status": "open"}
    try:
        with Session(engine) as db, db.begin():
            _set_tenant(db, scope.tenant_id)
            window = get_opening_window(db, scope=scope)
            _require(window is not None and window.window_id == window_id, "window_missing_at_seal")
            admissions = get_opening_window_admissions(db, scope=scope)
            held_ids = tuple(sorted((UUID(a) for a in held), key=str))
            command = SealOpeningWindowV1(
                scope=scope,
                window_id=window_id,
                epoch=epoch,
                manifest_fingerprint=assembly.fingerprint(),
                admissions=admissions,
                coupled_watermark=coupled_watermark,
                command_key=f"erp-ar-opening-seal:{approved_plan_sha256[:16]}",
                authority_ref=authority.migration_authority_ref,
                occurred_at=occurred_at,
                held_account_ids=held_ids,  # sealed OUT; admitted afterwards by `admit-holds`
                operational_holds=tuple(OpeningOperationalHoldV1(i, held[str(i)]["reason_code"]) for i in held_ids),
            )
            db.execute(sa.text(f"SET LOCAL ROLE {WRITER_ROLE}"))
            try:
                seal = seal_opening_lane(db, scope=scope, command=command, authority=authority)
            except BillingError as exc:
                raise OperatorRefusal(f"seal_refused:{exc.code}") from exc
            db.execute(sa.text("RESET ROLE"))
            # `sealed` needs the DB to agree: population count == ERP admission rows == the plan's partitions. A
            # mismatch aborts BEFORE the commit, so the seal rolls back with it (fail closed, window stays open).
            admitted = pause.count_admissions(db, scope.tenant_id, window_id, approved_plan_sha256)
            _require(
                seal.population_count == admitted == len(partitions) - len(held),
                "seal_population_differs_from_admissions_or_plan",
            )
            fingerprint = get_opening_window(db, scope=scope).manifest_fingerprint
            seal_done = True
    except OperatorRefusal:
        receipt["in_flight"]["status"] = "rolled_back"
        raise
    except Exception as exc:
        # An error AT the seal's commit (the body completed) is classified like a partition's: a lost connection leaves
        # the seal's fate UNKNOWN (exit 5, reconcile from the DB, never a re-run first); `sealed` is NOT reported.
        _in_flight_failed(receipt, seal_done, exc)
        raise
    receipt["in_flight"] = None
    emit({"kind": "seal_done", "seconds": clock() - seal_started})  # measured seal time, for the post-seal budget
    receipt["sealed"] = True
    receipt["window_manifest_fingerprint"] = fingerprint
    receipt["seal_population_digest"] = seal.population_digest
    receipt["seal_population_count"] = seal.population_count
    # The seal COMMITTED. `sealed` is still earned only by the DB: one-to-one plan / ERP / LIVE Billing rows and the
    # population digest recomputed from them (never the exit code, the receipt or the log alone).
    try:
        with Session(engine) as db, db.begin():
            _set_tenant(db, scope.tenant_id)
            db.execute(sa.text("SET TRANSACTION READ ONLY"))
            problems = pause.f7_problems(
                db,
                scope=scope,
                plan_sha256=approved_plan_sha256,
                plan_accounts=plan_accounts,
                manifest_fingerprint=assembly.fingerprint(),
                receipt_seal_digest=seal.population_digest,
                plan_variances=plan["variances"],
                plan_command_digests=plan["command_digests"],
            )
    except Exception as exc:  # a lost connection or error here: the seal COMMITTED, so it is unverified, not refused
        receipt["outcome"] = "seal_unverified"
        receipt["f7_problems"] = [f"verification_failed:{type(exc).__name__}"]
        raise OperatorRefusal("post_seal_verification_failed") from exc
    receipt["f7_problems"] = problems
    # `held_unresolved:<n>` is the EXPECTED state right after a seal that left holds out (ruling L-5); anything else
    # the DB check reports is not.
    other = [p for p in problems if not p.startswith("held_unresolved:")]
    if other:  # the seal COMMITTED but the DB does not prove it: reconcile (exit 5), never a re-plan
        receipt["outcome"] = "seal_unverified"
        raise OperatorRefusal("post_seal_verification_failed")
    # F7 waits until no held item is unresolved: sealed with holds is NOT complete (exit 8, `admit-holds` next).
    receipt["outcome"] = "sealed_holds_pending" if held else "sealed"
    return receipt


def _in_flight_failed(receipt: dict, work_done: bool, exc: BaseException) -> None:
    """The in-flight partition did NOT enter `admitted[]`. Record what is known: `rolled_back` (an error before the
    commit, or one the database reported itself) or `unknown` (the commit's fate is not known: lost connection)."""

    status = pause.commit_status(exc) if work_done else "rolled_back"
    if receipt.get("in_flight") is None:
        receipt["in_flight"] = {}
    receipt["in_flight"]["status"] = status
    if status == "unknown":
        receipt["outcome"] = "commit_uncertain"


# --- admit-holds: the post-seal admission of the sealed hold list (ruling L-5) -------------------------------------


class _HoldUnresolvable(Exception):
    """The held account's target moved since the plan was approved: it has activity and is not admissible."""


def admit_holds(engine, **kwargs) -> dict:
    """Admit every partition on the SEALED hold list through billing a17's post-seal hold path, one per transaction.

    Same discipline as `apply_opening`: `receipt["outcome"]` is always set (`holds_resolved` 0, `budget_hold` 4,
    `refused` 2, `commit_uncertain` / `seal_unverified` 5); a hold admission is recorded only AFTER its COMMIT; the
    DATABASE (Billing's hold admissions) is the truth for what is already admitted. Post-seal admissions are counted
    separately from the originals and never added to the sealed population."""

    receipt: dict = {
        "kind": "ar-opening-admit-holds",
        "hold_admitted": [],
        "unresolvable": [],
        "in_flight": None,
    }
    try:
        return _admit_holds(engine, receipt=receipt, **kwargs)
    except OperatorRefusal as exc:
        exc.receipt = receipt
        _fail(receipt)
        raise
    except role_guard.WriterRoleRefused as exc:
        _fail(receipt)
        raise OperatorRefusal(str(exc), receipt) from exc
    except Exception as exc:
        _fail(receipt)
        prefix = "commit_uncertain" if receipt["outcome"] == "commit_uncertain" else "admit_holds_failed"
        raise OperatorRefusal(f"{prefix}:{type(exc).__name__}", receipt) from exc


def _admit_holds(
    engine,
    *,
    receipt: dict,
    assembly,
    authority,
    plan: dict,
    approved_plan_sha256: str,
    occurred_at: datetime,
    dispositions: dict,
    maker_ref: str,
    env: dict | None = None,
    budget: pause.BudgetPolicy | None = None,
    progress=None,
    prior_progress: Sequence[Path] = (),
    run_id: str = "run",
    clock: Callable[[], float] = time.monotonic,
    run_started: float | None = None,
) -> dict:
    from dotmac_billing import get_opening_cash_target, get_opening_window, get_opening_window_seal
    from dotmac_billing.errors import BillingError
    from dotmac_billing.opening_hold_contracts import AdmitHeldOpeningAccountV2, OpeningHoldDispositionV1
    from dotmac_billing.opening_lane import admit_held_opening_lane_partition

    env = os.environ if env is None else env
    _require(env.get("ERP_AR_OPENING_APPLY") == "1", "explicit_apply_authorization_required")
    _require(_HEX64.fullmatch(approved_plan_sha256 or "") is not None, "approved_plan_sha_required")
    _require(plan["plan_sha256"] == approved_plan_sha256, "approved_plan_sha_mismatch")
    _require(plan["census_sha256"] == assembly.census.sha256, "census_sha_mismatch")
    _require(plan["manifest_fingerprint"] == assembly.fingerprint(), "manifest_fingerprint_mismatch")
    _require(plan["preview_ok"] is True, "plan_has_blockers")
    _require(
        plan["plan_sha256"]
        == plan_sha256(
            plan["manifest_fingerprint"],
            plan["command_digests"],
            plan["variances"],
            plan["dual_control"],
            plan["gl_attribution_sha256"],
        ),
        "plan_sha_not_self_consistent",
    )
    # C2: refused BEFORE any hold admission (a held partition's variance would emit its V6 at admission).
    require_no_unresolved_variances(plan)
    receipt["exceptions_register_items"] = exceptions_register_items(plan["variances"])  # FQ3: open, non-blocking
    _require(bool((maker_ref or "").strip()), "hold_maker_ref_required")
    started = clock() if run_started is None else run_started
    entries: list[dict] = pause.read_progress(prior_progress, approved_plan_sha256)
    override = budget.override_approval_id if budget is not None else None
    if budget is not None and pause.decision_state(entries)["hold"] and not override:
        raise OperatorRefusal("budget_hold_recorded")
    if override:  # one-shot, exactly as for apply
        _require(
            not any(
                e.get("kind") == "decision" and e.get("outcome") == "override" and e.get("approval_id") == override
                for e in entries
            ),
            "override_approval_id_reused",
        )

    def emit(entry: dict) -> None:
        row = {"run": run_id, "plan_sha256": approved_plan_sha256, "ts": datetime.now(UTC).isoformat(), **entry}
        entries.append(row)
        if progress is not None:
            progress.append(row)

    scope = assembly.scope
    window_id = pause.window_id_for(approved_plan_sha256)
    partitions = {str(p.account_id): p for p in assembly.partitions()}
    receipt.update(
        {
            "plan_sha256": approved_plan_sha256,
            "window_id": str(window_id),
            "run_id": run_id,
            "budget": budget.receipt() if budget is not None else None,
            "maker_ref": maker_ref,
        }
    )
    with Session(engine) as db, db.begin():
        _set_tenant(db, scope.tenant_id)
        window = get_opening_window(db, scope=scope)
        _require(window is not None and window.window_id == window_id, "window_missing_or_other_plan")
        _require(get_opening_window_seal(db, scope=scope) is not None, "window_not_sealed")
        # Billing's hold admission consults an Approvals port only under dual_control "on". ERP has no adapter for it
        # (RefusingHoldApprovals), so "on" is refused up front, fail closed; "off" (the ERP default) needs none.
        _require(window.dual_control == "off", "hold_admission_needs_approvals_adapter")
        state = pause.hold_state(db, scope=scope)
        _require(state["listed"] <= set(partitions), "hold_list_outside_the_approved_plan")
        pending = sorted(state["listed"] - state["admitted"])
        receipt["held_listed"] = len(state["listed"])
        receipt["hold_admissions_at_start"] = len(state["admitted"])
        _require(all(a in dispositions for a in pending), "hold_disposition_missing")
        if pending:
            # The writer closure does not hold the hold-audit table yet: refuse here (named, before any write) rather
            # than at the first INSERT. The widening is a reviewed grant that is NOT part of this change.
            role_guard.preflight(
                db.connection(),
                WRITER_ROLE,
                operator=db.scalar(sa.text("SELECT session_user")),
                include_projection=True,
                extra_privileges=role_guard.HOLD_ADMISSION_PRIVILEGES,
            )
    receipt["pending_at_start"] = len(pending)
    emit({"kind": "setup_done", "seconds": clock() - started})
    if budget is not None and override:
        emit({"kind": "decision", "outcome": "override", "approval_id": override, "budget": budget.receipt()})
        receipt["override_approval_id"] = override

    def evaluate(reason: str, remaining: int) -> bool:
        projection = pause.project_holds(entries, pending=remaining, policy=budget)
        projection["reason"] = reason
        receipt.setdefault("projections", []).append(projection)
        hold = projection["over_budget"]
        emit(
            {
                "kind": "decision",
                "outcome": "budget_hold" if hold else "continue",
                "reason": reason,
                "projection": projection,
                "budget": budget.receipt(),
            }
        )
        if hold:
            receipt["outcome"] = "budget_hold"
            receipt["hold"] = {"reason": reason, "projected_seconds": projection["total_seconds"]}
        return hold

    with opening_queries_scope():
        for index, account in enumerate(pending):
            if budget is not None and evaluate("hold_start" if index == 0 else "hold_next", len(pending) - index):
                return receipt
            partition = partitions[account]
            started_at = clock()
            receipt["in_flight"] = {
                "partition": partition.source_account_key,
                "phase": "hold_admission",
                "started_at": datetime.now(UTC).isoformat(),
                "status": "open",
            }
            work_done = False
            try:
                with Session(engine) as db, db.begin():
                    _set_tenant(db, scope.tenant_id)
                    target = get_opening_cash_target(db, scope=scope, billing_account_id=partition.account_id)
                    imported = assembly.command(
                        partition,
                        target=target,
                        migration_authority_ref=authority.migration_authority_ref,
                        occurred_at=occurred_at,
                        idempotency_key=f"erp-ar-opening-hold:{approved_plan_sha256[:16]}:{partition.account_id}",
                    )
                    from dotmac_billing import opening_account_command_digest_v2

                    plain = opening_account_command_digest_v2(
                        assembly.command(
                            partition,
                            target=target,
                            migration_authority_ref=authority.migration_authority_ref,
                            occurred_at=occurred_at,
                        )
                    )
                    if plan["command_digests"].get(account) != plain:  # the target moved since approval: activity
                        raise _HoldUnresolvable
                    disposition = dispositions[account]
                    command = AdmitHeldOpeningAccountV2(
                        scope=scope,
                        window_id=window_id,
                        import_command=imported,
                        disposition=OpeningHoldDispositionV1(
                            disposition_ref=disposition["disposition_ref"],
                            disposition_digest=disposition["disposition_digest"],
                        ),
                        maker_ref=maker_ref,
                        approval_request_id=None,  # dual_control "off" only: a supplied approval is refused
                    )
                    db.execute(sa.text(f"SET LOCAL ROLE {WRITER_ROLE}"))
                    result = admit_held_opening_lane_partition(db, scope=scope, command=command, authority=authority)
                    db.execute(sa.text("RESET ROLE"))
                    # C5: the ERP held-balance evidence row, in the SAME transaction as Billing's admission and as the
                    # operator session (the restricted writer has NO grant on this table). Any failure below rolls
                    # back Billing's admission and this row together.
                    receivable_minor, credit_minor = partition_opening_amounts(assembly.manifest(), partition)
                    evidence = {
                        "billing_account_id": str(result.billing_account_id),
                        "billing_receipt_id": str(result.receipt_id),
                        "posting_group_id": str(result.posting_group_id),
                        "window_id": str(window_id),
                        "plan_sha256": approved_plan_sha256,
                        "census_sha256": assembly.census.sha256,
                        "snapshot_sha256": assembly.census.snapshot_sha256,
                        "manifest_fingerprint": assembly.fingerprint(),
                        "plan_command_digest": plain,
                        "command_digest": opening_account_command_digest_v2(imported),
                        "disposition_digest": disposition["disposition_digest"],
                        "source_account_key": partition.source_account_key,
                        "currency": partition.currency,
                        "receivable_minor": receivable_minor,
                        "credit_minor": credit_minor,
                    }
                    # DO NOTHING also swallows a CONFLICTING row: `insert_hold_evidence` returns what is persisted and
                    # it must be exactly this admission (as for the originals' INSERT); an exact replay passes and
                    # adds no second row, a mismatch refuses and rolls Billing's admission back with it.
                    persisted = pause.insert_hold_evidence(
                        db, tenant_id=scope.tenant_id, evidence=evidence, applied_by=maker_ref
                    )
                    _require(persisted == evidence, "hold_evidence_conflict")
                    work_done = True
            except (_HoldUnresolvable, BillingError) as exc:
                code = getattr(exc, "code", None)
                if isinstance(exc, _HoldUnresolvable) or (not work_done and code == HOLD_ACTIVITY_CODE):
                    # Billing admits only a PRISTINE account after the seal; this one has activity, so it can NOT be
                    # resolved on this route. Named, recorded, never silent; the others are still attempted.
                    reason = (
                        "target_changed_since_plan" if isinstance(exc, _HoldUnresolvable) else "account_has_activity"
                    )
                    # P2 (Michael, 16 Dec): nobody writes to a held account between cutoff and seal, so activity is a
                    # FENCE BREACH. The account stays blocked (never admitted, never resolved in F7: `held_unresolved`)
                    # and goes to manual exceptions review. The named outcome is `hold_unresolvable` (exit 9).
                    entry = {
                        "partition": partition.source_account_key,
                        "account_id": account,
                        "reason": reason,
                        "fence_breach": True,
                        "disposition": "manual_exceptions_review",
                    }
                    receipt["unresolvable"].append(entry)
                    receipt["in_flight"] = None
                    emit({"kind": "hold_unresolvable", **entry})
                    continue
                _in_flight_failed(receipt, work_done, exc)
                receipt["aborted"] = {"partition": partition.source_account_key, "code": code}
                raise OperatorRefusal(f"hold_admission_refused:{code}") from exc
            except Exception as exc:
                _in_flight_failed(receipt, work_done, exc)
                raise
            seconds = clock() - started_at
            receipt["in_flight"] = None
            receipt["hold_admitted"].append(
                {
                    "partition": partition.source_account_key,
                    "account_id": account,
                    "receipt_id": str(result.receipt_id),
                    "seconds": seconds,
                }
            )
            emit(  # a DIFFERENT kind from `partition`: a post-seal admission is never an original
                {
                    "kind": "hold_admission",
                    "account_id": account,
                    "receipt_id": str(result.receipt_id),
                    "duration_seconds": seconds,
                }
            )
    if receipt["unresolvable"]:  # a NAMED outcome: held accounts with activity cannot be admitted; F7 will not pass
        receipt["outcome"] = "hold_unresolvable"
        return receipt
    try:
        with Session(engine) as db, db.begin():
            _set_tenant(db, scope.tenant_id)
            db.execute(sa.text("SET TRANSACTION READ ONLY"))
            problems = pause.f7_problems(
                db,
                scope=scope,
                plan_sha256=approved_plan_sha256,
                plan_accounts=set(partitions),
                manifest_fingerprint=assembly.fingerprint(),
                plan_variances=plan["variances"],
                plan_command_digests=plan["command_digests"],
            )
    except Exception as exc:
        receipt["outcome"] = "seal_unverified"
        receipt["f7_problems"] = [f"verification_failed:{type(exc).__name__}"]
        raise OperatorRefusal("hold_verification_failed") from exc
    receipt["f7_problems"] = problems
    if problems:
        receipt["outcome"] = "seal_unverified"
        raise OperatorRefusal("hold_verification_failed")
    receipt["outcome"] = "holds_resolved"
    return receipt


def opening_queries_scope():
    from dotmac_billing import opening_queries

    return opening_queries.opening_apply_scope()


# --- command line --------------------------------------------------------------------------------------------------


def _receipt_fd(path: Path) -> int:
    _require(path.parent.resolve(strict=True) == Path(os.path.abspath(path.parent)), "receipt_symlink_forbidden")
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_inputs(args, source_url: str, ar_account_ids=None):
    """Read the three legacy tables + customers on a READ ONLY connection and build the census."""

    from erp_v2.importer.ar_census import build_census, load_legacy_rows
    from erp_v2.importer.identity_cli import _manifest, _safe_engine

    manifest = _manifest(Path(args.manifest).read_bytes())
    _require(_sha(Path(args.snapshot_file)) == manifest.snapshot_sha256, "snapshot_digest_mismatch")
    _require(len(manifest.tenant_extent) == 1, "single_tenant_extent_required")
    cutoff = datetime.fromisoformat(args.cutoff)
    relabel_keys = parse_relabel_keys(getattr(args, "functional_currency_payment_keys", ""))
    header_rate = parse_header_standard_rate(getattr(args, "header_standard_rate", None))
    treatment_map, map_sha = treatment_map_input(args)
    engine = _safe_engine(source_url)
    try:
        with engine.connect() as source, source.begin():
            source.execute(sa.text("SET TRANSACTION READ ONLY"))
            source.execute(sa.text("SET LOCAL row_security = off"))
            _require(
                source.scalar(sa.text("SELECT current_database()")) == manifest.source_database,
                "source_database_mismatch",
            )
            rows = load_legacy_rows(source, cutoff, treatment_map)
            customers = [dict(r) for r in source.execute(sa.text(CUSTOMER_SQL)).mappings()]
            gl_rows = None
            if ar_account_ids:
                from erp_v2.importer.ar_attribution import load_gl_rows

                gl_rows = load_gl_rows(
                    source,
                    ar_account_ids,
                    cutoff,
                    relabel_payment_keys=relabel_keys,
                    functional_currency=args.functional_currency,
                )
    finally:
        engine.dispose()
    from dotmac_billing.contracts import PartyDocumentSnapshotV1, PostalAddressSnapshotV1

    seller = PartyDocumentSnapshotV1(
        legal_name=os.environ.get("ERP_SELLER_LEGAL_NAME", ""),
        address=PostalAddressSnapshotV1(line_one=os.environ.get("ERP_SELLER_ADDRESS_LINE", ""), country_code="NG"),
    )
    _require(bool(seller.legal_name) and bool(seller.address.line_one), "seller_identity_required")
    snapshot = customer_snapshot_from(customers)
    try:
        census = build_census(
            snapshot_sha256=manifest.snapshot_sha256,
            cutoff=cutoff,
            invoices=rows["invoices"],
            payments=rows["payments"],
            allocations=rows["allocations"],
            customer_snapshot=snapshot,
            seller=seller,
            functional_currency_payment_keys=relabel_keys,
            functional_currency=args.functional_currency,
            tax_treatment_map_sha256=map_sha,
            header_standard_rate=header_rate,
        )
    except CurrencyRelabelError as exc:  # keep the specific code (legacy payment key + failed check), never generic
        raise OperatorRefusal(str(exc)) from exc
    if relabel_keys:  # the same relabel for the assembly's payments (the census above already verified it)
        from erp_v2.importer.ar_census import apply_currency_relabels

        relabelled, _ = apply_currency_relabels(
            rows["invoices"], rows["payments"], rows["allocations"], relabel_keys, args.functional_currency
        )
        rows = {**rows, "payments": relabelled}
    return manifest, rows, customers, census, snapshot, seller, gl_rows


def _ar_control_account_ids(destination_url: str, tenant: UUID) -> list[str]:
    """Ids of the destination account coded 1400 (legacy account ids are v2 account ids). Read only."""

    from dotmac_accounting.models import Account

    from erp_v2.importer.identity_cli import _safe_engine

    engine = _safe_engine(destination_url)
    try:
        with Session(engine) as db, db.begin():
            db.execute(sa.text("SET TRANSACTION READ ONLY"))
            _set_tenant(db, tenant)
            return [
                str(i)
                for i in db.scalars(sa.select(Account.id).where(Account.tenant_id == tenant, Account.code == "1400"))
            ]
    finally:
        engine.dispose()


def _capture(manifest, params):
    from dotmac_billing.opening_contracts import OpeningCaptureV1

    from erp_v2.importer.billing_opening import MAPPING_VERSION, SOURCE_SYSTEM

    cutoff = datetime.fromisoformat(params["cutoff"])
    return OpeningCaptureV1(
        source_system=SOURCE_SYSTEM,
        source_repository_sha=manifest.candidate_revision,
        installation_id=manifest.source_database,
        schema_heads=tuple(h for h in params["source_schema_heads"].split(",") if h),
        snapshot_id=manifest.snapshot_sha256,
        captured_at=datetime.fromisoformat(params["captured_at"]),
        economic_cutoff=cutoff,
        recorded_cutoff=cutoff,
        isolation="repeatable_read",
        population_version="1",
        source_authority_ref=params["source_authority_ref"],
        account_mapping_version=MAPPING_VERSION,
        cash_mapping_version=MAPPING_VERSION,
    )


def _run(args) -> dict:
    if args.command not in ("apply", "admit-holds"):
        return _run_inner(args, None, 0.0)
    own = Path(str(args.receipt) + ".progress")
    try:
        progress = pause.ProgressLog(own)  # O_EXCL, fsync'd per line: a kill loses nothing already committed
    except FileExistsError as exc:  # a reused receipt path must never append to (or hide) an earlier run's evidence
        raise OperatorRefusal("progress_sidecar_exists") from exc
    try:
        started = time.monotonic()
        progress.append(
            {
                "kind": "run_started",
                "run": Path(args.receipt).name,
                "plan_sha256": args.approved_plan_sha256,
                "ts": datetime.now(UTC).isoformat(),
                "monotonic": started,
            }
        )
        return _run_inner(args, progress, started)
    finally:
        progress.close()


def _run_inner(args, progress, run_started: float) -> dict:
    from dotmac_kernel.cache import TenantScope

    from erp_v2.importer.ar_assembly import ArAssembly, ErpOpeningAuthority
    from erp_v2.importer.ar_census import normalise_rows
    from erp_v2.importer.identity_cli import _safe_engine

    treatment_map_input(args)  # refuse a missing or invalid map before any database is touched
    parse_header_standard_rate(getattr(args, "header_standard_rate", None))
    source_url = os.environ.pop("LEGACY_DATABASE_URL", "")
    destination_url = os.environ.pop("MIGRATION_DATABASE_URL", "")
    _require(bool(source_url), "operator_database_materials_required")
    _require(
        "DATABASE_URL" not in os.environ and "PLATFORM_DATABASE_URL" not in os.environ,
        "serving_database_materials_forbidden",
    )
    ar_accounts = None
    if destination_url:
        from erp_v2.importer.identity_cli import _manifest as _read_manifest

        extent = _read_manifest(Path(args.manifest).read_bytes()).tenant_extent
        _require(len(extent) == 1, "single_tenant_extent_required")
        ar_accounts = _ar_control_account_ids(destination_url, UUID(extent[0]))
    manifest, rows, _customers, census, snapshot, seller, gl_rows = _load_inputs(args, source_url, ar_accounts)
    attribution: dict = {}
    if gl_rows is not None:  # B-14 input: per-customer legacy 1400 attribution (needs the destination chart)
        from erp_v2.importer.ar_attribution import build_attribution

        lines, owners = gl_rows
        try:
            attribution = build_attribution(
                census,
                gl_lines=lines,
                journal_owners=owners,
                invoice_types={str(i["invoice_id"]): str(i.get("invoice_type") or "") for i in rows["invoices"]},
                functional_currency=args.functional_currency,
            )
        except CensusError as exc:
            raise OperatorRefusal(str(exc).split(":")[0]) from exc
    if args.command == "census":
        receipt = census.receipt()
        receipt.update(attribution)  # gl_attribution and its sha
        return receipt
    _require(bool(attribution), "gl_attribution_required")  # plan and apply are bound to the per-party split
    _require(bool(destination_url), "operator_database_materials_required")
    tenant = UUID(manifest.tenant_extent[0])
    scope = TenantScope(tenant)
    params = {
        "cutoff": args.cutoff,
        "captured_at": args.captured_at,
        "source_schema_heads": args.source_schema_heads,
        "source_authority_ref": args.source_authority_ref,
        "migration_authority_ref": args.migration_authority_ref,
        "occurred_at": args.occurred_at,
        "functional_currency_payment_keys": ",".join(
            parse_relabel_keys(getattr(args, "functional_currency_payment_keys", ""))
        ),
        "tax_treatment_map_sha256": census.tax_treatment_map_sha256 or "",
        "header_rate_rounding": "" if census.header_standard_rate is None else HEADER_RATE_ROUNDING,
        "header_standard_rate": ""
        if census.header_standard_rate is None
        else format(census.header_standard_rate.normalize(), "f"),
    }
    engine = _safe_engine(destination_url)
    try:
        carry = list(census.carry_partitions)
        if args.command == "mint":
            _require(os.environ.get("ERP_AR_OPENING_APPLY") == "1", "explicit_apply_authorization_required")
            with Session(engine) as db, db.begin():
                _set_tenant(db, tenant)
                minted = mint_billing_accounts(db, scope=scope, partitions=carry)
            return {"kind": "ar-opening-mint", "census_sha256": census.sha256, "accounts": len(minted)}
        with Session(engine) as db, db.begin():
            _set_tenant(db, tenant)
            db.execute(sa.text("SET TRANSACTION READ ONLY")) if args.command == "plan" else None
            accounts = existing_account_ids(db, scope=scope, partitions=carry)
        _require(len(accounts) == len(carry), "accounts_not_minted")
        ni, np_, na = normalise_rows(rows["invoices"], rows["payments"], rows["allocations"])
        assembly = ArAssembly(
            tenant_id=tenant,
            capture=_capture(manifest, params),
            census=census,
            invoices=ni,
            payments=np_,
            allocations=na,
            account_ids=accounts,
            customer_snapshot=snapshot,
            seller=seller,
        )
        occurred_at = datetime.fromisoformat(args.occurred_at)
        with Session(engine) as db, db.begin():
            _set_tenant(db, tenant)
            db.execute(sa.text("SET TRANSACTION READ ONLY"))
            from erp_v2.governance.policy import dual_control as read_dual_control

            policy_dual_control = read_dual_control(db, tenant)
            plan = build_plan(
                assembly,
                db,
                scope=scope,
                migration_authority_ref=args.migration_authority_ref,
                occurred_at=occurred_at,
                params=params,
                dual_control="on" if policy_dual_control else "off",  # bound into the plan sha
                gl_attribution_sha256=attribution["gl_attribution_sha256"],  # bound into the plan sha
            )
            oid = role_oid(db)
        if args.command in ("apply", "admit-holds") and args.plan_file is not None:
            # A plan REBUILT after partitions were imported carries moved cash targets, so its command digests (and
            # sha) differ from the approved ones. A resume and the post-seal step run the APPROVED plan receipt.
            approved_plan = _load_plan(args.plan_file, args.approved_plan_sha256)
            window_id = pause.window_id_for(args.approved_plan_sha256)
            by_account = {str(p.account_id): p.source_account_key for p in assembly.partitions()}
            with Session(engine) as db, db.begin():
                _set_tenant(db, tenant)
                from dotmac_billing import get_opening_window

                window_exists = get_opening_window(db, scope=scope) is not None
                done_accounts = set(pause.admission_rows(db, tenant, window_id, args.approved_plan_sha256))
                if window_exists:
                    done_accounts |= pause.hold_state(db, scope=scope)["admitted"]
            plan = _adopt_approved_plan(
                plan,
                approved_plan,
                command=args.command,
                window_exists=window_exists,
                committed_keys={by_account[a] for a in done_accounts if a in by_account},
            )
        if args.command == "plan":
            if args.budget_seconds is not None and args.held_count is not None and args.held_cost_seconds is not None:
                plan["budget"] = _budget_policy(args, bound=False).receipt()  # the token Michael's go approves
            return plan
        authority = ErpOpeningAuthority(
            assembly=assembly,
            migration_authority_ref=args.migration_authority_ref,
            role_oid=oid,
            expected_coupled_watermark=args.coupled_watermark,
            expected_dual_control="on" if policy_dual_control else "off",
        )
        budget = _budget_policy(args)  # typed, required for apply; bound to the approved budget sha
        receipt_path = Path(str(args.receipt) + ".progress")
        prior = sorted(set(args.prior_progress or ()) | set(pause.discover_progress(receipt_path.parent)))
        if args.command == "admit-holds":
            return admit_holds(
                engine,
                assembly=assembly,
                authority=authority,
                plan=plan,
                approved_plan_sha256=args.approved_plan_sha256,
                occurred_at=occurred_at,
                dispositions=_hold_dispositions(args),
                maker_ref=args.maker_ref or "",
                budget=budget,
                progress=progress,
                prior_progress=tuple(prior),
                run_id=Path(args.receipt).name,
                run_started=run_started,
            )
        return apply_opening(
            engine,
            assembly=assembly,
            authority=authority,
            plan=plan,
            approved_plan_sha256=args.approved_plan_sha256,
            occurred_at=occurred_at,
            applied_by=args.applied_by,
            coupled_watermark=args.coupled_watermark,
            dual_control=policy_dual_control,
            budget=budget,
            progress=progress,
            prior_progress=tuple(prior),
            run_id=Path(args.receipt).name,
            run_started=run_started,
        )
    finally:
        engine.dispose()


# Fields of a rebuilt plan that legitimately differ once partitions were imported: the per-partition command digests
# (their cash target moved) and everything derived from them, the blockers of those partitions, and the printed token.
_PLAN_AFTER_IMPORT = frozenset(
    {"command_digests", "plan_sha256", "partition_blockers", "preview_ok", "plan_ok", "budget"}
)


def _adopt_approved_plan(rebuilt: dict, approved: dict, *, command: str, window_exists: bool, committed_keys) -> dict:
    """Use the APPROVED plan receipt for a resume or for `admit-holds`, and nothing else (A3-4).

    Refused on a first apply (no window yet): there the rebuilt plan must reproduce the approved sha itself, which is
    the live blocker preview and the "targets unchanged since approval" check. On a resume every rebuilt field must
    equal the approved one, except the per-partition digests (their targets moved) and the blockers of committed
    partitions; each NEW import then re-derives its own digest against the approved one."""

    _require(command == "admit-holds" or window_exists, "plan_file_only_for_a_resume")

    def norm(value):
        return json.loads(json.dumps(value, sort_keys=True, default=str))

    drift = sorted(
        k for k in {*rebuilt, *approved} - _PLAN_AFTER_IMPORT if norm(rebuilt.get(k)) != norm(approved.get(k))
    )

    def open_blockers(plan: dict) -> list:
        return [list(b) for b in norm(plan.get("partition_blockers", [])) if b[0] not in committed_keys]

    if open_blockers(rebuilt) != open_blockers(approved):
        drift.append("partition_blockers")
    _require(not drift, "plan_drift:" + ",".join(sorted(drift)))
    _require(not rebuilt.get("manifest_blockers") and not open_blockers(rebuilt), "plan_has_blockers")
    return approved


def _hold_dispositions(args) -> dict:
    """The reviewed disposition per held account: JSON {account_id: {disposition_ref, disposition_digest}} (the digest
    is `sha256:<64 hex>` of a document held outside Billing). Required by `admit-holds`; refused on any malformation."""

    path = getattr(args, "hold_dispositions", None)
    _require(path is not None, "hold_dispositions_required")
    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise OperatorRefusal("hold_dispositions_unreadable") from exc
    _require(isinstance(raw, dict), "hold_dispositions_invalid")
    for account, item in raw.items():
        _require(
            isinstance(item, dict)
            and isinstance(item.get("disposition_ref"), str)
            and isinstance(item.get("disposition_digest"), str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", item["disposition_digest"]) is not None,
            "hold_dispositions_invalid",
        )
        try:
            UUID(account)
        except ValueError as exc:
            raise OperatorRefusal("hold_dispositions_invalid") from exc
    return raw


def _budget_policy(args, *, bound: bool = True) -> pause.BudgetPolicy:
    """The typed gate inputs. Apply refuses without them (a run with no budget gate is not an allowed run) and refuses
    inputs that do not reproduce the approved budget sha, so the 10 h ruling is not a per-run flag. A value above the
    ruling, or release from a recorded hold, needs a go-bound `--override-approval-id`."""

    _require(
        args.budget_seconds is not None and args.held_count is not None and args.held_cost_seconds is not None,
        "budget_args_required",
    )
    try:
        policy = pause.BudgetPolicy(
            budget_seconds=args.budget_seconds,
            held_count=args.held_count,
            held_cost_seconds=args.held_cost_seconds,
            seal_floor_seconds=args.seal_floor_seconds,
            override_approval_id=(args.override_approval_id or "").strip() or None,
        )
    except ValueError as exc:
        raise OperatorRefusal(str(exc)) from exc
    if bound:
        approved = getattr(args, "approved_budget_sha256", None)
        _require(_HEX64.fullmatch(approved or "") is not None, "approved_budget_sha_required")
        _require(approved == policy.sha256(), "budget_differs_from_approved")
    return policy


def _instant(value: str) -> str:
    """B10: an explicit ISO-8601 instant with an offset, kept verbatim (the plan sha binds the exact value). There is
    deliberately no now() default: plan and apply must be given the same typed values."""

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("an ISO-8601 instant with an offset is required") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("an ISO-8601 instant with an offset is required")
    return value


def _positive_seconds(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("a finite number of seconds is required") from exc
    if parsed != parsed or parsed in (float("inf"), float("-inf")) or parsed < 0:
        raise argparse.ArgumentTypeError("a finite non-negative number of seconds is required")
    return parsed


def _count(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("a non-negative integer is required") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("a non-negative integer is required")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m erp_v2.importer.ar_opening_cli")
    parser.add_argument("command", choices=("census", "mint", "plan", "apply", "admit-holds"))
    for name in ("manifest", "snapshot-file", "receipt"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--cutoff", required=True, help="capture cutoff (ISO-8601 with offset), e.g. the opening date")
    parser.add_argument("--captured-at", required=True, type=_instant, help="capture instant (ISO-8601 with offset)")
    parser.add_argument("--occurred-at", required=True, type=_instant, help="command instant (ISO-8601 with offset)")
    parser.add_argument("--source-schema-heads", default="")
    parser.add_argument("--source-authority-ref", default="")
    parser.add_argument("--migration-authority-ref", default="", help="dotmac-debt-register v<N> of Michael's go")
    parser.add_argument("--approved-plan-sha256")
    parser.add_argument("--coupled-watermark", default="")
    parser.add_argument("--applied-by", default="ar_opening_cli")
    parser.add_argument("--functional-currency", default="NGN", help="currency of journals no document owns")
    parser.add_argument(
        "--functional-currency-payment-keys",
        default="",
        help="comma-separated legacy payment keys treated as the functional currency (owner ruling; default none: "
        "any non-functional AR still refuses). Each must pass the relabel checks or the run refuses",
    )
    parser.add_argument(
        "--header-standard-rate",
        default=None,
        help="setting, default OFF. A fraction such as 0.075: an invoice with header tax and NO line tax code of any "
        "kind, whose header tax_amount equals subtotal x this rate exactly in minor units, gets one standard_rated "
        "snapshot at that rate (amounts from the header) and is listed as header_rate_fallback. Everything else "
        "stays tax_treatment_unresolved",
    )
    parser.add_argument(
        "--treatment-map",
        type=Path,
        default=None,
        help="REQUIRED on census, mint, plan and apply. JSON {legacy tax_code: dotmac_tax code} (the F7 vat-extract "
        "map; every value one of standard_rated, zero_rated, exempt, out_of_scope). Names the treatment of each "
        "taxed invoice; its sha is bound into the census and plan",
    )
    parser.add_argument(
        "--budget-seconds",
        type=_positive_seconds,
        default=None,
        help="apply: the opening-work budget in seconds (10 h = 36000). After N=20 NEW committed partitions the run "
        "projects its total and pauses (outcome budget_hold, exit 4, UNSEALED) when over; bound into the receipt",
    )
    parser.add_argument("--held-count", type=_count, default=None, help="apply: H, held partitions from the F6 plan")
    parser.add_argument(
        "--held-cost-seconds",
        type=_positive_seconds,
        default=None,
        help="apply: h, seconds per held admission (UNSUPPORTED estimate until measured on the real host)",
    )
    parser.add_argument(
        "--seal-floor-seconds",
        type=_positive_seconds,
        default=pause.DEFAULT_SEAL_FLOOR_SECONDS,
        help="apply: the seal-time floor in the projection (default 780, the #1234 full-size estimate)",
    )
    parser.add_argument(
        "--plan-file",
        type=Path,
        default=None,
        help="apply/admit-holds: the APPROVED plan receipt (output of `plan`). Needed to resume or run admit-holds: "
        "a plan rebuilt after imports carries moved cash targets and no longer reproduces the approved sha",
    )
    parser.add_argument(
        "--hold-dispositions",
        type=Path,
        default=None,
        help="admit-holds: JSON {account_id: {disposition_ref, disposition_digest sha256:<64 hex>}} for every held "
        "partition (the reviewed disposition billing records with the post-seal admission)",
    )
    parser.add_argument("--maker-ref", default=None, help="admit-holds: the maker named on each hold admission")
    parser.add_argument(
        "--approved-budget-sha256",
        default=None,
        help="apply: the budget token of the approved plan (printed by `plan` as budget.budget_sha256, carried in "
        "Michael's go). The typed budget inputs must reproduce it; a different value is refused",
    )
    parser.add_argument(
        "--override-approval-id",
        default=None,
        help="apply: a go-bound approval id (register ref). Needed to run above the 10 h ruling or to release a "
        "recorded budget_hold; bound into the receipt and the decision ledger",
    )
    parser.add_argument(
        "--prior-progress",
        type=Path,
        action="append",
        default=None,
        help="apply: the progress sidecar (<receipt>.progress) of an earlier run of the SAME plan; repeatable. Feeds "
        "the budget with the work already spent",
    )
    return parser


def build_status_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m erp_v2.importer.ar_opening_cli status")
    parser.add_argument("--manifest", required=True, type=Path, help="the identity manifest (names the one tenant)")
    parser.add_argument("--approved-plan-sha256", required=True)
    parser.add_argument("--plan", type=Path, required=True, help="the approved plan receipt (output of `plan`)")
    parser.add_argument("--progress", type=Path, action="append", default=[], help="a progress sidecar; repeatable")
    parser.add_argument("--receipt-seal-digest", default=None, help="optional cross-check of the receipt's digest")
    parser.add_argument("--require-f7", action="store_true", help="exit 7 unless the DB-only F7 check passes")
    return parser


def _plan_accounts(path: Path, approved: str) -> tuple[list[str], str]:
    """The approved plan's partitions and manifest fingerprint, from the plan receipt, after proving it IS the
    approved plan (named sha, self-consistent sha, no blockers)."""

    plan = _load_plan(path, approved)
    return sorted(plan["command_digests"]), plan["manifest_fingerprint"]


def _load_plan(path: Path, approved: str) -> dict:
    try:
        plan = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise OperatorRefusal("plan_unreadable") from exc
    _require(plan.get("plan_sha256") == approved, "approved_plan_sha_mismatch")
    _require(plan.get("preview_ok") is True, "plan_has_blockers")
    _require(
        plan["plan_sha256"]
        == plan_sha256(
            plan["manifest_fingerprint"],
            plan["command_digests"],
            plan["variances"],
            plan["dual_control"],
            plan["gl_attribution_sha256"],
        ),
        "plan_sha_not_self_consistent",
    )
    return plan


def status_main(argv) -> int:
    """READ-ONLY reconcile: the DB admissions for (window, plan) against the union of the progress logs, plus the F7
    entry check as a DATABASE-ONLY check (one-to-one plan / ERP / live Billing rows, population digest recomputed from
    the live rows against the verified seal; any hold refuses; also a V6-emitting variance (memo and batch ones do
    not block), a REFUSED V6 row, or held evidence that is missing or differs). Prints JSON (ids and counts only),
    including `refused_v6` rows by id. Writes and modifies nothing.

    Exit 0 consistent (read `f7_ready`), 6 evidence defect (the log names a partition the DB lacks: STOP and
    escalate), 7 with --require-f7 when F7 is not ready, 2 refused. A process exit code 0 or a receipt is never F7
    evidence; this is."""

    args = build_status_parser().parse_args(argv)
    try:
        _require(_HEX64.fullmatch(args.approved_plan_sha256 or "") is not None, "approved_plan_sha_required")
        url = os.environ.pop("MIGRATION_DATABASE_URL", "")
        _require(bool(url), "operator_database_materials_required")
        accounts, fingerprint = _plan_accounts(args.plan, args.approved_plan_sha256)
        approved = _load_plan(args.plan, args.approved_plan_sha256)  # sha-bound: its variances and digests are too
        from dotmac_kernel.cache import TenantScope

        from erp_v2.importer.identity_cli import _manifest as _read_manifest
        from erp_v2.importer.identity_cli import _safe_engine

        extent = _read_manifest(args.manifest.read_bytes()).tenant_extent
        _require(len(extent) == 1, "single_tenant_extent_required")
        scope = TenantScope(UUID(extent[0]))
        entries = pause.read_progress(args.progress, args.approved_plan_sha256)
        engine = _safe_engine(url)
        try:
            with Session(engine) as db, db.begin():
                db.execute(sa.text("SET TRANSACTION READ ONLY"))
                _set_tenant(db, scope.tenant_id)
                report = pause.reconcile(
                    db,
                    scope=scope,
                    plan_sha256=args.approved_plan_sha256,
                    plan_accounts=accounts,
                    log_entries=entries,
                    manifest_fingerprint=fingerprint,
                    receipt_seal_digest=args.receipt_seal_digest,
                    plan_variances=approved["variances"],
                    plan_command_digests=approved["command_digests"],
                )
                # C4: REFUSED V6 rows are listed by id and never modified (the e2_0031 trigger refuses it anyway).
                v6 = pause.refused_v6_rows(db, scope.tenant_id)
                report["refused_v6"] = {"count": len(v6), "rows": v6}
                report["opening_variances_blocking"] = len(blocking_variances(approved["variances"]))
                report["exceptions_register_items"] = exceptions_register_items(approved["variances"])
        finally:
            engine.dispose()
    except OperatorRefusal as exc:
        print(json.dumps({"refusal": exc.reason}))
        return pause.EXIT_REFUSED
    except Exception as exc:  # the class name only
        print(json.dumps({"refusal": "ar_opening_status_refused", "error_type": type(exc).__name__}))
        return pause.EXIT_REFUSED
    print(json.dumps(report, indent=2, sort_keys=True))
    if report["evidence_defect"]:
        return pause.EXIT_EVIDENCE_DEFECT
    if args.require_f7 and not report["f7_ready"]:
        return pause.EXIT_F7_NOT_READY
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["status"]:
        return status_main(argv[1:])
    args = build_parser().parse_args(argv)
    try:
        if args.command in ("mint", "apply", "admit-holds"):
            _require(os.environ.get("ERP_AR_OPENING_APPLY") == "1", "explicit_apply_authorization_required")
        fd = _receipt_fd(args.receipt)
    except Exception:
        print("ar opening refused: authorization or private receipt path")
        return 2
    with os.fdopen(fd, "w") as stream:
        try:
            if args.command in ("plan", "apply", "admit-holds"):
                _require(
                    bool(args.migration_authority_ref) and bool(args.source_authority_ref), "authority_refs_required"
                )
            if args.command in ("apply", "admit-holds"):
                _require(bool(args.coupled_watermark), "coupled_watermark_required")
                _budget_policy(args)  # refuse before any database is touched
            payload, code = _run(args), 0
            if args.command == "plan":  # FQ3: open, non-blocking items are always printed
                print(
                    f"ar opening plan: {len(payload.get('exceptions_register_items', []))} exceptions-register item(s)"
                )
            if args.command == "plan" and not payload["plan_ok"]:
                code = 3  # blockers (`preview_ok` false) or a listed variance: the plan cannot be applied
                if payload["preview_ok"]:
                    payload["not_ok_because"] = "opening_variances_unresolved"
                    print(f"ar opening plan: NOT OK, {len(payload['unresolved_variances'])} unresolved variance(s)")
            if args.command in ("apply", "admit-holds"):  # exit 0 means `sealed` / `holds_resolved` and nothing else
                outcome = payload.get("outcome")
                code = pause.EXIT_CODES.get(outcome, pause.EXIT_REFUSED)
        except OperatorRefusal as exc:
            payload, code = {"refusal": exc.reason}, pause.EXIT_REFUSED
            if args.command in ("apply", "admit-holds"):  # `outcome` is theirs only; other payloads are unchanged
                payload["outcome"] = "refused"
            if exc.receipt:
                payload["partial_receipt"] = exc.receipt  # what was COMMITTED before the abort
                if exc.receipt.get("outcome") in pause.UNCERTAIN_OUTCOMES:
                    payload["outcome"], code = exc.receipt["outcome"], pause.EXIT_COMMIT_UNCERTAIN
        except Exception as exc:  # the class name only: no message text, no values
            payload, code = (
                {"refusal": "ar_opening_command_refused", "error_type": type(exc).__name__},
                pause.EXIT_REFUSED,
            )
            if args.command in ("apply", "admit-holds"):
                payload["outcome"] = "refused"
        json.dump(payload, stream, indent=2, sort_keys=True, default=str)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    if args.command in ("apply", "admit-holds"):  # "done" is retired for apply
        print(f"ar opening apply: {pause.LABELS.get(payload.get('outcome'), 'refused')}")
    else:
        print(f"ar opening {args.command}: " + ("refused" if code == 2 else "done"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
