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

Only counts, names and digests are ever reported. A candidate list is written for review with the rulings blank.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from erp_v2.importer.census import AttributedException

FORMAT_VERSION: Final = 1
MODES: Final = ("apply", "dry_run")
RULES: Final = ("exact", "all_source_rows")
WILDCARD_COLUMN: Final = "*"
MAX_LIST_BYTES: Final = 8 * 1024 * 1024
MAX_FAMILIES: Final = 20000

_TOP_FIELDS: Final = {"version", "mode", "snapshot_sha256", "candidate_revision", "families"}
_FAMILY_FIELDS: Final = {
    "source_table",
    "destination_table",
    "column",
    "code",
    "rule",
    "count",
    "keys_sha256",
    "ruling",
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


@dataclass(frozen=True)
class AllowList:
    mode: str
    snapshot_sha256: str
    candidate_revision: str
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
    snapshot = _text(document["snapshot_sha256"], "snapshot_sha256")
    revision = _text(document["candidate_revision"], "candidate_revision")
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
        if not isinstance(ruling, str) or len(ruling.strip()) < 3:
            raise AllowListError(f"{where}: every entry needs a ruling reference")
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
        snapshot_sha256=snapshot,
        candidate_revision=revision,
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
) -> dict[str, Any]:
    """Compare the run with the list. ``passed`` needs a list and no violation of any kind."""

    summary = [_summary(k, f) for k, f in sorted(actual.items())]
    if allow is None:
        return {
            "supplied": False,
            "list_sha256": None,
            "mode": mode,
            "passed": False,
            "entries_matched": 0,
            "families_actual": summary,
            "violations": [{"kind": "no_list_supplied", "unlisted_families": len(actual)}],
        }
    violations: list[dict[str, Any]] = []
    bound = (
        ("binding_mode", allow.mode, mode),
        ("binding_snapshot_sha256", allow.snapshot_sha256, snapshot_sha256),
        ("binding_candidate_revision", allow.candidate_revision, candidate_revision),
    )
    for kind, listed, run in bound:
        if listed != run:
            violations.append({"kind": kind})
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
            if rows is None or rows != count:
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
) -> dict[str, Any]:
    """The list this run would need, for review. Rulings are blank on purpose: it fails validation until someone
    ties every entry to a ruling, and the importer never reads it back."""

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
        }
        if family.count_only is None:
            entry["keys_sha256"] = keys_digest(family.keys)
        families.append(entry)
    return {
        "version": FORMAT_VERSION,
        "mode": mode,
        "snapshot_sha256": snapshot_sha256,
        "candidate_revision": candidate_revision,
        "families": families,
    }


def check_binding(allow: AllowList, *, mode: str, snapshot_sha256: str, candidate_revision: str) -> None:
    """Refuse BEFORE any write when the list belongs to another snapshot, revision or mode."""

    if allow.mode != mode:
        raise AllowListError(f"the list is for mode {allow.mode!r}, this run is {mode!r}")
    if allow.snapshot_sha256 != snapshot_sha256:
        raise AllowListError("the list is bound to a different snapshot")
    if allow.candidate_revision != candidate_revision:
        raise AllowListError("the list is bound to a different candidate revision")


__all__ = [
    "FORMAT_VERSION",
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
    "keys_digest",
    "load_allow_list",
    "parse_allow_list",
]
