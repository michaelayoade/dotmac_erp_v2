"""F6.5 pause machinery for the AR opening apply: budget gate, committed-only evidence, progress log, reconcile.

Why this exists (no false completion): the opening apply is hours long. It must (a) stop itself when the projected
total would leave the 10 h opening-work budget, (b) never report a partition it did not commit, (c) leave durable
timing evidence a kill cannot erase, and (d) let an operator reconcile the DATABASE (the source of truth) against
that evidence before F7. Nothing here writes to billing or to the admissions table; the read helpers are SELECTs.

Projection (checkpoint-03/04):
    T = sum(logged work seconds, every run of the plan, cold starts included)
        + s x remaining_units + seal_floor + held_count x held_cost
where `s` is the median seconds per work unit of the steady NEW partitions (the first NEW partition of each run is
the cold start and is excluded). Work units are document lines + receipts (floor 1). A resume SKIPS committed
partitions after verifying them against the live Billing admissions; it never replays them. The seal floor (780 s)
and the held-admission cost are typed operator inputs (UNSUPPORTED estimates until measured on the real host).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid5

import sqlalchemy as sa

from erp_v2.importer.ar_opening_models import HOLD_TABLE, TABLE

GATE_PARTITIONS = 20  # the early-partition hold: N NEW committed partitions
REPROJECT_EVERY = 100  # NEW commits between continuous re-projections
DEFAULT_SEAL_FLOOR_SECONDS = 780.0  # the #1234 full-size seal estimate (UNSUPPORTED until read back on the host)
PROGRESS_VERSION = 1

# receipt.outcome -> process exit code. Exit 0 means `sealed` and nothing else.
EXIT_SEALED, EXIT_REFUSED, EXIT_BUDGET_HOLD, EXIT_COMMIT_UNCERTAIN = 0, 2, 4, 5
EXIT_CODES = {
    "sealed": EXIT_SEALED,
    "refused": EXIT_REFUSED,
    "budget_hold": EXIT_BUDGET_HOLD,
    "commit_uncertain": EXIT_COMMIT_UNCERTAIN,
    "seal_unverified": EXIT_COMMIT_UNCERTAIN,  # the seal committed but the DB check did not pass: reconcile, exit 5
    # Sealed with the clean set; held partitions are still to be admitted post-seal (`admit-holds`). NOT complete.
    "sealed_holds_pending": 8,
    "holds_resolved": 0,  # `admit-holds`: every sealed hold admitted post-seal and the DB check passed
    # `admit-holds` met a held account WITH ACTIVITY. Billing a17/a18 admit only a pristine account after the seal, so
    # it cannot be resolved here and F7 will not pass for it (a new billing route is requested, not built).
    "hold_unresolvable": 9,
}
UNCERTAIN_OUTCOMES = frozenset({"commit_uncertain", "seal_unverified"})
LABELS = {
    "hold_unresolvable": "HOLD CANNOT BE ADMITTED (account has activity): F7 will not pass",
    "sealed_holds_pending": "sealed, HOLDS PENDING: run admit-holds",
    "holds_resolved": "holds resolved",
    "seal_unverified": "SEALED but UNVERIFIED: run status",
    "sealed": "sealed",
    "refused": "refused",
    "budget_hold": "paused (UNSEALED)",
    "commit_uncertain": "UNCERTAIN: reconcile",
}
EXIT_EVIDENCE_DEFECT = 6  # status: the progress log names a partition the database lacks
EXIT_F7_NOT_READY = 7  # status --require-f7: the DB seal check does not pass


def window_id_for(plan_sha256: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"erp-ar-opening-window:{plan_sha256}")


# --- budget -----------------------------------------------------------------------------------------------------

MAX_BUDGET_SECONDS = 36000.0  # Michael's 10 h ruling: no flag raises it without a go-bound override approval id
# Hard floors no flag can lower (88 M-3), until each figure is MEASURED on the host: the #1234 full-size seal estimate
# and the CI upper bound of the held-admission cost.
MIN_SEAL_FLOOR_SECONDS = 780.0
MIN_HELD_COST_SECONDS = 34.0
STEADY_MIN_SAMPLES = 10  # below this the rate is the MAX observed (conservative), not the median
# Michael's ruling (F-6, 2026-12-15): setup time COUNTS toward the 10 h budget. Not a setting; both totals are still
# REPORTED so the setup share is visible.


def budget_sha256(
    *, budget_seconds: float, held_count: int, held_cost_seconds: float, seal_floor_seconds: float
) -> str:
    """The token Michael's go carries with the approved plan: apply refuses typed inputs that do not reproduce it, so
    the budget is bound to what was approved and is never a per-run choice (88 F-3)."""

    body = {
        "budget_seconds": float(budget_seconds),
        "held_count": int(held_count),
        "held_cost_seconds": float(held_cost_seconds),
        "seal_floor_seconds": float(seal_floor_seconds),
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class BudgetPolicy:
    """Typed inputs of the in-process gate. All are bound into the receipt."""

    budget_seconds: float
    held_count: int
    held_cost_seconds: float
    seal_floor_seconds: float = DEFAULT_SEAL_FLOOR_SECONDS
    gate_after: int = GATE_PARTITIONS
    reproject_every: int = REPROJECT_EVERY
    override_approval_id: str | None = None  # a go-bound id (register ref): raises the ceiling / releases a hold

    def __post_init__(self) -> None:
        for name in ("budget_seconds", "held_cost_seconds", "seal_floor_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"{name}_invalid")
        if self.budget_seconds <= 0:
            raise ValueError("budget_seconds_invalid")
        if self.seal_floor_seconds < MIN_SEAL_FLOOR_SECONDS:
            raise ValueError("seal_floor_below_hard_floor")
        if self.held_cost_seconds < MIN_HELD_COST_SECONDS:
            raise ValueError("held_cost_below_hard_floor")
        if isinstance(self.held_count, bool) or not isinstance(self.held_count, int) or self.held_count < 0:
            raise ValueError("held_count_invalid")
        if self.gate_after < 1 or self.reproject_every < 1:
            raise ValueError("gate_invalid")
        if self.budget_seconds > MAX_BUDGET_SECONDS and not (self.override_approval_id or "").strip():
            raise ValueError("budget_above_ruling_needs_override_approval")

    def sha256(self) -> str:
        return budget_sha256(
            budget_seconds=self.budget_seconds,
            held_count=self.held_count,
            held_cost_seconds=self.held_cost_seconds,
            seal_floor_seconds=self.seal_floor_seconds,
        )

    def receipt(self) -> dict:
        return {**asdict(self), "budget_sha256": self.sha256()}


@dataclass(frozen=True)
class Sample:
    run: str
    partition: str
    seconds: float
    units: int


def partition_units(manifest) -> dict[str, tuple[int, int]]:
    """Per billing account: (document lines, receipts) of the sealed manifest. The projection scales by work, so a
    manifest ordered by size does not bias it. A missing attribute counts as no work (weight floor 1 applies)."""

    out: dict[str, list[int]] = {}
    for item in getattr(manifest, "receivables", ()) or ():
        out.setdefault(str(item.partition.account_id), [0, 0])[0] += 1
    for lot in getattr(manifest, "cash_lots", ()) or ():
        out.setdefault(str(lot.partition.account_id), [0, 0])[1] += 1
    return {k: (v[0], v[1]) for k, v in out.items()}


def weight(units: tuple[int, int]) -> int:
    return max(1, int(units[0]) + int(units[1]))


def _rate(rates: list[float]) -> float:
    return statistics.median(rates) if len(rates) >= STEADY_MIN_SAMPLES else max(rates)


def project(
    samples: Iterable[Sample],
    *,
    remaining_units: int,
    policy: BudgetPolicy,
    current_run: str | None = None,
    unlogged_units: int = 0,
    setup_seconds: Iterable[float] = (),
    held_actual: int = 0,
) -> dict:
    """The F6.5 stop-rule total, in seconds, with every component named (it is written to the receipt).

    T = MEASURED (every logged NEW-commit sample of every run, counted once) + ESTIMATES for work not yet measured
    only: committed-but-unlogged partitions (bounded at the max steady rate), this run's cold start when it has not
    paid it yet, the remaining units (x s), the seal floor and H x h. Already-committed partitions are SKIPPED on a
    resume (verified against the live Billing admissions), never replayed, so there is no replay term.
    Setup (load + re-plan before the first write, 88 F-6) is reported SEPARATELY, with both budget outcomes."""

    rows = list(samples)
    measured = sum(x.seconds for x in rows)
    seen_runs: set[str] = set()
    steady: list[float] = []
    fresh: list[float] = []
    colds: list[float] = []
    for x in rows:
        rate = x.seconds / max(1, x.units)
        fresh.append(rate)
        if x.run in seen_runs:
            steady.append(rate)
        else:
            colds.append(x.seconds)
        seen_runs.add(x.run)  # the first NEW partition of each run is that run's cold start
    sample = steady or fresh  # a run too short to have a steady sample falls back to everything it has
    if not sample:
        raise ValueError("no_new_partition_timing")
    rate = _rate(sample)
    cold_pending = current_run is not None and current_run not in seen_runs
    cold_future = max(colds) if (cold_pending and colds) else 0.0
    unlogged = max(sample) * unlogged_units
    remaining = rate * remaining_units
    # The reserve is the larger of the approved H and the holds actually met (ruling L-5: holds are admitted AFTER
    # the seal, inside the 10 h), each at the held cost (an ESTIMATE until measured on the host).
    held = max(policy.held_count, held_actual) * policy.held_cost_seconds
    setup = sum(setup_seconds)
    excluding = measured + unlogged + cold_future + remaining + policy.seal_floor_seconds + held
    including = excluding + setup
    total = including  # setup counts (ruling F-6)
    return {
        "measured_seconds": measured,
        "unlogged_estimate_seconds": unlogged,
        "future_cold_start_estimate_seconds": cold_future,
        "steady_seconds_per_unit": rate,
        "steady_samples": len(sample),
        "rate_basis": "median" if len(sample) >= STEADY_MIN_SAMPLES else "max_observed",
        "remaining_units": remaining_units,
        "remaining_seconds": remaining,
        "seal_floor_seconds": policy.seal_floor_seconds,
        "held_seconds": held,
        "setup_seconds": setup,
        "total_seconds_excluding_setup": excluding,
        "total_seconds_including_setup": including,
        "total_seconds": total,
        "budget_seconds": policy.budget_seconds,
        "over_budget_excluding_setup": excluding > policy.budget_seconds,
        "over_budget_including_setup": including > policy.budget_seconds,
        "over_budget": including > policy.budget_seconds,
        # ESTIMATES, not measurements: the held cost (34 s is the CI upper bound; local 17 s; never measured on the
        # host), the seal floor (780 s, the #1234 full-size figure) and every "future"/"unlogged"/"remaining" term.
        "estimates": ["held_seconds", "seal_floor_seconds", "future_*", "unlogged_*", "remaining_seconds"],
    }


def project_holds(entries: Iterable[Mapping], *, pending: int, policy: BudgetPolicy) -> dict:
    """The 10 h total for the POST-SEAL hold admissions (ruling L-5: they count inside the budget).

    T = measured (every partition import of every run, every setup, the MEASURED seal, every hold admission already
    done) + pending x the hold rate. The hold rate is the held cost (>= 34 s, an ESTIMATE) or, when larger, the
    slowest hold admission measured so far. Setup counts (ruling F-6)."""

    rows = list(entries)
    parts = sum(float(e["duration_seconds"]) for e in rows if e.get("kind", "partition") == "partition")
    holds = [float(e["duration_seconds"]) for e in rows if e.get("kind") == "hold_admission"]
    seals = [float(e["seconds"]) for e in rows if e.get("kind") == "seal_done"]
    seal = sum(seals) if seals else policy.seal_floor_seconds  # measured when logged, else the floor
    setup = sum(setup_seconds_from(rows))
    rate = max(policy.held_cost_seconds, max(holds) if holds else 0.0)
    future = pending * rate
    total = parts + sum(holds) + seal + setup + future
    return {
        "measured_partition_seconds": parts,
        "measured_hold_admission_seconds": sum(holds),
        "seal_seconds": seal,
        "seal_basis": "measured" if seals else "floor_estimate",
        "setup_seconds": setup,
        "pending_holds": pending,
        "hold_seconds_each": rate,
        "future_hold_seconds": future,  # ESTIMATE: >= the 34 s CI upper bound until measured on the host
        "total_seconds": total,
        "budget_seconds": policy.budget_seconds,
        "over_budget": total > policy.budget_seconds,
        "estimates": ["future_hold_seconds", "seal_seconds when floor_estimate"],
    }


def decision_state(entries: Iterable[Mapping]) -> dict:
    """Fold the durable `decision` lines of a plan (ordered by their timestamp) into the restart state.

    `hold`: the latest decision is a budget_hold with no later override: a restart must refuse (88 F-2).
    `decided`: a continue decision exists since the last override (the gate has already ruled on this stretch)."""

    decisions = sorted((e for e in entries if e.get("kind") == "decision"), key=lambda e: str(e.get("ts", "")))
    hold = decided = False
    for d in decisions:
        outcome = d.get("outcome")
        if outcome == "override":
            hold, decided = False, False
        elif outcome == "budget_hold":
            hold, decided = True, True
        elif outcome == "continue":
            hold, decided = False, True
    return {"hold": hold, "decided": decided, "count": len(decisions)}


def setup_seconds_from(entries: Iterable[Mapping]) -> list[float]:
    return [float(e["seconds"]) for e in entries if e.get("kind") == "setup_done"]


# --- classify a failure at COMMIT ---------------------------------------------------------------------------------


def commit_status(exc: BaseException) -> str:
    """`rolled_back` only when the database itself reported a definite error (a SQLSTATE outside the connection,
    shutdown and system classes) before the commit completed, e.g. a deferred constraint or serialization failure.
    Anything else at the commit (a lost connection, an unclassified error) is `unknown` and must be reconciled."""

    if isinstance(exc, sa.exc.DBAPIError) and not exc.connection_invalidated:
        state = getattr(exc.orig, "sqlstate", None) or getattr(getattr(exc.orig, "diag", None), "sqlstate", None)
        if isinstance(state, str) and len(state) == 5 and state[:2] not in {"08", "53", "57", "58", "XX"}:
            return "rolled_back"
    return "unknown"


# --- durable progress log -----------------------------------------------------------------------------------------


class ProgressLog:
    """Append-only JSONL sidecar (`<receipt>.progress`, mode 0600, O_APPEND, O_EXCL: ONE sidecar per run, never
    reopened, so a reused receipt path cannot append to, or hide, an earlier run's evidence); every line is fsync'd.
    The main receipt is single-shot (O_EXCL) and is lost on a kill; this is not."""

    def __init__(self, path: Path):
        parent = path.parent.resolve(strict=True)
        if parent != Path(os.path.abspath(path.parent)):
            raise ValueError("progress_symlink_forbidden")
        self.path = path
        self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            dirfd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        except OSError:
            pass  # best effort; the line fsync below is the durable part

    def append(self, entry: Mapping) -> None:
        line = json.dumps({"v": PROGRESS_VERSION, **entry}, sort_keys=True, default=str) + "\n"
        os.write(self.fd, line.encode())
        os.fsync(self.fd)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def read_progress(paths: Iterable[Path], plan_sha256: str | None = None) -> list[dict]:
    """Every complete line of every log, in file order. A torn last line (a kill mid-write) is ignored."""

    out: list[dict] = []
    for path in paths:
        text = Path(path).read_text()
        for raw in text.split("\n"):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                continue
            if plan_sha256 is None or entry.get("plan_sha256") == plan_sha256:
                out.append(entry)
    return out


def discover_progress(directory: Path) -> list[Path]:
    """EVERY existing sidecar in the receipts directory (the run's own is created later and is never among them), so a
    hold or a decision cannot be forgotten by omitting a `--prior-progress` flag. A log moved off the host is caught
    by the missing-evidence refusal at run start (more than one committed account in no log)."""

    return sorted(Path(directory).glob("*.progress"))


def samples_from(entries: Iterable[Mapping]) -> list[Sample]:
    return [
        Sample(
            run=str(e.get("run", "")),
            partition=str(e["account_id"]),
            seconds=float(e["duration_seconds"]),
            units=int(e["units"]["lines"]) + int(e["units"]["receipts"]),
        )
        for e in entries
        if e.get("kind", "partition") == "partition"
    ]


# --- database reads (SELECT only; the caller owns the transaction and sets the tenant) -----------------------------


def set_tenant(db, tenant_id: UUID) -> None:
    db.execute(sa.text("SELECT set_config('app.current_tenant', :t, true)"), {"t": str(tenant_id)})


_ROW_SQL = (
    "SELECT billing_account_id, billing_receipt_id, command_digest, window_id, plan_sha256 FROM public.{t} "
    "WHERE tenant_id = :t AND {where}"
)


def _row(r) -> dict:
    return {
        "account": str(r[0]),
        "receipt_id": str(r[1]),
        "command_digest": str(r[2]),
        "window_id": str(r[3]),
        "plan_sha256": str(r[4]),
    }


def admission_rows(db, tenant_id: UUID, window_id: UUID, plan_sha256: str) -> dict[str, dict]:
    """The ERP admission rows of (window, plan), by billing account. The DATABASE is the source of truth."""

    rows = db.execute(
        sa.text(_ROW_SQL.format(t=TABLE, where="window_id = :w AND plan_sha256 = :p")),
        {"t": tenant_id, "w": window_id, "p": plan_sha256},
    )
    return {d["account"]: d for d in map(_row, rows)}


def persisted_admission(db, tenant_id: UUID, billing_account_id: UUID) -> dict | None:
    """The row that really exists for (tenant, account): what an `ON CONFLICT DO NOTHING` hit left in place."""

    row = db.execute(
        sa.text(_ROW_SQL.format(t=TABLE, where="billing_account_id = :a")),
        {"t": tenant_id, "a": billing_account_id},
    ).first()
    return None if row is None else _row(row)


# C5: the held-balance evidence row (e2_0041), one per held account Billing admitted after the seal. SELECT only here;
# the row is written by `admit-holds` in Billing's own admission transaction.
HOLD_EVIDENCE_COLUMNS = (
    "billing_account_id",
    "billing_receipt_id",
    "posting_group_id",
    "window_id",
    "plan_sha256",
    "census_sha256",
    "snapshot_sha256",
    "manifest_fingerprint",
    "plan_command_digest",
    "command_digest",
    "disposition_digest",
    "source_account_key",
    "currency",
    "receivable_minor",
    "credit_minor",
)
_HOLD_SQL = "SELECT " + ", ".join(HOLD_EVIDENCE_COLUMNS) + " FROM public.{t} WHERE tenant_id = :t AND {where}"  # noqa: S608


def _hold_row(r) -> dict:
    out = {name: r[i] for i, name in enumerate(HOLD_EVIDENCE_COLUMNS)}
    for name in ("billing_account_id", "billing_receipt_id", "posting_group_id", "window_id"):
        out[name] = str(out[name])
    for name in HOLD_EVIDENCE_COLUMNS[4:11]:
        out[name] = str(out[name])
    out["receivable_minor"] = int(out["receivable_minor"])
    out["credit_minor"] = int(out["credit_minor"])
    return out


def held_evidence_rows(db, tenant_id: UUID, window_id: UUID) -> dict[str, dict]:
    """The held-balance evidence rows of (tenant, window), by billing account. The DATABASE is the source of truth."""

    rows = db.execute(sa.text(_HOLD_SQL.format(t=HOLD_TABLE, where="window_id = :w")), {"t": tenant_id, "w": window_id})
    return {d["billing_account_id"]: d for d in map(_hold_row, rows)}


def persisted_hold_evidence(db, tenant_id: UUID, billing_account_id: UUID) -> dict | None:
    """The row that really exists for (tenant, account): what an `ON CONFLICT DO NOTHING` hit left in place."""

    row = db.execute(
        sa.text(_HOLD_SQL.format(t=HOLD_TABLE, where="billing_account_id = :a")),
        {"t": tenant_id, "a": billing_account_id},
    ).first()
    return None if row is None else _hold_row(row)


_V6_SQL = (
    "SELECT fact_id, billing_account_id, effect_kind, reason, first_seen_at FROM public.{t} "
    "WHERE tenant_id = :t AND disposition = :d AND fact_version = 6 ORDER BY first_seen_at, fact_id"
)


_HOLD_INSERT_SQL = (
    "INSERT INTO public.{t} (id, tenant_id, applied_by, {cols}) VALUES (:id, :t, :by, {vals}) "
    "ON CONFLICT (tenant_id, billing_account_id) DO NOTHING"
)


def insert_hold_evidence(db, *, tenant_id: UUID, evidence: Mapping[str, object], applied_by: str) -> dict | None:
    """C5: INSERT the held-evidence row (operator session, inside Billing's hold-admission transaction); returns the
    row really persisted for the account. `ON CONFLICT DO NOTHING` also swallows a CONFLICTING row, so the caller
    compares the returned row with `evidence` and refuses on any difference (an exact replay passes, no second row)."""

    uuid_columns = {"billing_account_id", "billing_receipt_id", "posting_group_id", "window_id"}
    columns = HOLD_EVIDENCE_COLUMNS
    sql = _HOLD_INSERT_SQL.format(t=HOLD_TABLE, cols=", ".join(columns), vals=", ".join(f":{c}" for c in columns))
    db.execute(
        sa.text(sql),
        {
            "id": uuid5(NAMESPACE_URL, f"erp-ar-opening-hold-admission:{evidence['billing_receipt_id']}"),
            "t": tenant_id,
            "by": applied_by,
            **{c: (UUID(str(evidence[c])) if c in uuid_columns else evidence[c]) for c in columns},
        },
    )
    return persisted_hold_evidence(db, tenant_id, UUID(str(evidence["billing_account_id"])))


def refused_v6_rows(db, tenant_id: UUID) -> list[dict]:
    """C4: every REFUSED V6 mapper row, as ids and codes only (never amounts or party data). Read only: nothing here
    updates, deletes or re-dispositions them (the e2_0031 trigger refuses that for any role)."""

    from erp_v2.billing_gl.models import POSTINGS_TABLE, REFUSED

    rows = db.execute(sa.text(_V6_SQL.format(t=POSTINGS_TABLE)), {"t": tenant_id, "d": REFUSED})
    return [
        {
            "fact_id": str(r[0]),
            "billing_account_id": str(r[1]),
            "effect_kind": r[2],
            "reason": r[3],
            "first_seen_at": None if r[4] is None else r[4].isoformat(),
        }
        for r in rows
    ]


def admitted_accounts(db, tenant_id: UUID, window_id: UUID, plan_sha256: str) -> set[str]:
    return set(admission_rows(db, tenant_id, window_id, plan_sha256))


def count_admissions(db, tenant_id: UUID, window_id: UUID, plan_sha256: str) -> int:
    return len(admission_rows(db, tenant_id, window_id, plan_sha256))


def verify_committed(erp_rows: Mapping[str, dict], live, *, scope, window_id: UUID, plan_sha256: str) -> list[str]:
    """Before any skip (88 F-7(3)): each committed ERP admission must be matched by the LIVE Billing admission with
    the same receipt, the ERP idempotency key as `request_identity` and the stored ERP command digest as
    `request_digest`, in this scope and window. Any mismatch, and any live admission without an ERP row, is a
    refusal, never a skip."""

    problems: list[str] = []
    by_account = {str(a.billing_account_id): a for a in live}
    if len(by_account) != len(list(live)):
        problems.append("billing_admission_duplicate_account")
    prefix = f"erp-ar-opening:{plan_sha256[:16]}:"
    for account, row in erp_rows.items():
        item = by_account.get(account)
        if item is None:
            problems.append("erp_admission_without_billing_admission")
            continue
        if item.scope != scope or str(item.window_id) != str(window_id):
            problems.append("billing_admission_in_wrong_scope_or_window")
        if str(item.receipt_id) != row["receipt_id"]:
            problems.append("receipt_differs")
        if item.request_identity != prefix + account:
            problems.append("request_identity_differs")
        if item.request_digest != row["command_digest"]:
            problems.append("request_digest_differs")
    if set(by_account) - set(erp_rows):
        problems.append("billing_admission_without_erp_admission")
    return sorted(set(problems))


def hold_state(db, *, scope) -> dict:
    """The sealed hold list and the post-seal hold admissions, read from Billing (a17 separate queries). Post-seal
    admissions are a DIFFERENT population from the originals: they are never in `get_opening_window_admissions`."""

    from dotmac_billing.opening_window_queries import get_opening_hold_admissions, get_opening_hold_list

    listed = {str(a) for a in get_opening_hold_list(db, scope=scope)}
    admissions = list(get_opening_hold_admissions(db, scope=scope))
    admitted = {str(a.billing_account_id) for a in admissions}
    return {"listed": listed, "admitted": admitted, "admissions": admissions}


_DISPOSITION_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def hold_request_identities(db, receipt_ids) -> dict[str, str]:
    """The idempotency key (`request_identity`) each hold admission's import receipt was written under. Billing's
    hold audit record does not carry it, so it is read from the receipt table the audit row points at."""

    ids = [UUID(str(r)) for r in receipt_ids]
    if not ids:
        return {}
    rows = db.execute(
        sa.text("SELECT id, request_identity FROM mod_billing.opening_import_receipts WHERE id = ANY(:ids)"),
        {"ids": ids},
    )
    return {str(r[0]): str(r[1]) for r in rows}


MEMO_VARIANCE_BASES = frozenset({"document_residual", "stored_balance", "rebuild"})  # Billing a18 memo bases: no V6


def variance_emits_v6(variance) -> bool:
    """FQ3 (Michael, 16 Dec), fail closed. A batch-level variance (no partition) emits no V6 fact (a18: V6 needs
    scope_level `partition`). At partition level only the named memo bases (`document_residual`, `stored_balance`,
    `rebuild`) emit nothing; `ledger_lane` AND ANY UNKNOWN basis are treated as emitting, so they block. Decided from
    the variance's own basis and partition, never from a stored `kind`."""

    if variance.get("partition") is None:
        return False
    return variance.get("basis") not in MEMO_VARIANCE_BASES


def f7_problems(
    db,
    *,
    scope,
    plan_sha256: str,
    plan_accounts: Iterable[str],
    manifest_fingerprint: str | None = None,
    receipt_seal_digest: str | None = None,
    plan_variances: Sequence,
    plan_command_digests: Mapping[str, str],
) -> list[str]:
    """The F7 entry check: DATABASE evidence only, never an exit code, the receipt or the local log. Empty = ready.

    ORIGINALS = plan partitions minus the sealed hold list: one-to-one between the plan, the ERP admissions and the
    LIVE Billing admissions (`get_opening_window_admissions`); the population digest is RECOMPUTED from those live
    rows and compared with the verified seal. Omissions, substitutions, extras, a wrong scope or window each refuse.
    HELD partitions (ruling L-5) are a separate population: each sealed-hold account must be admitted through
    Billing's post-seal hold admission (`get_opening_hold_admissions`) and is never counted as an original. F7 waits:
    `held_unresolved:<n>` until every held item is resolved.

    C3 additions (DB and the sha-bound plan only; no new Billing read): `opening_variances_blocking:<n>` from the
    plan's V6-emitting variances (memo and batch ones are exceptions-register items and never block; FQ3).
    `plan_variances` and `plan_command_digests` are REQUIRED keyword-only: a caller that omits them fails, never
    skips. Also `refused_v6_present:<n>` from the mapper table (REFUSED, version 6; never touched), and
    held evidence (C5): `held_evidence_missing:<n>` for a Billing hold admission with no ERP evidence row,
    `held_evidence_differs` when a row disagrees with the plan, with Billing's hold admission (account, receipt,
    window, disposition digest) or sits on an account that is not an admitted hold. `holds_resolved`
    is impossible while any of these holds."""

    from dotmac_billing import (
        get_opening_window,
        get_opening_window_admissions,
        get_opening_window_seal,
        opening_admission_population_digest,
    )

    window_id = window_id_for(plan_sha256)
    window = get_opening_window(db, scope=scope)
    if window is None or window.window_id != window_id:
        return ["window_missing_or_other_plan"]
    problems: list[str] = []
    if manifest_fingerprint is not None and window.manifest_fingerprint != manifest_fingerprint:
        problems.append("window_manifest_differs_from_plan")
    seal = get_opening_window_seal(db, scope=scope)  # verified on read by billing (its stored command)
    if seal is None:
        problems.append("window_unsealed")
    plan_set = {str(a) for a in plan_accounts}
    held = hold_state(db, scope=scope)
    listed = held["listed"]
    if listed - plan_set:
        problems.append("hold_list_outside_plan")
    originals = plan_set - listed
    erp = admission_rows(db, scope.tenant_id, window_id, plan_sha256)
    live = get_opening_window_admissions(db, scope=scope)
    foreign = [a for a in live if a.scope != scope or a.window_id != window_id]
    if foreign:
        problems.append("billing_admission_in_wrong_scope_or_window")
    by_account = {str(a.billing_account_id): a for a in live}
    if len(by_account) != len(live):
        problems.append("billing_admission_duplicate_account")
    for label, left, right in (
        ("plan_vs_erp", originals, set(erp)),
        ("erp_vs_billing", set(erp), set(by_account)),
    ):
        if left != right:
            problems.append(f"{label}_not_one_to_one:missing={len(left - right)}:extra={len(right - left)}")
    key_prefix = f"erp-ar-opening:{plan_sha256[:16]}:"
    for account, row in erp.items():
        live_row = by_account.get(account)
        if live_row is None:
            continue
        if str(live_row.receipt_id) != row["receipt_id"]:
            problems.append("receipt_substituted")
        if live_row.request_identity != key_prefix + account:
            problems.append("request_identity_differs")
        if live_row.request_digest != row["command_digest"]:
            problems.append("request_digest_differs")
    if seal is not None:
        if seal.population_count != len(live):
            problems.append("seal_population_count_differs_from_live_admissions")
        if opening_admission_population_digest(live) != seal.population_digest:
            problems.append("seal_population_digest_differs_from_live_admissions")
        if receipt_seal_digest and seal.population_digest != receipt_seal_digest:
            problems.append("receipt_seal_digest_differs")
        if {str(a) for a in seal.command.held_account_ids} != listed:
            problems.append("hold_list_differs_from_seal")
    if held["admitted"] - listed:
        problems.append("hold_admission_not_on_hold_list")
    if any(a.window_id != window_id for a in held["admissions"]):
        problems.append("hold_admission_in_wrong_window")
    # Each post-seal admission must be THIS plan's hold admission: its import receipt was written under the ERP hold key
    # for (plan, account), and it carries a well-formed reviewed disposition digest.
    identities = hold_request_identities(db, [a.receipt_id for a in held["admissions"]])
    for a in held["admissions"]:
        wanted = f"erp-ar-opening-hold:{plan_sha256[:16]}:{a.billing_account_id}"
        if identities.get(str(a.receipt_id)) != wanted:
            problems.append("hold_request_identity_differs")
        if _DISPOSITION_DIGEST.fullmatch(str(a.disposition.disposition_digest)) is None:
            problems.append("hold_disposition_digest_invalid")
    unresolved = listed - held["admitted"]
    if unresolved:
        problems.append(f"held_unresolved:{len(unresolved)}")
    # FQ3: only a variance that emits a V6 fact blocks F7; memo and batch ones are exceptions-register items.
    blocking = [v for v in plan_variances if variance_emits_v6(v)]
    if blocking:
        problems.append(f"opening_variances_blocking:{len(blocking)}")
    refused_v6 = refused_v6_rows(db, scope.tenant_id)
    if refused_v6:
        problems.append(f"refused_v6_present:{len(refused_v6)}")
    evidence = held_evidence_rows(db, scope.tenant_id, window_id)
    missing = held["admitted"] - set(evidence)
    if missing:
        problems.append(f"held_evidence_missing:{len(missing)}")
    if _held_evidence_differs(
        evidence,
        {str(a.billing_account_id): a for a in held["admissions"]},
        listed=listed,
        originals=set(erp),
        window_id=window_id,
        plan_sha256=plan_sha256,
        manifest_fingerprint=manifest_fingerprint,
        plan_command_digests=plan_command_digests,
    ):
        problems.append("held_evidence_differs")
    return sorted(set(problems))


def _held_evidence_differs(
    evidence: Mapping[str, dict],
    admissions: Mapping[str, object],
    *,
    listed: set[str],
    originals: set[str],
    window_id: UUID,
    plan_sha256: str,
    manifest_fingerprint: str | None,
    plan_command_digests: Mapping[str, str],
) -> bool:
    """True when any evidence row is not exactly this plan's, this window's and Billing's own hold admission."""

    for account, row in evidence.items():
        admission = admissions.get(account)
        if admission is None or account not in listed or account in originals:
            return True  # evidence for an account that is not an admitted hold, or one that is also an original
        if row["window_id"] != str(window_id) or row["plan_sha256"] != plan_sha256:
            return True
        if manifest_fingerprint is not None and row["manifest_fingerprint"] != manifest_fingerprint:
            return True
        if row["billing_receipt_id"] != str(admission.receipt_id) or str(admission.window_id) != str(window_id):
            return True
        if row["disposition_digest"] != str(admission.disposition.disposition_digest):
            return True
        if plan_command_digests.get(account) != row["plan_command_digest"]:
            return True
        # Required on Billing a18 (`OpeningHoldAdmissionV1.import_command_digest`): read directly, so a pin that drops
        # it fails loudly (AttributeError) instead of silently skipping the comparison.
        if str(admission.import_command_digest) != row["command_digest"]:
            return True
    return False


def reconcile(
    db,
    *,
    scope,
    plan_sha256: str,
    plan_accounts: Iterable[str],
    log_entries: list[dict],
    manifest_fingerprint: str | None = None,
    receipt_seal_digest: str | None = None,
    plan_variances: Sequence,
    plan_command_digests: Mapping[str, str],
) -> dict:
    """Read-only: the DB admissions for (window, plan) against the union of the progress logs, plus the F7 check."""

    window_id = window_id_for(plan_sha256)
    in_db = admitted_accounts(db, scope.tenant_id, window_id, plan_sha256)
    in_log = {str(e["account_id"]) for e in log_entries if e.get("kind", "partition") == "partition"}  # originals
    problems = f7_problems(
        db,
        scope=scope,
        plan_sha256=plan_sha256,
        plan_accounts=plan_accounts,
        manifest_fingerprint=manifest_fingerprint,
        receipt_seal_digest=receipt_seal_digest,
        plan_variances=plan_variances,
        plan_command_digests=plan_command_digests,
    )
    state = decision_state(log_entries)
    holds = hold_state(db, scope=scope)
    return {
        "window_id": str(window_id),
        "held_listed": len(holds["listed"]),
        "hold_admissions": len(holds["admitted"]),  # post-seal admissions: NEVER counted as originals
        "held_unresolved": len(holds["listed"] - holds["admitted"]),
        "db_admissions": len(in_db),  # ORIGINALS only; post-seal hold admissions are counted separately below
        "log_entries": len(in_log),
        # committed but not logged (killed between COMMIT and the log write): at most ONE is tolerated at run start
        "db_not_in_log": sorted(in_db - in_log),
        # impossible by construction (the log is written after COMMIT): an evidence defect, STOP and escalate
        "log_not_in_db": sorted(in_log - in_db),
        "evidence_defect": bool(in_log - in_db),
        "budget_hold_recorded": state["hold"],
        "f7_ready": not problems,
        "f7_problems": problems,
    }
