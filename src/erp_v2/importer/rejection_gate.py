"""The allowed-rejections gate (importer-fix design section 5.2).

Until now a structural rejection was INFO: the receipt listed it and nothing compared it with what Michael had agreed.
The gate replaces that with an exact, reviewed list. Every entry is a *family* of refused rows::

    (source table, destination table, column, stable code)       e.g. check_violation:ck_supplier_invoices_total

and is tied to a ruling. Two rules:

* ``exact``: the run's distinct row count AND the sha256 of its sorted row keys must equal the entry's, so 244 other
  rows cannot pass for the 244 that were reviewed. More, fewer or different rows all stop.
* ``all_source_rows``: for a policy refusal or a skipped spec, every source row of the table (its snapshot count) is
  refused or not imported, and the count must equal the entry's. No key digest (a skipped spec has no keys).

Anything unlisted is allowed 0. An entry without a ``ruling`` fails validation. The list is bound to the snapshot and
code revision, is quoted by its sha256 (the go must quote it), and lives in the run packet, never in the repository.
Fewer rows than listed means the data changed: the list is rebuilt and re-approved, never edited.

The importer cannot undo what an apply has committed, so a gate failure is reported in the receipt (``accepted`` false,
``rejection_gate.violations``) and in the exit code; the packet STOPs on it. The production sequence (design 5.3) runs
the same apply into a scratch database first, so the list is proven before production is written.

Rulings: per-table counts in the receipt are required before a production F2 (register v3223, 2026-12-17); the
approved list and its gate were approved with "Go: build the three PRs" (register v3250), whose description named them.

Beyond rejected rows, four more kinds of fact must be ruled before ``accepted`` can be true, each a count-only family
(rule ``all_source_rows``): a value the importer assumed where v1 holds none (``assumption:<code>``, for example the
asset condition of ruling M2), a non-empty snapshot table that no spec reads (``table_not_imported:named|unnamed``), a
declared source missing from the extract (``source_missing``), and a mint step that was refused, has blockers or
deliberately excluded Sub-origin rows (``mint_refused|mint_blocked|mint_excluded_sub_origin:<step>``). The list also
binds the history cutoff and the per-table excluded counts, so a different cutoff cannot pass unnoticed.

Scope and purpose (plan F-3, format version 2): every entry carries ``scope`` = ``rehearsal`` (a ruling that holds only
for a rehearsal, because the gap it names is closed or ruled differently before production) or ``production`` (a
permanent ruling). The list itself carries ``purpose``, and the run's snapshot manifest declares its own. They must
agree, and a ``production`` run refuses a list that holds any ``rehearsal`` entry BEFORE writing. A run whose manifest
does not declare a purpose cannot use a list at all: it fails closed.

Only counts, names and digests are ever reported. A candidate list is written for review with the rulings blank.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Final

from erp_v2.importer.census import (
    ASSUMPTION_CODE_PREFIX,
    NOT_IMPORTED_CODE_PREFIX,
    SUPERSEDED_DISPOSITION,
    SUPERSEDED_FAMILY_CODE,
    SUPERSEDED_ORPHAN_CODE,
    SUPERSEDED_ORPHAN_UNREADABLE_CODE,
    AttributedException,
)

FORMAT_VERSION: Final = 2
MODES: Final = ("apply", "dry_run")
PURPOSES: Final = ("rehearsal", "production")
# Refusals that exist only until a Starter release lets the importer land the rows (review S1): a claim v2 has no paid
# word for, a claim or requisition that needs the submit step, an order that needs an outside source. No ruling may
# hold them for production: a list that tries is refused when it is loaded.
REHEARSAL_ONLY_CODES: Final = frozenset(
    f"transform_queue:{reason}"
    for reason in (
        "claim_paid_state_unavailable",
        "claim_submit_step_needs_receipts",
        "order_outside_source_unavailable",
        "order_submit_step_unavailable",
        "requisition_submit_step_unavailable",
    )
)
SCOPES: Final = ("rehearsal", "production")
RULES: Final = ("exact", "all_source_rows")
WILDCARD_COLUMN: Final = "*"
NO_DESTINATION: Final = "-"
MAX_LIST_BYTES: Final = 8 * 1024 * 1024
MAX_FAMILIES: Final = 20000

_TOP_FIELDS: Final = {
    "version",
    "mode",
    "purpose",
    "snapshot_sha256",
    "candidate_revision",
    "history_cutoff",
    "excluded",
    "families",
}
EXCLUDED_FIELDS: Final = ("sub_origin", "history_cutoff", "straddle", "unbalanced_unit")
_RULING = re.compile(r"^register v\d+\b")
_FAMILY_FIELDS: Final = {
    "source_table",
    "destination_table",
    "column",
    "code",
    "rule",
    "count",
    "keys_sha256",
    "ruling",
    "scope",
}
_SHA = re.compile(r"^[0-9a-f]{64}$")

FamilyKey = tuple[str, str, str, str]  # source table, destination table, column, code


class AllowListError(ValueError):
    """The allowed-rejections file is unusable. Raised before any write; the message names the problem, not rows."""


@dataclass(frozen=True)
class AllowedFamily:
    source_table: str
    destination_table: str
    column: str
    code: str
    rule: str
    count: int
    keys_sha256: str | None
    ruling: str
    scope: str


@dataclass(frozen=True)
class AllowList:
    mode: str
    purpose: str
    snapshot_sha256: str
    candidate_revision: str
    history_cutoff: str | None
    excluded: Mapping[tuple[str, str], Mapping[str, int]]
    families: tuple[AllowedFamily, ...]
    file_sha256: str


def keys_digest(keys: Iterable[str]) -> str:
    """sha256 over the DISTINCT keys, sorted, each followed by a newline."""

    digest = hashlib.sha256()
    for key in sorted(set(keys)):
        digest.update(key.encode())
        digest.update(b"\n")
    return digest.hexdigest()


# --- loading and validating -----------------------------------------------------------------------------------------


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AllowListError(f"{what} must be a non-empty string")
    return value


def _parse_excluded(rows: object) -> dict[tuple[str, str], dict[str, int]]:
    if not isinstance(rows, list) or len(rows) > MAX_FAMILIES:
        raise AllowListError("excluded must be a list")
    out: dict[tuple[str, str], dict[str, int]] = {}
    for index, row in enumerate(rows):
        where = f"excluded[{index}]"
        if not isinstance(row, dict) or set(row) != {"source_table", "destination_table", *EXCLUDED_FIELDS}:
            raise AllowListError(f"{where}: fields must be source_table, destination_table and {list(EXCLUDED_FIELDS)}")
        counts = {k: row[k] for k in EXCLUDED_FIELDS}
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in counts.values()) or not any(
            counts.values()
        ):
            raise AllowListError(f"{where}: counts must be non-negative integers, at least one above 0")
        key = (_text(row["source_table"], f"{where}.source_table"), _text(row["destination_table"], where))
        if key in out:
            raise AllowListError(f"{where}: duplicate pair")
        out[key] = counts
    return out


def excluded_rows(census: Mapping[str, Any]) -> dict[tuple[str, str], dict[str, int]]:
    """Per (source, destination) pair, the census's non-zero excluded counts by kind."""

    out: dict[tuple[str, str], dict[str, int]] = {}
    for e in census.get("entries", ()):
        counts = {k: int(e.get("excluded", {}).get(k, 0)) for k in EXCLUDED_FIELDS}
        if any(counts.values()):
            out[(e["source_table"], e["destination_table"])] = counts
    return out


def parse_allow_list(raw: bytes, *, expected_sha256: str) -> AllowList:
    """Validate ``raw`` (the file's bytes) against the sha256 the go quoted, and its shape. Fail closed on anything."""

    if _SHA.match(expected_sha256 or "") is None:
        raise AllowListError("the expected sha256 must be 64 lowercase hex characters")
    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_sha256:
        raise AllowListError("the allowed-rejections file does not match the sha256 quoted for it")
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, ValueError):
        raise AllowListError("the allowed-rejections file is not valid JSON") from None
    if not isinstance(document, dict) or set(document) != _TOP_FIELDS:
        raise AllowListError(f"top-level fields must be exactly {sorted(_TOP_FIELDS)}")
    if document["version"] != FORMAT_VERSION or isinstance(document["version"], bool):
        raise AllowListError(f"unsupported list version (expected {FORMAT_VERSION})")
    if document["mode"] not in MODES:
        raise AllowListError(f"mode must be one of {list(MODES)}")
    if document["purpose"] not in PURPOSES:
        raise AllowListError(f"purpose must be one of {list(PURPOSES)}")
    snapshot = _text(document["snapshot_sha256"], "snapshot_sha256")
    revision = _text(document["candidate_revision"], "candidate_revision")
    cutoff = document["history_cutoff"]
    if cutoff is not None:
        try:
            cutoff = date.fromisoformat(_text(cutoff, "history_cutoff")).isoformat()
        except ValueError:
            raise AllowListError("history_cutoff must be null or an ISO date") from None
    excluded = _parse_excluded(document["excluded"])
    rows = document["families"]
    if not isinstance(rows, list) or len(rows) > MAX_FAMILIES:
        raise AllowListError("families must be a list")
    families: list[AllowedFamily] = []
    seen: set[FamilyKey] = set()
    for index, row in enumerate(rows):
        where = f"families[{index}]"
        if (
            not isinstance(row, dict)
            or not set(row) <= _FAMILY_FIELDS
            or not {
                "source_table",
                "destination_table",
                "column",
                "code",
                "rule",
                "count",
                "ruling",
                "scope",
            }
            <= set(row)
        ):
            raise AllowListError(f"{where}: fields must be {sorted(_FAMILY_FIELDS)} (keys_sha256 only for exact)")
        rule = row["rule"]
        if rule not in RULES:
            raise AllowListError(f"{where}: rule must be one of {list(RULES)}")
        count = row["count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise AllowListError(f"{where}: count must be an integer of at least 1")
        ruling = row["ruling"]
        if not isinstance(ruling, str) or _RULING.match(ruling.strip()) is None:
            raise AllowListError(f'{where}: every entry needs a ruling reference of the form "register v<number> ..."')
        scope = row["scope"]
        if scope not in SCOPES:
            raise AllowListError(f"{where}: scope must be one of {list(SCOPES)}")
        if scope == "rehearsal" and document["purpose"] == "production":
            raise AllowListError(f"{where}: a production list cannot hold a rehearsal-scope entry")
        if (scope == "production" or document["purpose"] == "production") and row["code"] in REHEARSAL_ONLY_CODES:
            raise AllowListError(f"{where}: {row['code']} is a temporary refusal and cannot be ruled for production")
        digest = row.get("keys_sha256")
        if rule == "exact" and (not isinstance(digest, str) or _SHA.match(digest) is None):
            raise AllowListError(f"{where}: an exact entry needs keys_sha256 (64 lowercase hex)")
        if rule == "all_source_rows" and digest is not None:
            raise AllowListError(f"{where}: an all_source_rows entry carries no keys_sha256")
        family = AllowedFamily(
            source_table=_text(row["source_table"], f"{where}.source_table"),
            destination_table=_text(row["destination_table"], f"{where}.destination_table"),
            column=_text(row["column"], f"{where}.column"),
            code=_text(row["code"], f"{where}.code"),
            rule=rule,
            count=count,
            keys_sha256=digest,
            ruling=ruling.strip(),
            scope=scope,
        )
        key = (family.source_table, family.destination_table, family.column, family.code)
        if key in seen:
            raise AllowListError(f"{where}: duplicate family")
        seen.add(key)
        families.append(family)
    by_code: dict[tuple[str, str, str], list[str]] = {}
    for f in families:
        by_code.setdefault((f.source_table, f.destination_table, f.code), []).append(f.column)
    for columns in by_code.values():
        if WILDCARD_COLUMN in columns and len(columns) > 1:
            raise AllowListError('a family listed with column "*" cannot also be listed per column')
    return AllowList(
        mode=document["mode"],
        purpose=document["purpose"],
        snapshot_sha256=snapshot,
        candidate_revision=revision,
        history_cutoff=cutoff,
        excluded=excluded,
        families=tuple(families),
        file_sha256=actual,
    )


def load_allow_list(path: Path, *, expected_sha256: str) -> AllowList:
    try:
        size = path.stat().st_size
        if not path.is_file() or size > MAX_LIST_BYTES:
            raise AllowListError("the allowed-rejections path is not a regular file within the size limit")
        raw = path.read_bytes()
    except OSError as exc:
        raise AllowListError(f"the allowed-rejections file is unreadable ({type(exc).__name__})") from None
    return parse_allow_list(raw, expected_sha256=expected_sha256)


# --- the run's actual families --------------------------------------------------------------------------------------


@dataclass
class ActualFamily:
    """One family of the run: its distinct source keys, or (a skipped spec) only a count."""

    keys: set[str]
    count_only: int | None = None

    @property
    def count(self) -> int:
        return self.count_only if self.count_only is not None else len(self.keys)


def collect_families(
    attributed: Sequence[AttributedException],
    census: Mapping[str, Any],
) -> dict[FamilyKey, ActualFamily]:
    """Group the run's exceptions by (source, destination, column, code); add a count-only family for each skipped
    spec that has source rows (so a skipped table cannot pass silently)."""

    families: dict[FamilyKey, ActualFamily] = {}
    for e in attributed:
        key = (e.source_table, e.destination_table, e.column, e.code)
        families.setdefault(key, ActualFamily(set())).keys.add(e.source_key)
    for entry in census.get("entries", ()):
        if entry.get("disposition") == "skipped" and entry.get("source_rows"):
            key = (entry["source_table"], entry["destination_table"], WILDCARD_COLUMN, entry["reason_code"])
            families[key] = ActualFamily(set(), count_only=int(entry["source_rows"]))
    # A non-empty table that no spec reads: ruled like any other family, so "out of scope" is a decision on record.
    for table in census.get("unpaired_tables", ()):
        if str(table.get("disposition", "")).startswith(NOT_IMPORTED_CODE_PREFIX) and table.get("rows"):
            key = (table["source_table"], NO_DESTINATION, WILDCARD_COLUMN, table["disposition"])
            families[key] = ActualFamily(set(), count_only=int(table["rows"]))
    # A superseded table (rebuilt from another source) is ruled like any unread table, and its orphan rows too: a
    # party row with no person behind it would otherwise vanish without a trace (review M-1).
    for table in census.get("unpaired_tables", ()):
        if table.get("disposition") != SUPERSEDED_DISPOSITION or not table.get("rows"):
            continue
        name = table["source_table"]
        families[(name, NO_DESTINATION, WILDCARD_COLUMN, SUPERSEDED_FAMILY_CODE)] = ActualFamily(
            set(), count_only=int(table["rows"])
        )
        orphans = table.get("orphans")
        if orphans is None:
            families[(name, NO_DESTINATION, WILDCARD_COLUMN, SUPERSEDED_ORPHAN_UNREADABLE_CODE)] = ActualFamily(
                set(), count_only=1
            )
        elif orphans:
            families[(name, NO_DESTINATION, WILDCARD_COLUMN, SUPERSEDED_ORPHAN_CODE)] = ActualFamily(
                set(), count_only=int(orphans)
            )
    # A value the importer chose where v1 holds none (e.g. asset condition): counted, and ruled like any other family.
    for assumed in census.get("assumptions", ()):
        if assumed.get("count"):
            key = (
                assumed["source_table"],
                assumed.get("destination_table") or NO_DESTINATION,
                WILDCARD_COLUMN,
                f"{ASSUMPTION_CODE_PREFIX}{assumed['code']}",
            )
            families[key] = ActualFamily(set(), count_only=int(assumed["count"]))
    for declared in census.get("missing_sources", ()):
        families[(declared, NO_DESTINATION, WILDCARD_COLUMN, "source_missing")] = ActualFamily(set(), count_only=1)
    for step in census.get("mint_steps", ()):
        name = step["step"]
        for code, count in (
            (f"mint_refused:{name}", 1 if step.get("refused") else 0),
            (f"mint_blocked:{name}", int(step.get("blockers", 0))),
            (f"mint_excluded_sub_origin:{name}", int(step.get("excluded_sub_origin", 0))),
        ):
            if count:
                families[(f"mint:{name}", NO_DESTINATION, WILDCARD_COLUMN, code)] = ActualFamily(
                    set(), count_only=count
                )
    return families


def _summary(key: FamilyKey, family: ActualFamily) -> dict[str, Any]:
    source, destination, column, code = key
    return {
        "source_table": source,
        "destination_table": destination,
        "column": column,
        "code": code,
        "count": family.count,
        "keys_sha256": None if family.count_only is not None else keys_digest(family.keys),
    }


def _source_rows(census: Mapping[str, Any]) -> dict[tuple[str, str], int]:
    return {
        (e["source_table"], e["destination_table"]): int(e["source_rows"])
        for e in census.get("entries", ())
        if e.get("source_rows") is not None
    }


# --- evaluating -----------------------------------------------------------------------------------------------------


def _violation(kind: str, key: FamilyKey, *, listed: int | None = None, actual: int | None = None) -> dict[str, Any]:
    source, destination, column, code = key
    return {
        "kind": kind,
        "source_table": source,
        "destination_table": destination,
        "column": column,
        "code": code,
        "listed": listed,
        "actual": actual,
    }


def evaluate(
    allow: AllowList | None,
    actual: Mapping[FamilyKey, ActualFamily],
    census: Mapping[str, Any],
    *,
    mode: str,
    snapshot_sha256: str,
    candidate_revision: str,
    history_cutoff: str | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    """Compare the run with the list. ``passed`` needs a list and no violation of any kind."""

    summary = [_summary(k, f) for k, f in sorted(actual.items())]
    if allow is None:
        return {
            "supplied": False,
            "list_sha256": None,
            "mode": mode,
            "purpose": purpose,
            "passed": False,
            "entries_matched": 0,
            "families_actual": summary,
            "violations": [{"kind": "no_list_supplied", "unlisted_families": len(actual)}],
        }
    violations: list[dict[str, Any]] = []
    bound = (
        ("binding_mode", allow.mode, mode),
        ("binding_purpose", allow.purpose, purpose),
        ("binding_snapshot_sha256", allow.snapshot_sha256, snapshot_sha256),
        ("binding_candidate_revision", allow.candidate_revision, candidate_revision),
        ("binding_history_cutoff", allow.history_cutoff, history_cutoff),
    )
    for kind, listed, run in bound:
        if listed != run:
            violations.append({"kind": kind})
    if purpose not in PURPOSES:
        violations.append({"kind": "run_purpose_undeclared"})
    # Defence in depth: check_binding already refused this before any write.
    if purpose != "rehearsal" and any(e.scope == "rehearsal" for e in allow.families):
        violations.append({"kind": "rehearsal_scope_in_non_rehearsal_run"})
    actual_excluded = excluded_rows(census)
    for pair in sorted(set(actual_excluded) | set(allow.excluded)):
        if actual_excluded.get(pair) != allow.excluded.get(pair):
            violations.append(
                {
                    "kind": "excluded_mismatch",
                    "source_table": pair[0],
                    "destination_table": pair[1],
                    "listed": sum(allow.excluded.get(pair, {}).values()),
                    "actual": sum(actual_excluded.get(pair, {}).values()),
                }
            )
    source_rows = _source_rows(census)
    remaining = dict(actual)
    matched = 0
    for entry in allow.families:
        pair = (entry.source_table, entry.destination_table)
        if entry.column == WILDCARD_COLUMN:
            columns = sorted(k for k in remaining if k[:2] == pair and k[3] == entry.code)
            keys: set[str] = set()
            counts_only = 0
            for k in columns:
                keys |= remaining[k].keys
                counts_only += remaining[k].count_only or 0
                del remaining[k]
            count = len(keys) + counts_only
            count_only = counts_only > 0
        else:
            k = (*pair, entry.column, entry.code)
            found = remaining.pop(k, None)
            keys = set(found.keys) if found is not None else set()
            count = found.count if found is not None else 0
            count_only = found is not None and found.count_only is not None
        listed_key: FamilyKey = (*pair, entry.column, entry.code)
        if count != entry.count:
            violations.append(_violation("count_mismatch", listed_key, listed=entry.count, actual=count))
            continue
        if entry.rule == "all_source_rows":
            rows = source_rows.get(pair)
            # A count-only family (skipped spec, unread table, missing source, mint step) has no keys and no source
            # entry to compare with: its count was matched against the entry above.
            if not count_only and (rows is None or rows != count):
                violations.append(_violation("not_all_source_rows", listed_key, listed=rows, actual=count))
                continue
        else:
            if count_only:
                violations.append(_violation("exact_needs_keys", listed_key, listed=entry.count, actual=count))
                continue
            if keys_digest(keys) != entry.keys_sha256:
                violations.append(_violation("digest_mismatch", listed_key, listed=entry.count, actual=count))
                continue
        matched += 1
    violations.extend(_violation("unlisted_family", k, listed=0, actual=f.count) for k, f in sorted(remaining.items()))
    return {
        "supplied": True,
        "list_sha256": allow.file_sha256,
        "mode": mode,
        "purpose": purpose,
        "passed": not violations,
        "entries_matched": matched,
        "families_actual": summary,
        "violations": violations,
    }


def candidate_list(
    actual: Mapping[FamilyKey, ActualFamily],
    *,
    mode: str,
    snapshot_sha256: str,
    candidate_revision: str,
    history_cutoff: str | None = None,
    census: Mapping[str, Any] | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    """The list this run would need, for review. Rulings and scopes are blank on purpose: it fails validation until
    someone ties every entry to a ruling and states whether it holds for a rehearsal or for production, and the
    importer never reads it back. ``purpose`` is the run's declared purpose (null when it declared none)."""

    families: list[dict[str, Any]] = []
    for key, family in sorted(actual.items()):
        source, destination, column, code = key
        entry: dict[str, Any] = {
            "source_table": source,
            "destination_table": destination,
            "column": column,
            "code": code,
            "rule": "all_source_rows" if family.count_only is not None else "exact",
            "count": family.count,
            "ruling": "",
            "scope": "",
        }
        if family.count_only is None:
            entry["keys_sha256"] = keys_digest(family.keys)
        families.append(entry)
    return {
        "version": FORMAT_VERSION,
        "mode": mode,
        "purpose": purpose,
        "snapshot_sha256": snapshot_sha256,
        "candidate_revision": candidate_revision,
        "history_cutoff": history_cutoff,
        "excluded": [
            {"source_table": src, "destination_table": dst, **counts}
            for (src, dst), counts in sorted(excluded_rows(census or {}).items())
        ],
        "families": families,
    }


def check_binding(
    allow: AllowList,
    *,
    mode: str,
    snapshot_sha256: str,
    candidate_revision: str,
    history_cutoff: str | None = None,
    purpose: str | None = None,
) -> None:
    """Refuse BEFORE any write when the list belongs to another snapshot, revision, mode or purpose, when the run
    declared no purpose, or when a production run's list holds a rehearsal-only entry."""

    if purpose not in PURPOSES:
        raise AllowListError(
            f"the run does not declare its purpose (manifest purpose must be one of {list(PURPOSES)}); "
            "a run that does not say it is a rehearsal is not allowed to use a list"
        )
    if allow.purpose != purpose:
        raise AllowListError(f"the list is for purpose {allow.purpose!r}, this run is {purpose!r}")
    if purpose == "production":
        rehearsal = sum(1 for e in allow.families if e.scope == "rehearsal")
        if rehearsal:
            raise AllowListError(
                f"a production run refuses a list with rehearsal-only entries ({rehearsal} found); nothing written"
            )
    if allow.mode != mode:
        raise AllowListError(f"the list is for mode {allow.mode!r}, this run is {mode!r}")
    if allow.snapshot_sha256 != snapshot_sha256:
        raise AllowListError("the list is bound to a different snapshot")
    if allow.candidate_revision != candidate_revision:
        raise AllowListError("the list is bound to a different candidate revision")
    if allow.history_cutoff != history_cutoff:
        raise AllowListError("the list is bound to a different history cutoff")


__all__ = [
    "EXCLUDED_FIELDS",
    "FORMAT_VERSION",
    "NO_DESTINATION",
    "PURPOSES",
    "SCOPES",
    "WILDCARD_COLUMN",
    "ActualFamily",
    "AllowList",
    "AllowListError",
    "AllowedFamily",
    "FamilyKey",
    "candidate_list",
    "check_binding",
    "collect_families",
    "evaluate",
    "excluded_rows",
    "keys_digest",
    "load_allow_list",
    "parse_allow_list",
]
