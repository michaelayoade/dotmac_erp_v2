"""Operator CLI for the transform-to-fit importer.

Commands:
  census   Mapping census receipt (no database access).
  plan     Snapshot-bound plan: reflects live source columns when a
           source DSN env is given, builds every wave spec, and
           reports executable/blocked counts with named gaps.
  execute  Runs executable specs through the pipeline. Triple-locked:
           snapshot manifest + ERP_IMPORT_APPROVED=1 + destination
           DSN env; dry-run unless --apply is also passed.

Every command writes a JSON receipt; nothing prints row data.
Exit codes: 0 ok, 2 refusal (named on stderr), 3 incomplete receipt.
With --allowed-rejections on an --apply run the code answers `accepted` and nothing else: 0 = accepted (receipt
`accepted` true), 4 = the allowed-rejections gate failed (`rejection_gate.violations` names why), 5 = the gate passed
but the run is not accepted for another reason (census not proven, ledger incomplete, Sub-origin check incomplete, an
unreadable source, or a census error; see `table_census.failures` and `census_error`). Without a list exit 3 keeps its
old meaning and the packet decides on the receipt's `accepted` alone, never on the exit code.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid as _uuid
from collections.abc import Mapping, Sequence
from datetime import date as _date
from datetime import datetime as _datetime
from datetime import timezone as _timezone
from decimal import Decimal as _Decimal
from pathlib import Path
from types import SimpleNamespace

import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from erp_v2.importer import asset_register, claims, draft_first, legacy_quotes, stock_history
from erp_v2.importer import census as table_census
from erp_v2.importer import rejection_gate as gate
from erp_v2.importer.destination_guard import (
    INCOMPLETE_CODE,
    GuardReport,
    ImportDestinationNotEmpty,
    ImportGuardRefused,
    ImportLockHeld,
    inspect_destination,
    take_import_lock,
)
from erp_v2.importer.e2 import E2_PAIRINGS, FLEET_PAIRINGS, LEASE_PAIRINGS, PUBLIC_SECTOR_PAIRINGS
from erp_v2.importer.enrolment import (
    CHART_TABLES,
    EnrolmentMaps,
    account_posting_receipt,
    read_account_posting,
    required_maps,
    unbuilt_maps,
)
from erp_v2.importer.executor import SoftParentUnavailable
from erp_v2.importer.history_cutoff import (
    CLASS_STRADDLE,
    CLASS_SUBKOBO,
    REASON_STRADDLE,
    REASON_SUBKOBO,
    REFUSAL_STRADDLE,
    HistoryCutoffRefused,
    classify_straddlers,
    classify_unbalanced,
    not_landed_predicate,
    parse_cutoff,
    write_private_json,
)
from erp_v2.importer.history_cutoff import bind as history_cutoff_bind
from erp_v2.importer.landed_vocabulary import check_landed_values
from erp_v2.importer.ledger_complete import (
    allowlisted_journal_keys,
    exceptions_sha256,
    itemised_written,
    ledger_checks,
    ledger_complete,
    ledger_transition_exceptions_remaining,
)
from erp_v2.importer.minting import MINT_TARGET_TABLES, MintContext, MintResult
from erp_v2.importer.pipeline import order_specs, partition_parent_blocked, run_import
from erp_v2.importer.snapshot import ManifestError, SnapshotManifest
from erp_v2.importer.spec import TransformSpec
from erp_v2.importer.sub_origin import (
    SUB_CUSTOMER_REFERENCE_REASON,
    SUB_PAYMENT_INTENT_REASON,
    SubOriginPolicy,
    key_evidence,
    payment_intents_on_sub_payments,
    sub_tagged_customers_referenced_by_native,
    write_side_file,
)
from erp_v2.importer.transforms import (
    TransformParams,
    TransformParamsError,
    destination_chart,
    read_destination_chart,
)
from erp_v2.importer.transitions import TransitionOutcome, VoidGovernance, run_transitions
from erp_v2.importer.unique_winner import UniqueWinnerRefused
from erp_v2.importer.wave1 import WAVE1_MAPPINGS
from erp_v2.importer.wave2 import WAVE2_PAIRINGS, Pairing
from erp_v2.importer.waves import SOURCE_TABLES
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs
from erp_v2.migrate import EXPECTED_HEADS

_ALL_PAIRINGS = (
    WAVE2_PAIRINGS + ALL_WAVE_PAIRINGS + E2_PAIRINGS + FLEET_PAIRINGS + PUBLIC_SECTOR_PAIRINGS + LEASE_PAIRINGS
)


EXIT_ACCEPTED = 0
EXIT_GATE_FAILED = 4  # the allowed-rejections list does not match the run
EXIT_NOT_ACCEPTED = 5  # the list matches, but the run is not accepted (census unproven, ledger incomplete, ...)


class CliRefusal(RuntimeError):
    """A named operator refusal (exit 2)."""


def _destination_tables() -> dict[str, object]:
    """All composed metadata tables keyed schema.name (kernel Base)."""

    # Importing the assembly registers every module's models on Base.
    from dotmac_kernel.models import Base

    import erp_v2.assembly
    import erp_v2.fleet
    import erp_v2.hr.appraisals
    import erp_v2.hr.attendance
    import erp_v2.hr.discipline
    import erp_v2.hr.feedback
    import erp_v2.hr.lifecycle
    import erp_v2.hr.models
    import erp_v2.hr.recruitment
    import erp_v2.hr.training
    import erp_v2.leases
    import erp_v2.public_sector  # noqa: F401

    return dict(Base.metadata.tables)


_STASHED_ENV: dict[str, str] = {}


def _stash_forbidden_env() -> None:
    """Move owner/source DSN env vars out of the process environment.

    The runtime database binding refuses MIGRATION_/LEGACY_
    DATABASE_URL in a runtime process - and this CLI's defaults use
    exactly those names, while _destination_tables imports the
    assembly (which builds the runtime binding at import). Stashing
    at CLI entry keeps the guard's intent: the credentials live
    only in this operator process's memory, never in the env of
    anything it imports or spawns.
    """

    for name in ("MIGRATION_DATABASE_URL", "LEGACY_DATABASE_URL"):
        if name in os.environ:
            _STASHED_ENV[name] = os.environ.pop(name)


def _take_env(name: str | None) -> str:
    """Read a DSN env var (stashed first) and remove it from the env."""

    if not name:
        return ""
    if name in _STASHED_ENV:
        return _STASHED_ENV.pop(name)
    return os.environ.pop(name, "")


def _resolve_sources(engine: sa.Engine, pairings: Sequence[Pairing]):
    """Resolve declared pairing sources against the real snapshot schemas.

    Pairings declare legacy tables as `public.<name>` (the census
    convention), but the legacy database is multi-schema
    (hr/ar/ap/inv/...). Resolution is by bare table name across
    every snapshot schema: exactly one holder rewrites the pairing
    source to the actual qualified name; zero holders is a named
    missing source; more than one is a named ambiguity and the
    pairing is excluded - never a guessed schema.

    Returns (resolved_pairings, columns_by_resolved_source, report,
    source_schemas) where source_schemas feeds the connection
    search_path enrolment SQL relies on.
    """

    from dataclasses import replace as _dc_replace

    inspector = sa.inspect(engine)
    schemas = [s for s in inspector.get_schema_names() if s not in ("pg_catalog", "information_schema")]
    tables_by_schema = {s: set(inspector.get_table_names(schema=s)) for s in schemas}
    resolution: dict[str, str | None] = {}
    ambiguous: set[str] = set()
    columns: dict[str, tuple[str, ...]] = {}
    unreadable: set[str] = set()
    for declared in sorted({p.source for p in pairings if p.source}):
        bare = declared.rpartition(".")[2]
        holders = [s for s in schemas if bare in tables_by_schema[s]]
        if len(holders) == 1:
            actual = f"{holders[0]}.{bare}"
            resolution[declared] = actual
            try:
                columns[actual] = tuple(c["name"] for c in inspector.get_columns(bare, schema=holders[0]))
            except sa.exc.SQLAlchemyError:
                if not any(p.source == declared and p.source_row_refusal is not None for p in pairings):
                    raise
                resolution[declared] = None
                unreadable.add(declared)
        elif len(holders) > 1:
            resolution[declared] = None
            ambiguous.add(declared)
        else:
            resolution[declared] = None
    resolved_pairings = tuple(
        _dc_replace(p, source=resolution[p.source]) if p.source and resolution.get(p.source) else p
        for p in pairings
        if not p.source or resolution.get(p.source)
    )
    report = {
        "resolved": {d: a for d, a in sorted(resolution.items()) if a and a != d},
        "ambiguous": sorted(ambiguous),
        "missing": sorted(d for d, a in resolution.items() if a is None and d not in ambiguous | unreadable),
        "unreadable": sorted(unreadable),
        "refusal_sources_incomplete": sorted(
            p.source for p in pairings if p.source_row_refusal is not None and not resolution.get(p.source)
        ),
    }
    used_schemas = sorted({a.partition(".")[0] for a in resolution.values() if a})
    return resolved_pairings, columns, report, used_schemas


def _set_search_path(connection: sa.Connection, schemas: Sequence[str]) -> None:
    """Point unqualified enrolment SQL at the legacy schemas (Postgres)."""

    if connection.dialect.name == "postgresql" and schemas:
        connection.execute(sa.text(f"SET search_path = {', '.join(schemas)}, public"))


def _spec_report(specs: Sequence[TransformSpec]) -> dict[str, object]:
    blocked = [
        {"destination": s.destination_table, "missing": list(s.missing_required)}
        for s in specs
        if not s.executable and s.source_row_refusal is None
    ]
    return {
        "specs_total": len(specs),
        "specs_executable": sum(s.executable for s in specs),
        "specs_source_row_refusal": sum(s.source_row_refusal is not None for s in specs),
        "specs_blocked": blocked,
        "residue_columns": sum(len(s.residue) for s in specs),
        "enrolment_maps_required": sorted(required_maps(specs)),
        "enrolment_maps_without_builder": sorted(unbuilt_maps(specs)),
        "sub_origin_excluded_specs": sorted(
            s.destination_table for s in specs if s.sub_origin is SubOriginPolicy.EXCLUDE
        ),
    }


def _census_receipt() -> dict[str, object]:
    generated = [p for p in _ALL_PAIRINGS if p.source is None]
    return {
        "kind": "census",
        "destination_heads": sorted(EXPECTED_HEADS),
        "legacy_tables_named": sum(len(v) for v in SOURCE_TABLES.values()),
        "legacy_tables_by_destination": {k: len(v) for k, v in sorted(SOURCE_TABLES.items())},
        "pairings_total": len(_ALL_PAIRINGS),
        "pairings_generated_or_command": len(generated),
        "wave1_mappings": len(WAVE1_MAPPINGS),
    }


def _write_receipt(path: Path, payload: dict[str, object]) -> None:
    path.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n")


def _load_manifest(args: argparse.Namespace) -> SnapshotManifest:
    if not args.manifest:
        raise CliRefusal("a snapshot manifest is required (--manifest PATH)")
    try:
        return SnapshotManifest.load(Path(args.manifest))
    except ManifestError as exc:
        raise CliRefusal(str(exc)) from exc


def _translate_billing_args(args: argparse.Namespace):
    """Shared billing-plan/preflight input path: JSON rows -> translation."""

    manifest = _load_manifest(args)
    from dotmac_billing.contracts import (  # lazy: billing contracts are heavy
        PartyDocumentSnapshotV1,
        PaymentInstructionsSnapshotV1,
        PostalAddressSnapshotV1,
    )
    from dotmac_billing.opening_contracts import OpeningPartitionV1

    from erp_v2.importer.billing_opening import (
        OpeningTranslationContext,
        OpeningTranslationError,
        translate_partition,
    )

    def _rows(path: str | None) -> list[dict[str, object]]:
        if not path:
            return []
        data = json.loads(Path(path).read_text())
        if not isinstance(data, list):
            raise CliRefusal(f"{path} must contain a JSON list of rows")
        return data  # type: ignore[return-value]

    def _coerce(rows: list[dict[str, object]]) -> list[dict[str, object]]:
        out: list[dict[str, object]] = []
        for row in rows:
            converted: dict[str, object] = {}
            for key, value in row.items():
                if key in ("subtotal", "tax_amount", "total_amount", "amount", "amount_allocated"):
                    converted[key] = _Decimal(str(value))
                elif key in ("invoice_date", "payment_date", "allocated_at"):
                    converted[key] = _datetime.fromisoformat(str(value))
                elif key == "due_date" and value:
                    converted[key] = _date.fromisoformat(str(value))
                else:
                    converted[key] = value
            out.append(converted)
        return out

    seller = PartyDocumentSnapshotV1(
        legal_name=str(os.environ.get("ERP_SELLER_LEGAL_NAME", "")),
        address=PostalAddressSnapshotV1(
            line_one=str(os.environ.get("ERP_SELLER_ADDRESS_LINE", "")),
            country_code=str(os.environ.get("ERP_SELLER_COUNTRY", "NG")),
        ),
    )
    if not seller.legal_name:
        raise CliRefusal("billing-plan requires ERP_SELLER_LEGAL_NAME (document snapshot authority)")
    invoices = _coerce(_rows(args.invoices_json))
    customers: dict[str, PartyDocumentSnapshotV1] = {}
    for invoice in invoices:
        key = str(invoice.get("customer_key", ""))
        legal = invoice.get("customer_legal_name")
        if key and legal and key not in customers:
            customers[key] = PartyDocumentSnapshotV1(
                legal_name=str(legal),
                address=PostalAddressSnapshotV1(
                    line_one=str(invoice.get("customer_address_line", "")),
                    country_code=str(invoice.get("customer_country", "NG")),
                ),
            )
    currencies = sorted({str(i.get("currency_code")) for i in invoices})
    if len(currencies) != 1:
        raise CliRefusal(f"billing-plan translates one currency per partition; got {currencies}")
    context = OpeningTranslationContext(
        partition=OpeningPartitionV1(
            source_account_key=str(args.source_account_key),
            account_id=_uuid.UUID(str(args.account_id)),
            currency=currencies[0],
            precision=int(args.precision),
        ),
        seller=seller,
        customer_snapshot=customers.get,
        payment_instructions=PaymentInstructionsSnapshotV1(method_code="bank_transfer"),
    )
    try:
        result = translate_partition(
            context=context,
            invoices=invoices,
            allocations=_coerce(_rows(args.allocations_json)),
            payments=_coerce(_rows(args.payments_json)),
        )
    except OpeningTranslationError as exc:
        raise CliRefusal(str(exc)) from exc
    return manifest, context, result


def cmd_billing_plan(args: argparse.Namespace) -> int:
    """Translate exported legacy AR rows (JSON) into an opening receipt.

    Exports are read-only operator extracts; this command writes
    nothing anywhere except the receipt file.
    """

    manifest, _context, result = _translate_billing_args(args)
    payload: dict[str, object] = {
        "kind": "billing-plan",
        "manifest": manifest.as_dict(),
        "items": len(result.items),
        "open_ar_minor": result.open_ar_minor,
        "cash_lots": len(result.cash_lots),
        "blockers": [{"source_key": b.source_key, "reason": b.reason} for b in result.blockers],
        "census": result.census,
        "dispositions": [
            {"key": d.identity.key, "disposition": d.disposition, "residual_minor": d.residual_minor}
            for d in result.dispositions
        ],
    }
    _write_receipt(Path(args.receipt), payload)
    return 0 if not result.blockers else 3


def cmd_billing_preflight(args: argparse.Namespace) -> int:
    """Verifier round-trip for one partition. Pure: executes nothing.

    The target fingerprint/watermark come from the destination
    observation at rehearsal; the migration authority ref is the
    named approval. Without an injected signed-grant verifier the
    module preview reports verifier_unavailable - the honest state
    until Starter billing M1 lands Sub-first.
    """

    from dotmac_billing import OpeningTargetV1
    from dotmac_billing.opening_contracts import OpeningCaptureV1
    from dotmac_kernel.cache import TenantScope

    from erp_v2.importer.billing_opening import (
        MAPPING_VERSION,
        OpeningTranslationError,
        build_manifest,
        preflight_opening_import,
    )

    manifest, context, result = _translate_billing_args(args)
    if len(manifest.tenant_extent) != 1:
        raise CliRefusal("billing-preflight requires a single-tenant snapshot extent")
    tenant_id = _uuid.UUID(str(manifest.tenant_extent[0]))
    if not result.carryable or (not result.items and not result.cash_lots):
        # Rev 2: a partition with any blocker is excluded WHOLE (E35); an empty one has nothing to import.
        _write_receipt(
            Path(args.receipt),
            {
                "kind": "billing-preflight",
                "manifest": manifest.as_dict(),
                "importable": False,
                "translation_blockers": [{"source_key": b.source_key, "reason": b.reason} for b in result.blockers],
                "census": result.census,
            },
        )
        return 3 if result.blockers else 0
    economic_cutoff = _datetime.fromisoformat(str(args.economic_cutoff))
    recorded_cutoff = _datetime.fromisoformat(str(args.recorded_cutoff))
    capture = OpeningCaptureV1(
        source_system="legacy-erp",
        source_repository_sha=manifest.candidate_revision,
        installation_id=manifest.source_database,
        schema_heads=tuple(h.strip() for h in str(args.source_schema_heads).split(",") if h.strip()),
        snapshot_id=manifest.snapshot_sha256,
        captured_at=_datetime.now(_timezone.utc),
        economic_cutoff=economic_cutoff,
        recorded_cutoff=recorded_cutoff,
        isolation=str(args.isolation),
        population_version="1",
        source_authority_ref=str(args.source_authority_ref),
        account_mapping_version=MAPPING_VERSION,
        cash_mapping_version=MAPPING_VERSION,
    )
    partition = context.partition
    target = OpeningTargetV1(
        scope=TenantScope(tenant_id),
        account_id=partition.account_id,
        currency=partition.currency,
        precision=partition.precision,
        expected_position_fingerprint=str(args.expected_position_fingerprint),
        posting_watermark=str(args.posting_watermark),
    )
    try:
        opening_manifest = build_manifest(tenant_id=tenant_id, capture=capture, translation=result)
        preflight = preflight_opening_import(
            translation=result,
            manifest=opening_manifest,
            target=target,
            migration_authority_ref=str(args.migration_authority_ref),
            occurred_at=recorded_cutoff,
        )
    except OpeningTranslationError as exc:
        raise CliRefusal(str(exc)) from exc
    payload: dict[str, object] = {
        "kind": "billing-preflight",
        "manifest": manifest.as_dict(),
        "manifest_fingerprint": preflight.manifest_fingerprint,
        "idempotency_key": preflight.idempotency_key,
        "admissible": preflight.admissible,
        "importable": preflight.importable,
        "cash_residual_minor": preflight.cash_residual_minor,
        "receivable_residual_minor": preflight.receivable_residual_minor,
        "preview_blocker_codes": list(preflight.preview_blocker_codes),
        "translation_blockers": [
            {"source_key": b.source_key, "reason": b.reason} for b in preflight.translation_blockers
        ],
        "census": result.census,
    }
    _write_receipt(Path(args.receipt), payload)
    return 0 if preflight.importable else 3


SIDE_FILE_SUFFIX = ".sub-origin-keys.json"
TRANSFORMS_FILE_SUFFIX = ".transforms.json"
TRANSFORM_MAP_NAMES = frozenset({"supplier_line_transforms", "supplier_invoice_transforms"})


def _sub_origin_receipt(source_engine: sa.Engine, source_schemas, reports, receipt_path: Path) -> dict[str, object]:
    """Per-spec exclusion census, Sub-tagged customers native rows reference,
    and payment intents on Sub-tagged payments.

    Full sorted key lists go to a mode-600 side file beside the receipt; the
    receipt carries counts, a sha256 of the newline-joined sorted keys and the
    side-file name. `incomplete` lists named reasons the run cannot be complete.
    """

    side_path = receipt_path.with_name(receipt_path.name + SIDE_FILE_SUFFIX)
    side: dict[str, list[str]] = {}
    incomplete: list[str] = []
    specs_out = []
    for r in reports:
        if r.census is not None:
            side[f"excluded:{r.destination_table}"] = list(r.sub_origin_excluded_keys)
            specs_out.append(
                {
                    "source_table": r.source_table,
                    "destination_table": r.destination_table,
                    "census": r.census,
                    "excluded": key_evidence(list(r.sub_origin_excluded_keys), side_path.name),
                }
            )
        if r.sub_customer_ref_rows:
            side[f"customer_ref_rows:{r.destination_table}"] = list(r.sub_customer_ref_rows)
            specs_out.append(
                {
                    "source_table": r.source_table,
                    "destination_table": r.destination_table,
                    "references_sub_tagged_customer": key_evidence(list(r.sub_customer_ref_rows), side_path.name),
                }
            )
    section: dict[str, object] = {"specs": specs_out, "side_file": side_path.name}
    if not any(r.census is not None for r in reports):
        section["customers_referenced_by_native"] = {"skipped": "no exclude specs in this run"}
    else:
        try:
            with source_engine.connect() as conn:
                _set_search_path(conn, source_schemas)
                customers = sub_tagged_customers_referenced_by_native(conn)
        except sa.exc.SQLAlchemyError as exc:  # fail closed: an unrunnable census fails the run
            section["customers_referenced_by_native"] = {"error": type(exc).__name__}
            incomplete.append(f"sub-origin customer census could not run ({type(exc).__name__})")
        else:
            keys = list(customers.pop("keys"))
            customers.pop("via_invoices"), customers.pop("via_payments")
            side["customers_referenced_by_native"] = keys
            section["customers_referenced_by_native"] = {**customers, **key_evidence(keys, side_path.name)}
    # Independent of every exclude/customer_payment spec: any run that reads
    # payment_intent must check it for intents on Sub-tagged payments.
    if any(r.source_table.rpartition(".")[2] == "payment_intent" for r in reports):
        try:
            with source_engine.connect() as conn:
                _set_search_path(conn, source_schemas)
                intents = payment_intents_on_sub_payments(conn)
        except sa.exc.SQLAlchemyError as exc:  # never skipped silently
            section["payment_intents_on_sub_payments"] = {"error": type(exc).__name__}
            incomplete.append(f"payment_intent census could not run ({type(exc).__name__})")
        else:
            side["payment_intents_on_sub_payments"] = intents
            section["payment_intents_on_sub_payments"] = key_evidence(intents, side_path.name)
            if intents:
                incomplete.append(SUB_PAYMENT_INTENT_REASON)
    if any(r.sub_customer_ref_rows for r in reports):
        incomplete.append(SUB_CUSTOMER_REFERENCE_REASON)
    if side:
        try:
            write_side_file(side_path, side)
        except OSError as exc:
            section["side_file_error"] = type(exc).__name__
            incomplete.append(f"side file could not be written ({type(exc).__name__})")
    section["incomplete"] = incomplete
    return section


PARAMS_HINT = (
    "declare import.fallback_expense_account (the Finance-named account for lines legacy left without an expense "
    "account) in the --import-params-json file"
)


def _specs_before_transform_consumer(executable: Sequence[TransformSpec]) -> list[str]:
    """Destination tables of the specs ordered before the first spec that consumes a transform map."""

    ran: list[str] = []
    for spec in executable:
        if spec.source_row_refusal is None and required_maps((spec,)) & TRANSFORM_MAP_NAMES:
            break
        if spec.destination_table not in ran:
            ran.append(spec.destination_table)
    return ran


def _trial_land_chart(
    source_conn: sa.Connection,
    dest_conn: sa.Connection,
    executable: Sequence[TransformSpec],
    run_constants: Mapping[str, object],
    history_cutoff,
    params: TransformParams,
) -> dict[str, object]:
    """Dry run only: land the two chart specs for real inside a savepoint (own EnrolmentMaps, so the run's caches stay
    untouched), judge the fallback on the real destination chart, and always roll the savepoint back."""

    chart_specs = [s for s in executable if s.source_row_refusal is None and s.destination_table in CHART_TABLES]
    savepoint = dest_conn.begin_nested()
    try:
        receipt = run_import(
            source_conn,
            dest_conn,
            chart_specs,
            enrolment=EnrolmentMaps(source_conn, dest_conn),
            run_constants=run_constants,
            dry_run=False,
            commit_per_spec=False,
            history_cutoff=history_cutoff,
        )
        written = {r.destination_table: r.written for r in receipt.reports}
        trial = {
            "ok": False,
            "accounts_landed": written.get("mod_accounting.accounts", 0),
            "categories_landed": written.get("mod_accounting.account_categories", 0),
            "chart_exceptions": sum(len(r.exceptions) for r in receipt.reports),
        }
        params.validate(destination_chart(read_destination_chart(dest_conn)))
        trial["ok"] = True
        return trial
    except TransformParamsError as exc:
        raise CliRefusal(f"{exc.code}: {PARAMS_HINT}; dry run, rolled back; nothing written") from exc
    finally:
        if savepoint.is_active:
            savepoint.rollback()


def _transforms_receipt(enrolment: EnrolmentMaps, receipt_path: Path) -> tuple[dict[str, object], list[str]]:
    """Counts, per-rule amounts, the legacy = carried + transformed + queued partition and the declared parity delta of
    the supplier-invoice transforms. The itemised bridge goes to a mode-600 side file (sha256 in the receipt)."""

    ledger = enrolment.transform_ledger()
    if ledger is None:
        return {"ran": False}, []
    section: dict[str, object] = {
        "ran": True,
        **ledger.summary(),
        "fallback_validation": enrolment.fallback_validation(),
    }
    incomplete: list[str] = []
    side_path = receipt_path.with_name(receipt_path.name + TRANSFORMS_FILE_SUFFIX)
    try:
        ledger.write_itemised(side_path)
        section["itemised_file"] = side_path.name
    except OSError as exc:
        section["itemised_file_error"] = type(exc).__name__
        incomplete.append(f"itemised bridge file could not be written ({type(exc).__name__})")
    if not section["partition"]["balanced"]:  # type: ignore[index]
        incomplete.append("transform partition does not balance")
    if section["queue"]["invoices"]:  # type: ignore[index]
        incomplete.append("transform queue is not empty")
    section["incomplete"] = incomplete
    return section, incomplete


def cmd_census(args: argparse.Namespace) -> int:
    _write_receipt(Path(args.receipt), _census_receipt())
    return 0


def _plan_destination_guard(
    args: argparse.Namespace, manifest, receipt: dict[str, object], specs: Sequence[object]
) -> bool:
    """F23: when a destination DSN env is set, report (read-only, no lock) whether the destination is non-empty."""

    dsn = _take_env(getattr(args, "dest_url_env", None))
    if not dsn:
        receipt["destination_guard"] = {"checked": False, "reason": "no destination DSN env set"}
        return True
    tenant = _uuid.UUID(str(manifest.tenant_extent[0])).hex if len(manifest.tenant_extent) == 1 else None
    engine = sa.create_engine(dsn, hide_parameters=True)
    try:
        with engine.connect() as connection:
            report = inspect_destination(connection, specs, _destination_tables(), tenant)
            connection.rollback()
            if report.tables_checked == 0:
                raise ImportGuardRefused(INCOMPLETE_CODE, "no tables were checked")
    except ImportGuardRefused as exc:
        receipt["destination_guard"] = {"checked": False, "refusal": exc.code, "message": str(exc)}
        return False
    finally:
        engine.dispose()
    receipt["destination_guard"] = {"checked": True, **report.as_dict()}
    return True


def _pairing_stand_ins(pairings: Sequence[Pairing]) -> tuple[SimpleNamespace, ...]:
    """Pairings-only plan (no source DSN): the importable destinations, from the pairings themselves."""

    return tuple(
        SimpleNamespace(destination_table=p.destination, source_row_refusal=None)
        for p in pairings
        if p.source is not None
    )


def cmd_plan(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    receipt: dict[str, object] = {
        "kind": "plan",
        "manifest": manifest.as_dict(),
        "destination_heads": sorted(EXPECTED_HEADS),
    }
    dsn = _take_env(args.source_url_env)
    if not dsn:
        receipt["mode"] = "pairings-only (no source DSN env set)"
        receipt["pairings"] = _census_receipt()
        ok = _plan_destination_guard(args, manifest, receipt, _pairing_stand_ins(_ALL_PAIRINGS))
        _write_receipt(Path(args.receipt), receipt)
        return 0 if ok else 3
    engine = sa.create_engine(dsn, hide_parameters=True)
    with engine.connect() as connection:
        connection.execute(sa.text("SELECT 1"))
    present, source_columns, resolution, _schemas = _resolve_sources(engine, _ALL_PAIRINGS)
    specs, generated = build_specs(present, source_columns, _destination_tables())
    receipt["mode"] = "reflected"
    receipt["sources_reflected"] = len(source_columns)
    receipt["source_resolution"] = resolution
    receipt["sources_missing_on_snapshot"] = resolution["missing"] + resolution["ambiguous"]
    receipt["generated_destinations"] = len(generated)
    receipt["specs"] = _spec_report(specs)
    ok = _plan_destination_guard(args, manifest, receipt, specs)
    _write_receipt(Path(args.receipt), receipt)
    return 0 if ok else 3


def _mint_dict(result: MintResult) -> dict[str, object]:
    return {
        "step": result.step,
        "created": result.created,
        "existing": result.existing,
        "blockers": list(result.blockers),
        "refused": result.refused,
        "excluded_sub_origin": result.excluded_sub_origin,
        "details": dict(result.details),
    }


def _json_arg(path: str | None, label: str) -> dict | None:
    if not path:
        return None
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict):
        raise CliRefusal(f"{label} must be a JSON object")
    return data


def _execute_run_constants(args: argparse.Namespace, manifest) -> dict[str, object]:
    """Per-run constant supply for spec run-supplied columns.

    Everything here is a declared operator input or a provenance
    fact of the run itself - never invented row data:
    tenant (single-extent manifests), currency minor units
    (operator-declared for the tenant functional currency),
    source owner/version provenance, and the enrolment actor
    refs when ERP_ENROLMENT_ACTOR_ID is supplied.
    """

    constants: dict[str, object] = {
        "source_owner": args.source_owner,
        "source_version": args.source_version or manifest.candidate_revision,
    }
    if len(manifest.tenant_extent) == 1:
        # Module tenant_id columns are CHAR(32) hex; a dashed UUID
        # string would not fit (found live at Gate 4).
        constants["tenant_id"] = _uuid.UUID(str(manifest.tenant_extent[0])).hex
    if args.minor_units is not None:
        constants["minor_units"] = int(args.minor_units)
    actor = (os.environ.get("ERP_ENROLMENT_ACTOR_ID") or "").strip() or None
    if actor:
        actor_hex = _uuid.UUID(actor).hex
        constants.update(
            {
                "created_by_id": actor_hex,
                "imported_by_id": actor_hex,
                "created_by_ref": actor_hex,
                "invited_by_ref": actor_hex,
            }
        )
    return constants


def _mint_context(args: argparse.Namespace, run_constants: dict[str, object]) -> MintContext:
    tenant = run_constants.get("tenant_id")
    if tenant is None:
        raise CliRefusal("--mint requires a single-tenant snapshot extent (minting is tenant-scoped)")
    return MintContext(
        tenant_id=tenant,
        actor_id=(os.environ.get("ERP_ENROLMENT_ACTOR_ID") or "").strip() or None,
        occurred_at=_datetime.now(_timezone.utc),
        payroll_net_payable_account_ref=os.environ.get("ERP_PAYROLL_NET_PAYABLE_ACCOUNT_REF") or None,
        tax_rule_policy=_json_arg(args.tax_rule_policy_json, "--tax-rule-policy-json"),
        tax_band_rule_binding=_json_arg(args.tax_band_binding_json, "--tax-band-binding-json"),
    )


# Mint steps the execute path runs itself. Every MINT_STEPS entry must be reachable:
# these two tuples plus the MAP_MINTS values (lazy, before the consuming spec) cover
# them all, and tests/test_importer_cli.py asserts it.
EXECUTE_PRE_MINTS = ("kernel_tenants", "functional_currency_settings")  # tenants first; FK parent
EXECUTE_POST_MINTS = ("pay_rule_bases", "tax_rules", "payee_bank_instructions", "stock_history_lines")


def _void_governance(manifest) -> VoidGovernance | None:
    """Migration actor + stable run reference for the governed legacy-void landing."""

    actor = (os.environ.get("ERP_ENROLMENT_ACTOR_ID") or "").strip() or None
    if not actor:
        return None
    return VoidGovernance(
        migration_actor=str(_uuid.UUID(actor)),
        approval_reference=f"legacy-migration:{manifest.candidate_revision}:{manifest.snapshot_sha256[:16]}",
        voided_at=_datetime.now(_timezone.utc),
    )


LEGACY_VOID_ACTOR_REFUSAL = "legacy_void_requires_migration_actor"


LEGACY_VOID_COUNT_REFUSAL = "legacy_void_count_unavailable"


def _legacy_void_journal_count(engine: sa.Engine, schemas, specs, history_cutoff=None) -> int | None:
    """Legacy VOID journals that will land; 0 only when there is no journal spec.

    Pre-cutoff journals (B-13) never land, so they do not need the migration actor.
    ``None`` means the count query failed: the caller must fail closed, never assume zero.
    """

    spec = next((s for s in specs if s.destination_table == "mod_accounting.journal_entries"), None)
    if spec is None:
        return 0
    try:
        with engine.connect() as conn:
            _set_search_path(conn, schemas)
            if spec.history_cutoff is not None and history_cutoff is not None:
                skipped = not_landed_predicate(
                    spec.history_cutoff,
                    spec.source_table,
                    spec.column_map.get("id", ""),
                    spec.column_map.get("journal_id"),
                )
                return int(
                    conn.execute(
                        history_cutoff_bind(
                            f"SELECT count(*) FROM {spec.source_table} WHERE status = 'VOID' AND NOT {skipped}",  # noqa: S608
                            history_cutoff,
                        )
                    ).scalar_one()
                )
            return int(
                conn.execute(sa.text(f"SELECT count(*) FROM {spec.source_table} WHERE status = 'VOID'")).scalar_one()  # noqa: S608
            )
    except sa.exc.SQLAlchemyError:
        return None


HISTORY_CUTOFF_HINT = (
    "pass --history-cutoff <ISO date> (the last closed day, e.g. 2025-12-31): closed years reach v2 only through "
    "the B-9 opening journal, so a run that copies journal history without the cutoff would double count them"
)


def _journals_without_legacy_posted_lines(engine: sa.Engine, schemas, specs, keys: set[str]) -> set[str] | None:
    """The subset of legacy journal ``keys`` that have NO posted ledger line in the legacy snapshot (DR11 A allow-list
    proof). ``None`` means the proof could not be taken (no ledger spec, or the query failed): nothing is allow-listed.
    """

    if not keys:
        return set()
    ledger = next((s for s in specs if s.destination_table == "mod_accounting.posted_ledger_lines"), None)
    column = ledger.column_map.get("journal_id") if ledger is not None else None
    if ledger is None or not column:
        return None
    ordered = sorted(keys)
    having: set[str] = set()
    try:
        with engine.connect() as conn:
            _set_search_path(conn, schemas)
            for start in range(0, len(ordered), 10000):
                rows = conn.execute(
                    sa.text(
                        f"SELECT DISTINCT CAST({column} AS TEXT) AS jid FROM {ledger.source_table} "  # noqa: S608
                        f"WHERE CAST({column} AS TEXT) IN :ids"
                    ).bindparams(sa.bindparam("ids", expanding=True)),
                    {"ids": ordered[start : start + 10000]},
                )
                having.update(str(r.jid) for r in rows)
    except sa.exc.SQLAlchemyError:
        return None
    return keys - having


def _history_cutoff(args: argparse.Namespace, executable, source_engine: sa.Engine, schemas):
    """Resolve and verify the B-13 cutoff BEFORE any write.

    Required whenever an executable spec declares one (the cutover profile always includes the journal pairings):
    a missing or invalid flag refuses the whole run. Journals straddling the cutoff are classified and excluded as
    units (E39), with a mode-600 side file.
    Returns (cutoff date or None, receipt section).
    """

    needing = [s.destination_table for s in executable if s.history_cutoff is not None]
    raw = getattr(args, "history_cutoff", None)
    if not needing:
        # Nothing here applies a cutoff (e.g. a master-data-only batch); a supplied flag is still validated and the
        # receipt says it applied to no pairing.
        if raw:
            try:
                return parse_cutoff(raw), {"history_cutoff": parse_cutoff(raw).isoformat(), "applies_to": []}
            except HistoryCutoffRefused as exc:
                raise CliRefusal(f"{exc.code}: {HISTORY_CUTOFF_HINT}; nothing written") from exc
        return None, {"history_cutoff": None, "applies_to": []}
    try:
        cutoff = parse_cutoff(raw)
    except HistoryCutoffRefused as exc:
        raise CliRefusal(f"{exc.code}: {HISTORY_CUTOFF_HINT}; nothing written") from exc
    # STRADDLE_SPEC (W8): a journal crossing the cutoff is classified (S1/S2) and excluded as a UNIT (journal, lines,
    # ledger lines) with class E39, not refused. Whenever ANY cutoff pairing runs. The mode-600 side file is written
    # BEFORE any database write; the run refuses if it cannot be written or if the classifier and the exclusion
    # predicate disagree.
    try:
        with source_engine.connect() as conn:
            _set_search_path(conn, schemas)
            straddlers = classify_straddlers(conn, cutoff)
    except HistoryCutoffRefused as exc:
        raise CliRefusal(f"{exc.code}: the straddle census failed ({exc}); nothing written") from exc
    straddle_section: dict[str, object] = {
        "class": CLASS_STRADDLE,
        "reason": REASON_STRADDLE,
        "count": len(straddlers),
        "journals": sorted(j.journal for j in straddlers),
        "s1": sum(1 for j in straddlers if j.kind == "S1"),
        "s2": sum(1 for j in straddlers if j.kind == "S2"),
        "sum_s_j": format(sum((_Decimal(j.s_j) for j in straddlers), _Decimal(0)), "f"),
        "side_file": None,
        "side_file_sha256": None,
    }
    receipt = getattr(args, "receipt", None)
    if straddlers or receipt:
        if not receipt:
            raise CliRefusal(f"{REFUSAL_STRADDLE}: no receipt path to write the straddler side file; nothing written")
        path = Path(receipt).with_name(Path(receipt).name + ".straddlers.json")
        try:
            straddle_section["side_file_sha256"] = write_private_json(
                path,
                {
                    "history_cutoff": cutoff.isoformat(),
                    "class": CLASS_STRADDLE,
                    "reason": REASON_STRADDLE,
                    "journals": [j.as_dict() for j in straddlers],
                },
            )
        except OSError as exc:
            raise CliRefusal(
                f"{REFUSAL_STRADDLE}: the straddler side file could not be written ({type(exc).__name__}); "
                "nothing written"
            ) from exc
        straddle_section["side_file"] = path.name
    # E15 (the sub-kobo journals): the SAME shape, in `<receipt>.subkobo.json`, so B-14 can re-post their lines exactly.
    try:
        with source_engine.connect() as conn:
            _set_search_path(conn, schemas)
            unbalanced = classify_unbalanced(conn, cutoff)
    except HistoryCutoffRefused as exc:
        raise CliRefusal(f"{exc.code}: the unbalanced-unit census failed ({exc}); nothing written") from exc
    subkobo_section: dict[str, object] = {
        "class": CLASS_SUBKOBO,
        "reason": REASON_SUBKOBO,
        "count": len(unbalanced),
        "journals": sorted(j.journal for j in unbalanced),
        "sum_net": format(sum((_Decimal(j.net) for j in unbalanced), _Decimal(0)), "f"),
        "side_file": None,
        "side_file_sha256": None,
    }
    if unbalanced or receipt:
        if not receipt:
            raise CliRefusal(f"{REFUSAL_STRADDLE}: no receipt path to write the sub-kobo side file; nothing written")
        path = Path(receipt).with_name(Path(receipt).name + ".subkobo.json")
        try:
            subkobo_section["side_file_sha256"] = write_private_json(
                path,
                {
                    "history_cutoff": cutoff.isoformat(),
                    "class": CLASS_SUBKOBO,
                    "reason": REASON_SUBKOBO,
                    "journals": [j.as_dict() for j in unbalanced],
                },
            )
        except OSError as exc:
            raise CliRefusal(
                f"{REFUSAL_STRADDLE}: the sub-kobo side file could not be written ({type(exc).__name__}); "
                "nothing written"
            ) from exc
        subkobo_section["side_file"] = path.name
    return cutoff, {
        "history_cutoff": cutoff.isoformat(),
        "applies_to": sorted(needing),
        "straddlers": straddle_section,
        "subkobo": subkobo_section,
    }


def _history_cutoff_side_file(reports, receipt_path: Path) -> str | None:
    """Mode-600 side file for the register (B-9r loads it): the pre-cutoff NON-posted journal keys split by legacy
    status (E16b), the unbalanced journals refused as a unit (E15, key and amounts), the post-cutoff reversals whose
    target is pre-cutoff (``reversal_target_before_cutoff``, info) and any undated refusals. The sha256 of the file
    is in the receipt. Returns None when no cutoff pairing ran."""

    import hashlib

    body: dict[str, list[str]] = {}
    ran = False
    for r in reports:
        if r.history_cutoff is None:
            continue
        ran = True
        for status, keys in r.history_cutoff_nonposted_keys.items():
            body[f"pre_cutoff_journal_{status.lower() or 'unknown'}"] = list(keys)
        if r.history_cutoff_unit_refused_journals:
            body["E15_unbalanced_journal_unit"] = [
                f"{j}|debit={d}|credit={c}" for j, d, c in r.history_cutoff_unit_refused_journals
            ]
        if r.history_cutoff_reversal_targets:
            body["reversal_target_before_cutoff"] = [
                f"{j}|legacy_target={t}" for j, t in r.history_cutoff_reversal_targets
            ]
        undated = [e.source_key for e in r.exceptions if e.reason == "history_cutoff_undated"]
        if undated:
            body[f"undated_{r.destination_table.rpartition('.')[2]}"] = undated
    if not ran:
        return None
    path = receipt_path.with_name(receipt_path.name + ".history_cutoff.json")
    write_side_file(path, body)
    return hashlib.sha256(path.read_bytes()).hexdigest()


STOCK_HISTORY_FILE_SUFFIX = ".stock-histories.json"


def _stock_unsettled(plan: stock_history.StockPlan | None, purpose: str) -> int:
    """Histories needing a store count hold every run that is not a rehearsal (review: a rehearsal may rule them)."""

    return plan.unsettled_histories if plan is not None and purpose != "rehearsal" else 0


def _paid_claims_payable(
    source: sa.Connection, dest: sa.Connection, specs: Sequence[TransformSpec], tenant_hex: str | None
) -> int | None:
    """Design c0-status-words 3.5: v1 paid claims in a payable v2 state (must be 0). 0 when the run has no claim
    pairing; None when the check could not be taken (the census then cannot prove)."""

    if not any(s.destination_table == claims.CLAIM_TABLE and s.source_row_refusal is None for s in specs):
        return 0
    try:
        with dest.begin_nested():  # a swallowed database error must not leave the run's transaction broken
            return claims.paid_claims_in_payable_state(source, dest, tenant_hex)
    except Exception:
        return None


def _walk_incomplete(outcomes: Sequence[TransitionOutcome]) -> int | None:
    """Rows of claims and draft-first documents still not at their planned word after the walk (review M1). 0 when
    the run walked none; None when a walk did not take the check (a dry run): the census then cannot prove."""

    watched = [
        o for o in outcomes if o.destination_table == claims.CLAIM_TABLE or o.destination_table in draft_first.FAMILIES
    ]
    if any(o.walk_incomplete is None for o in watched):
        return None
    return sum(o.walk_incomplete or 0 for o in watched)


def _stock_balances_not_rebuilt(plan: stock_history.StockPlan | None, purpose: str) -> int:
    """1 for every run that is not a rehearsal and carries stock movements: the importer writes movements only and
    the balances projection cannot be rebuilt yet (the rebuild command is a follow-up PR), so v2's stock page would be
    empty and every issue would fail. The follow-up PR removes this failure together with the working command."""

    return 1 if plan is not None and purpose != "rehearsal" and plan.source_movements > 0 else 0


def _stock_section_blocks(section: Mapping[str, object]) -> bool:
    """The stock section alone keeps the run incomplete AND unaccepted: the side file could not be written, or named
    lines the plan calls for were not made (``--mint`` absent, or the step refused or blocked)."""

    return "side_file_error" in section or bool(section.get("named_lines_not_made"))


def _stock_lines_made(post_mints: Sequence[MintResult]) -> bool:
    """The named-lines step ran and was neither refused nor blocked (review C6). ``--mint`` alone proves nothing."""

    step = next((m for m in post_mints if m.step == "stock_history_lines"), None)
    return step is not None and step.refused is None and not step.blockers


def _stock_history_receipt(
    enrolment: EnrolmentMaps, source_conn: sa.Connection, receipt_path: Path, *, lines_made: bool
) -> dict[str, object]:
    """Importer fix 7: the stock histories' counts for the receipt, and the AFFECTED histories (item and warehouse
    codes, what each needs, every listed movement id) in a mode-600 side file for the store to count. The codes never
    reach the receipt body or a log. ``{"ran": False}`` when the run did not build the stock movement map."""

    plan = enrolment.stock_plan()
    if plan is None:
        return {"ran": False}
    section: dict[str, object] = {"ran": True, **stock_history.summary(plan)}
    # Without --mint the movements land as if the opening and cutover lines existed: the run is then incomplete.
    planned = sum(len(h.lines) for h in plan.histories)
    section["named_lines_not_made"] = 0 if lines_made else planned
    side = receipt_path.with_name(receipt_path.name + STOCK_HISTORY_FILE_SUFFIX)
    try:
        section["side_file"] = side.name
        section["side_file_sha256"] = write_private_json(side, stock_history.histories_detail(plan, source_conn))
    except OSError as exc:
        section["side_file_error"] = type(exc).__name__
    return section


def _guard_destination(
    dest_conn: sa.Connection,
    specs: Sequence[TransformSpec],
    dest_tables: Mapping[str, sa.Table],
    tenant_hex: object,
    *,
    enforce: bool,
) -> GuardReport:
    """Take the importer lock and count tenant rows in the target and ledger-receipt tables (read-only).

    `enforce` (apply): a non-empty destination or a held lock is a named refusal (exit 2, nothing written).
    There is no override; a re-flip uses a fresh genesis.
    """

    try:
        take_import_lock(dest_conn, str(tenant_hex) if tenant_hex else None)
        report = inspect_destination(dest_conn, specs, dest_tables, str(tenant_hex) if tenant_hex else None)
        if enforce:
            report.raise_if_not_empty()
    except (ImportDestinationNotEmpty, ImportLockHeld, ImportGuardRefused) as exc:
        raise CliRefusal(str(exc)) from exc
    return report


def _cutoff_text(args: argparse.Namespace) -> str | None:
    """The run's --history-cutoff as an ISO date (the form the list binds), or None."""

    raw = getattr(args, "history_cutoff", None)
    if raw is None:
        return None
    try:
        # Stripped like `parse_cutoff` does: a value that one parser accepts must not be refused by the other after
        # the apply has committed (N-1: stray spaces lost the receipt).
        return _date.fromisoformat(str(raw).strip()).isoformat()
    except ValueError:
        raise CliRefusal("--history-cutoff must be an ISO date; nothing written") from None


def _set_destination_utc(connection: sa.Connection) -> None:
    """PostgreSQL only: pin the destination session to UTC and commit, so a later rollback cannot undo it.

    A v1 `date` landing in a `timestamptz` column (project `starts_at`/`due_at`) is converted with the SESSION time
    zone; this makes it 00:00 UTC whatever the server default is (importer fix 5, review M-2). Date-only values: compare
    them as dates, never as instants. Not passed as connection `options`, which could replace options already in the
    connection string."""

    if connection.dialect.name != "postgresql":
        return
    connection.execute(sa.text("SET TIME ZONE 'UTC'"))
    connection.commit()


def _load_allowed_rejections(args: argparse.Namespace, manifest: SnapshotManifest) -> gate.AllowList | None:
    """Load and bind the reviewed allowed-rejections list BEFORE any write; None when none was supplied."""

    path, digest = args.allowed_rejections, args.allowed_rejections_sha256
    if path is None and digest is None:
        return None
    if not path or not digest:  # one flag alone, or an empty value (an unset shell variable), is a refusal
        raise CliRefusal("--allowed-rejections and --allowed-rejections-sha256 are required together; nothing written")
    mode = "apply" if args.apply else "dry_run"
    try:
        allow = gate.load_allow_list(Path(path), expected_sha256=digest)
        gate.check_binding(
            allow,
            mode=mode,
            snapshot_sha256=manifest.snapshot_sha256,
            candidate_revision=manifest.candidate_revision,
            history_cutoff=_cutoff_text(args),
            purpose=manifest.purpose,
        )
    except gate.AllowListError as exc:
        raise CliRefusal(f"allowed_rejections_refused: {exc}; nothing written") from exc
    return allow


def _census_destination_names(
    executable: Sequence[TransformSpec], dest_tables: Mapping[str, object]
) -> tuple[list[str], list[str]]:
    """Destination table keys the census counts before and after: every landed spec destination plus every table a
    mint step writes. The second list is the mint tables no metadata table answers to (the census then cannot prove)."""

    names = {s.destination_table for s in executable if s.source_row_refusal is None}
    unresolved: list[str] = []
    for name in MINT_TARGET_TABLES:
        key = table_census.resolve_destination_name(name, dest_tables)
        if key is None:
            unresolved.append(name)
        else:
            names.add(key)
    return sorted(names), sorted(unresolved)


def _exception_rows(
    attributed: Sequence[table_census.AttributedException] | None,
    fallback: Sequence[object],
) -> list[dict[str, object]]:
    """The receipt's exception list. `landed` is true when the row itself reached the destination (a lost deferred
    link, or a transition on a landed row) and false when it was refused; the census needs the difference. When the
    census itself failed (`attributed` is None) the plain exceptions are listed, in the same order, without a
    destination."""

    if attributed is None:
        return [
            {
                "source_table": e.source_table,  # type: ignore[attr-defined]
                "source_key": e.source_key,  # type: ignore[attr-defined]
                "column": e.column,  # type: ignore[attr-defined]
                "reason": e.reason,  # type: ignore[attr-defined]
                "landed": e.landed,  # type: ignore[attr-defined]
                "destination_table": None,
            }
            for e in fallback
        ]
    return [
        {
            "source_table": e.source_table,
            "source_key": e.source_key,
            "column": e.column,
            "reason": e.reason,
            "landed": e.landed,
            "destination_table": e.destination_table,
        }
        for e in attributed
    ]


def cmd_execute(args: argparse.Namespace) -> int:
    manifest = _load_manifest(args)
    if os.environ.get("ERP_IMPORT_APPROVED") != "1":
        raise CliRefusal("execute requires ERP_IMPORT_APPROVED=1 (named human approval)")
    source_dsn = _take_env(args.source_url_env)
    dest_dsn = _take_env(args.dest_url_env)
    if not source_dsn or not dest_dsn:
        raise CliRefusal("execute requires source and destination DSN env vars")
    if args.apply and os.environ.get("ERP_IMPORT_APPLY_OK") != "1":
        raise CliRefusal("--apply additionally requires ERP_IMPORT_APPLY_OK=1")
    # Validated and normalised ONCE, before any write (review N-1): the later census and gate reuse this value, so no
    # refusal can follow the commit and lose the receipt.
    run_cutoff = _cutoff_text(args)
    allow_list = _load_allowed_rejections(args, manifest)
    # hide_parameters: an uncaught database error must never print row values into the run's output file.
    source_engine = sa.create_engine(source_dsn, hide_parameters=True)
    # NullPool: the importer's session-level advisory lock dies with the connection, never lingering in a pool.
    dest_engine = sa.create_engine(dest_dsn, poolclass=NullPool, hide_parameters=True)
    present, source_columns, resolution, source_schemas = _resolve_sources(source_engine, _ALL_PAIRINGS)
    dest_tables = _destination_tables()
    specs, generated = build_specs(present, source_columns, dest_tables)
    run_constants: dict[str, object] = _execute_run_constants(args, manifest)
    supplied = tuple(
        s
        for s in specs
        if s.source_row_refusal is not None or (s.executable and set(s.run_supplied) <= set(run_constants))
    )
    kept, parent_blocked = partition_parent_blocked(specs, supplied, dest_tables)
    executable = order_specs(kept, dest_tables)
    unsupplied = [s.destination_table for s in specs if s.executable and not set(s.run_supplied) <= set(run_constants)]
    non_executable = [s.destination_table for s in specs if s.source_row_refusal is None and not s.executable]
    history_cutoff, cutoff_section = _history_cutoff(args, executable, source_engine, source_schemas)
    # Legacy VOID journals land through the owner's governed void; the approver is the
    # migration actor. Refuse before ANY write when it is missing (dry-run reports it).
    void_journals = _legacy_void_journal_count(source_engine, source_schemas, specs, history_cutoff)
    actor_missing = _void_governance(manifest) is None
    if args.apply and void_journals is None:
        raise CliRefusal(f"{LEGACY_VOID_COUNT_REFUSAL}: the legacy VOID journal count query failed; nothing written")
    if args.apply and void_journals and actor_missing:
        raise CliRefusal(
            f"{LEGACY_VOID_ACTOR_REFUSAL}: {void_journals} legacy VOID journals need ERP_ENROLMENT_ACTOR_ID "
            "(the migration actor, approver of the governed void); nothing written"
        )
    mint_context = _mint_context(args, run_constants) if args.mint else None
    post_mints: tuple[MintResult, ...] = ()
    needs_transforms = bool(required_maps(executable) & TRANSFORM_MAP_NAMES)
    # Chart-first: when this run lands the chart itself, the destination chart is empty before the first write, so
    # the fallback is judged on the projection of the legacy chart (same rules) and again once the chart has landed.
    executable_destinations = {s.destination_table for s in executable if s.source_row_refusal is None}
    try:
        transform_params = TransformParams.from_mapping(
            _json_arg(args.import_params_json, "--import-params-json"), run_constants.get("tenant_id")
        )
    except TransformParamsError as exc:
        raise CliRefusal(f"{exc.code}: {PARAMS_HINT}; nothing written") from exc
    # connect(), not begin(): --apply commits per spec, and a commit
    # inside a begin() context closes it ('Can't operate on closed
    # transaction inside context manager'). Boundaries are explicit:
    # per-spec commits in run_import, final commit below on apply,
    # rollback on dry-run.
    with source_engine.connect() as source_conn, dest_engine.connect() as dest_conn:
        _set_search_path(source_conn, source_schemas)
        _set_destination_utc(dest_conn)
        # Census: count every snapshot table on its own before the first row is read.
        snapshot = table_census.snapshot_counts(source_conn)
        # Review M-1: the superseded party tables are rebuilt from public.people; party rows with no person are counted.
        superseded_orphans = table_census.superseded_orphans(source_conn, snapshot)
        # F23: lock, then refuse a non-empty destination BEFORE any write (same transaction as the pre-mints and the
        # first spec; apply commits per spec afterwards). Dry-run reports the same finding without refusing.
        destination_guard = _guard_destination(
            dest_conn, executable, dest_tables, run_constants.get("tenant_id"), enforce=bool(args.apply)
        )
        census_tenant = str(run_constants["tenant_id"]) if run_constants.get("tenant_id") else None
        census_names, unresolved_static_mints = _census_destination_names(executable, dest_tables)
        destination_before = table_census.destination_counts(dest_conn, dest_tables, census_names, census_tenant)
        enrolment = EnrolmentMaps(
            source_conn,
            dest_conn,
            mint_context=mint_context,
            transform_params=transform_params,
            project_legacy_chart=needs_transforms and CHART_TABLES <= executable_destinations,
            dry_run=not args.apply,
            transform_binding={
                "snapshot_sha256": manifest.snapshot_sha256,
                "candidate_revision": manifest.candidate_revision,
                **({"history_cutoff": history_cutoff.isoformat()} if history_cutoff is not None else {}),
            },
        )
        if needs_transforms:
            # Refuse BEFORE any write: the Finance-named fallback expense account is a required declared input,
            # and the snapshot-wide transform build is read-only (apply commits per spec).
            try:
                enrolment.transforms()
            except TransformParamsError as exc:
                raise CliRefusal(f"{exc.code}: {PARAMS_HINT}; nothing written") from exc
        if mint_context is not None:
            for step in EXECUTE_PRE_MINTS:  # kernel_tenants: FK parent of every tenant-scoped row
                enrolment.mint(step)
        if not args.apply and enrolment.projects_legacy_chart:
            # Dry run lands nothing, so rehearse the chart for real inside a savepoint and judge the fallback on it.
            enrolment.record_trial(
                _trial_land_chart(source_conn, dest_conn, executable, run_constants, history_cutoff, transform_params)
            )
        try:
            result = run_import(
                source_conn,
                dest_conn,
                executable,
                enrolment=enrolment,
                run_constants=run_constants,
                dry_run=not args.apply,
                commit_per_spec=bool(args.apply),
                history_cutoff=history_cutoff,
            )
        except TransformParamsError as exc:
            # Raised by the post-chart re-validation (or any lazy transform build) mid-run: a named refusal, never
            # a traceback. Specs before the first transform consumer have already run (committed on --apply).
            ran = _specs_before_transform_consumer(executable)
            committed = [*(EXECUTE_PRE_MINTS if mint_context is not None else ()), *ran]
            where = (
                f"already committed: {', '.join(committed) or 'none'}; "
                "partly populated destination: start a new run from F0"
                if args.apply
                else "dry run, rolled back; nothing written"
            )
            raise CliRefusal(f"{exc.code}: {PARAMS_HINT}; {where}") from exc
        except UniqueWinnerRefused as exc:
            # Raised by run_import's pre-flight, before any spec ran: nothing was written.
            raise CliRefusal(f"unique_winner_rank_refused: {exc}") from exc
        except SoftParentUnavailable as exc:
            # No database foreign key backs a soft parent, so an unreadable parent table stops the run (fail closed).
            where = (
                "earlier specs may already be committed; partly populated destination: start a new run from F0"
                if args.apply
                else "dry run, rolled back; nothing written"
            )
            raise CliRefusal(f"soft_parent_unreadable: {exc}; {where}") from exc
        tax_account_classes = enrolment.tax_account_classes()
        # T-ACCOUNT-NONPOSTING evidence: only when this run lands the accounts spec. Counts and codes only.
        account_posting_section = (
            account_posting_receipt(read_account_posting(source_conn))
            if "mod_accounting.accounts" in executable_destinations
            else None
        )
        if mint_context is not None:
            # Non-map-feeding mints run after the specs so every parent
            # row they reference is imported (same caller transaction;
            # dry-run rollback below covers them).
            post_mints = tuple(enrolment.mint(step) for step in EXECUTE_POST_MINTS)
        # Importer fix 7: the affected stock histories (read from the source while it is still open).
        stock_section = _stock_history_receipt(
            enrolment, source_conn, Path(args.receipt), lines_made=_stock_lines_made(post_mints)
        )
        # Census CHECK 2: the destination counted again after every spec and mint, before the lifecycle transitions
        # (which update statuses of rows already counted).
        try:
            destination_after = table_census.destination_counts(dest_conn, dest_tables, census_names, census_tenant)
        except Exception:
            destination_after = None  # the census then cannot prove
        # Landed-value check (plan F-1): a landed word the owning module cannot read keeps the census unproven.
        try:
            landed_values: dict[str, object] | None = check_landed_values(dest_conn, dest_tables, census_tenant)
        except Exception:
            landed_values = None  # not taken: the census then cannot prove
        # Asset register reconciliation (review R-4): over what THIS run landed, with its totals checked against the
        # receipt's own. An apply only: a dry run writes no assets, so its section says it was skipped.
        try:
            asset_reconciliation = asset_register.receipt_section(
                source_conn, dest_conn, result.reports, census_tenant, dry_run=not args.apply
            )
        except Exception as exc:  # a reconciliation that raises is named, never a lost receipt after the commit
            asset_reconciliation = {
                "ran": False,
                "balanced": False,
                "reason": "reconciliation_raised",
                "error": type(exc).__name__,
            }
        # Lifecycle staging: fiscal periods / journals / payables
        # documents were inserted at their module-mandated initial
        # status; walk them to legacy final states now that every
        # child row (lines, posted ledger) has landed.
        transitions = run_transitions(
            source_conn,
            dest_conn,
            tuple(s for s in executable if s.source_row_refusal is None),
            dry_run=not args.apply,
            commit=bool(args.apply),
            void_governance=_void_governance(manifest),
            history_cutoff=history_cutoff,
        )
        # After the status walk, before the commit: the check reads what this run left in a payable state.
        paid_claims_payable = _paid_claims_payable(source_conn, dest_conn, executable, census_tenant)
        walk_incomplete = _walk_incomplete(transitions)
        if args.apply:
            dest_conn.commit()  # post-mints; specs committed per spec
        else:
            dest_conn.rollback()
    transition_exceptions = [e for outcome in transitions for e in outcome.exceptions]
    transforms_section, transforms_incomplete = _transforms_receipt(enrolment, Path(args.receipt))
    # A register that does not reconcile (a wrong holder, an extra row, a value row, totals that differ from the
    # receipt) keeps the run incomplete and unaccepted.
    # (a dry run writes no assets: its section says it was skipped, `balanced: null`, and never blocks; an apply
    # blocks unless the section says `balanced: true`)
    asset_reconciliation_failed = asset_reconciliation is not None and (
        asset_reconciliation["balanced"] is False or (bool(args.apply) and asset_reconciliation["balanced"] is not True)
    )
    # Written after the apply commit: a failure here must not lose the receipt; it marks the run incomplete instead.
    cutoff_side_error: str | None = None
    try:
        cutoff_side_sha = _history_cutoff_side_file(result.reports, Path(args.receipt))
    except OSError as exc:
        cutoff_side_sha, cutoff_side_error = None, type(exc).__name__
    sub_origin = _sub_origin_receipt(source_engine, source_schemas, result.reports, Path(args.receipt))
    complete = (
        result.complete
        # Every source-backed spec in this batch must run. Generated/command
        # destinations are a separate stage, not members of `specs`.
        and not non_executable
        and not unsupplied
        and not parent_blocked
        and not transition_exceptions
        and not sub_origin["incomplete"]
        and not transforms_incomplete
        and not asset_reconciliation_failed
        and cutoff_side_error is None
        and not _stock_section_blocks(stock_section)
        and not resolution.get("refusal_sources_incomplete")
        and not destination_guard.not_empty
    )
    # DR11 option A: ledger-scoped completeness, next to (never instead of) ``complete``.
    proven_no_posted_lines = _journals_without_legacy_posted_lines(
        source_engine, source_schemas, specs, allowlisted_journal_keys(transitions)
    )
    checks = ledger_checks(
        dry_run=not args.apply,
        history_cutoff=history_cutoff,
        reports=result.reports,
        non_executable=non_executable,
        unsupplied=unsupplied,
        parent_blocked=[s.destination_table for s in parent_blocked],
        transition_outcomes=transitions,
        proven_no_posted_lines=proven_no_posted_lines,
        cutoff_side_error=cutoff_side_error,
        cutoff_sections=cutoff_section,
        cutoff_side_sha=cutoff_side_sha,
        itemised_file_written=itemised_written(transforms_section),
        refusal_sources_incomplete=bool(resolution.get("refusal_sources_incomplete")),
        destination_not_empty=bool(destination_guard.not_empty),
    )
    ledger_ok: bool = ledger_complete(checks)
    _refusing, allowlisted = ledger_transition_exceptions_remaining(transitions, proven_no_posted_lines)
    # Per-table census, then the allowed-rejections gate over the same attributed exceptions (design section 5).
    # The apply is already committed here, so nothing in this block may lose the receipt: any failure is named in the
    # receipt (`census_error`), the census is unproven and `accepted` is false.
    run_mode = "apply" if args.apply else "dry_run"
    attributed: tuple[table_census.AttributedException, ...] | None = None
    census_error: str | None = None
    try:
        attributed = table_census.attribute_exceptions(result.reports, transitions)
        minted, unresolved_dynamic_mints = table_census.mint_tables((*result.mints, *post_mints), dest_tables)
        census_section = table_census.build_table_census(
            apply=bool(args.apply),
            snapshot=snapshot,
            reports=result.reports,
            skipped=table_census.classify_skipped(specs, executable, parent_blocked),
            generated_destinations=[p.destination for p in generated],
            ambiguous_sources=[a.rpartition(".")[2] for a in resolution.get("ambiguous", ())],
            destination_before=destination_before,
            destination_after=destination_after,
            minted=minted,
            unresolved_mint_tables=[*unresolved_static_mints, *unresolved_dynamic_mints],
            missing_sources=resolution.get("missing", ()),
            mint_steps=table_census.mint_step_summary((*result.mints, *post_mints)),
            assumptions=[
                *table_census.collect_assumptions(enrolment.assumptions(), (*result.mints, *post_mints), snapshot),
                *table_census.landed_assumptions(landed_values, snapshot),
            ],
            superseded_orphans=superseded_orphans,
            landed_values=landed_values,
            stock_history_blocks=(enrolment.stock_plan().blocking_histories if enrolment.stock_plan() else 0),
            stock_history_unsettled=_stock_unsettled(enrolment.stock_plan(), manifest.purpose),
            stock_balances_not_rebuilt=_stock_balances_not_rebuilt(enrolment.stock_plan(), manifest.purpose),
            paid_claims_payable=paid_claims_payable,
            walk_incomplete=walk_incomplete,
        )
        gate_families = gate.collect_families(attributed, census_section)
        gate_section = gate.evaluate(
            allow_list,
            gate_families,
            census_section,
            mode=run_mode,
            snapshot_sha256=manifest.snapshot_sha256,
            candidate_revision=manifest.candidate_revision,
            history_cutoff=run_cutoff,
            purpose=manifest.purpose,
        )
        candidate_error: str | None = None
        candidate_sha: str | None = None
        try:
            candidate_sha = write_private_json(
                Path(args.receipt).with_name(Path(args.receipt).name + ".allowed-rejections.candidate.json"),
                gate.candidate_list(
                    gate_families,
                    mode=run_mode,
                    snapshot_sha256=manifest.snapshot_sha256,
                    candidate_revision=manifest.candidate_revision,
                    history_cutoff=run_cutoff,
                    census=census_section,
                    purpose=manifest.purpose,
                ),
            )
        except OSError as exc:
            candidate_error = type(exc).__name__
        gate_section["candidate_list_sha256"] = candidate_sha
        gate_section["candidate_list_error"] = candidate_error
    except Exception as exc:
        census_error = type(exc).__name__
        attributed = None
        census_section = {
            "version": table_census.CENSUS_VERSION,
            "mode": run_mode,
            "proven": False,
            "error": census_error,
        }
        gate_section = {
            "supplied": allow_list is not None,
            "list_sha256": allow_list.file_sha256 if allow_list is not None else None,
            "mode": run_mode,
            "purpose": manifest.purpose,
            "passed": False,
            "entries_matched": 0,
            "families_actual": [],
            "violations": [{"kind": "census_or_gate_error", "error": census_error}],
            "candidate_list_sha256": None,
            "candidate_list_error": None,
        }
    source_unreadable = bool(resolution.get("refusal_sources_incomplete")) or any(
        r.source_error is not None for r in result.reports
    )
    # `accepted` needs the census proven (apply only), the reviewed list matching exactly, the ledger complete, no
    # unreadable source and a complete Sub-origin check. It is NOT implied by `complete` (real refusals make that
    # false) and it does not imply it. `complete` and `ledger_complete` keep their meaning.
    accepted = (
        bool(census_section.get("proven"))
        and bool(gate_section["passed"])
        and ledger_ok
        and not source_unreadable
        and not sub_origin["incomplete"]
        and not asset_reconciliation_failed
        and not _stock_section_blocks(stock_section)
    )
    exceptions_sha = exceptions_sha256(
        (*result.exceptions, *transition_exceptions),
        non_executable=non_executable,
        unsupplied=unsupplied,
        parent_blocked=[s.destination_table for s in parent_blocked],
    )
    payload: dict[str, object] = {
        "kind": "execute",
        "manifest": manifest.as_dict(),
        "dry_run": not args.apply,
        "destination_heads": list(result.destination_heads),
        "read": result.read,
        "written": result.written,
        "complete": complete,
        "ledger_complete": ledger_ok,
        "accepted": accepted,
        # What the run declared it was for (manifest). `accepted` does not say it was accepted for the RIGHT purpose:
        # the importer cannot know which server is production, so the packet must check this against the go (M-3).
        "purpose": manifest.purpose,
        "census_error": census_error,
        "table_census": census_section,
        "rejection_gate": gate_section,
        "ledger_checks": checks,
        "ledger_allowlisted_transition_exceptions": allowlisted,
        "exceptions_sha256": exceptions_sha,
        "exceptions": _exception_rows(attributed, (*result.exceptions, *transition_exceptions)),
        "sub_origin": sub_origin,
        "asset_register_reconciliation": asset_reconciliation,
        "legacy_quotes": legacy_quotes.receipt_section(result.reports, dry_run=not args.apply),
        "stock_history": stock_section,
        "destination_guard": destination_guard.as_dict(),
        # Top level, an ISO date or null: B-9r requires it and refuses a mismatch with the opening as-of date.
        "history_cutoff": cutoff_section.get("history_cutoff"),
        "history_cutoff_census": {
            **cutoff_section,
            "side_file_sha256": cutoff_side_sha,
            "side_file_error": cutoff_side_error,
            "censuses": [
                {
                    "destination_table": r.destination_table,
                    "source_rows": r.history_cutoff_source,
                    "excluded_on_or_before_cutoff": r.history_cutoff_excluded,
                    "excluded_keys_sha256": r.history_cutoff_excluded_sha256,
                    "excluded_by_legacy_status": dict(sorted(r.history_cutoff_excluded_by_status.items())),
                    "undated_refused": r.history_cutoff_undated,
                    "unbalanced_unit_refused_rows": r.history_cutoff_unit_refused,
                    "straddle_excluded_rows": r.history_cutoff_straddle_excluded,
                    "unbalanced_unit_refused_journals": [
                        {"journal": j, "debit": d, "credit": c} for j, d, c in r.history_cutoff_unit_refused_journals
                    ],
                    "reversal_target_before_cutoff": len(r.history_cutoff_reversal_targets),
                    "read": r.read,
                    "refused": r.refused,
                }
                for r in result.reports
                if r.history_cutoff is not None
            ],
        },
        "legacy_void_governance": {
            "void_journals": void_journals,
            "migration_actor_missing": actor_missing,
            "refusal": (
                LEGACY_VOID_COUNT_REFUSAL
                if void_journals is None
                else LEGACY_VOID_ACTOR_REFUSAL
                if void_journals and actor_missing
                else None
            ),
        },
        "specs": _spec_report(specs),
        "specs_skipped_non_executable": non_executable,
        "specs_skipped_unsupplied_run_constants": unsupplied,
        "specs_skipped_parent_not_imported": [s.destination_table for s in parent_blocked],
        "source_resolution": resolution,
        "source_row_refusals": [
            {
                "source_table": r.source_table,
                "read": r.read,
                "refused": r.refused,
                "source_error": r.source_error,
            }
            for s, r in zip(executable, result.reports, strict=True)
            if s.source_row_refusal is not None
        ],
        "enrolment_maps_built": dict(result.enrolment_maps),
        "tax_account_classes": tax_account_classes,
        # Not part of exceptions_sha256: these rows land (posting disabled). Evidence for the opening plan.
        "account_posting_normalised": account_posting_section,
        "transforms": transforms_section,
        "mints": [_mint_dict(m) for m in (*result.mints, *post_mints)],
        "transitions": [
            {
                "destination_table": outcome.destination_table,
                "transitioned": dict(outcome.transitioned),
                "stamped_approval_refs": outcome.stamped_approval_refs,
                "stamped_posted_by": outcome.stamped_posted_by,
                "recomputed_totals": outcome.recomputed_totals,
                "void_stamps_nulled": len(outcome.void_stamp_evidence),
                "void_stamp_evidence": list(outcome.void_stamp_evidence),
                "exceptions": len(outcome.exceptions),
            }
            for outcome in transitions
        ],
    }
    _write_receipt(Path(args.receipt), payload)
    if allow_list is not None and args.apply:
        # With a list on an apply the code answers `accepted` and nothing else (see the module text).
        if accepted:
            return EXIT_ACCEPTED
        if census_error is not None:
            return EXIT_NOT_ACCEPTED  # the census failed, not the list: named in the receipt's census_error
        return EXIT_GATE_FAILED if not gate_section["passed"] else EXIT_NOT_ACCEPTED
    if allow_list is not None and not gate_section["passed"]:
        return EXIT_GATE_FAILED
    return 0 if complete else 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="erp-v2-import", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, fn in (
        ("census", cmd_census),
        ("plan", cmd_plan),
        ("execute", cmd_execute),
        ("billing-plan", cmd_billing_plan),
        ("billing-preflight", cmd_billing_preflight),
    ):
        cmd = sub.add_parser(name)
        cmd.add_argument("--receipt", required=True, help="receipt JSON output path")
        cmd.set_defaults(func=fn)
        if name == "plan":
            cmd.add_argument("--dest-url-env", default="MIGRATION_DATABASE_URL", help="optional: report F23 emptiness")
        if name != "census":
            cmd.add_argument("--manifest", help="snapshot manifest JSON path")
            cmd.add_argument("--source-url-env", default="LEGACY_DATABASE_URL", help="env var holding the source DSN")
        if name in ("billing-plan", "billing-preflight"):
            cmd.add_argument("--invoices-json", required=True)
            cmd.add_argument("--allocations-json")
            cmd.add_argument("--payments-json")
            cmd.add_argument("--source-account-key", required=True)
            cmd.add_argument("--account-id", required=True, help="destination billing account UUID")
            cmd.add_argument("--precision", default="2")
        if name == "billing-preflight":
            cmd.add_argument("--expected-position-fingerprint", required=True)
            cmd.add_argument("--posting-watermark", required=True)
            cmd.add_argument("--migration-authority-ref", required=True)
            cmd.add_argument("--source-authority-ref", required=True)
            cmd.add_argument("--economic-cutoff", required=True, help="ISO datetime")
            cmd.add_argument("--recorded-cutoff", required=True, help="ISO datetime")
            cmd.add_argument("--source-schema-heads", required=True, help="comma-separated legacy schema heads")
            cmd.add_argument("--isolation", default="repeatable-read-dump")
        if name == "execute":
            cmd.add_argument(
                "--dest-url-env", default="MIGRATION_DATABASE_URL", help="env var holding the destination DSN"
            )
            cmd.add_argument("--apply", action="store_true", help="write (default dry-run)")
            cmd.add_argument(
                "--allowed-rejections",
                help="reviewed allowed-rejections list (JSON): exact counts and key digests of the row families the "
                "run may refuse (and the tables, missing sources and mint steps it leaves out), each tied to a "
                "ruling. Bound to the snapshot, revision, mode, history cutoff and excluded counts. Without it "
                "the receipt's `accepted` is false. With it on --apply the exit code is 0 accepted, 4 gate failed, "
                "5 not accepted for another reason",
            )
            cmd.add_argument(
                "--allowed-rejections-sha256",
                help="sha256 of the allowed-rejections file, as quoted in the go (required with --allowed-rejections)",
            )
            cmd.add_argument(
                "--history-cutoff",
                help="ISO date (e.g. 2025-12-31): legacy journals, lines and posted ledger lines dated on or before it "
                "are NOT imported (closed years arrive only through the B-9 opening journal). REQUIRED whenever the "
                "journal pairings run; the run refuses without it",
            )
            cmd.add_argument(
                "--mint",
                action="store_true",
                help="mint GENERATED enrolment rows (revisions, authorities, sourcing lines, "
                "leads, document types) in the same transaction",
            )
            cmd.add_argument(
                "--import-params-json",
                help='declared import params, a JSON object: {"import.fallback_expense_account": "<account uuid>"} '
                "(REQUIRED when supplier invoices are imported; the run refuses without it); optional "
                '"import.unposted_wht": "queue" (default: an unposted invoice with a WHT line is not landed, E04) '
                'or "remove" (the old D-M2 WHT removal)',
            )
            cmd.add_argument("--tax-rule-policy-json", help="legacy tax_type -> ruled module codes")
            cmd.add_argument("--tax-band-binding-json", help="legacy tax band name -> legacy tax_code")
            cmd.add_argument(
                "--minor-units",
                type=int,
                help="tenant functional-currency minor units (e.g. 2 for NGN); "
                "specs needing it are skipped when unsupplied",
            )
            cmd.add_argument("--source-owner", default="legacy-erp", help="provenance source owner")
            cmd.add_argument(
                "--source-version",
                help="provenance source version (default: manifest candidate_revision)",
            )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _stash_forbidden_env()
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except CliRefusal as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
