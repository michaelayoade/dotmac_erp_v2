"""Allowed-rejections gate (importer-fix design section 5.2): format, binding, exact counts, key digests, the CLI.

The mechanism and a fixture only. No real counts live in the repository: they come from the next rehearsal."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from erp_v2.importer import rejection_gate as gate
from erp_v2.importer.census import AttributedException
from erp_v2.importer.cli import main

SNAP, REV = "a" * 64, "deadbeef"
SRC, DST = "main.supplier_invoice", "mod_payables.supplier_invoices"
SUPERSEDED = "duplicate_key_superseded:uq_supplier_invoices_supplier_document"
CHECK = "check_violation:ck_supplier_invoices_total"
SKIPPED = "spec_skipped:non_executable"

# Documentation-range style keys only (no estate identifiers in this repository).
LOSERS = [f"inv-{n:03d}" for n in range(1, 6)]
BAD_TOTALS = ["inv-100", "inv-101"]


def _attributed(keys, code, *, column="supplier_invoice_number", source=SRC, destination=DST):
    reason = {
        SUPERSEDED: SUPERSEDED,
        CHECK: 'destination rejected row (CheckViolation): violates constraint "ck_supplier_invoices_total"',
    }[code]
    return [AttributedException(source, destination, k, column, reason, False, "spec") for k in keys]


def _run(extra_skipped: int = 0):
    attributed = _attributed(LOSERS, SUPERSEDED) + _attributed(BAD_TOTALS, CHECK, column="*")
    census: dict[str, Any] = {
        "entries": [
            {"source_table": SRC, "destination_table": DST, "source_rows": 40, "disposition": "executed"},
        ]
    }
    if extra_skipped:
        census["entries"].append(
            {
                "source_table": "main.documents",
                "destination_table": "mod_documents.documents",
                "source_rows": extra_skipped,
                "disposition": "skipped",
                "reason": "non_executable",
                "reason_code": SKIPPED,
            }
        )
    return gate.collect_families(attributed, census), census


def _entry(
    code=SUPERSEDED,
    keys=LOSERS,
    *,
    column="supplier_invoice_number",
    rule="exact",
    ruling="register v3244 D1",
    scope="production",
):
    out: dict[str, Any] = {
        "source_table": SRC,
        "destination_table": DST,
        "column": column,
        "code": code,
        "rule": rule,
        "count": len(keys),
        "ruling": ruling,
        "scope": scope,
    }
    if rule == "exact":
        out["keys_sha256"] = gate.keys_digest(keys)
    return out


def _document(
    *families, mode="apply", purpose="production", snapshot=SNAP, revision=REV, history_cutoff=None, excluded=()
) -> dict[str, Any]:
    return {
        "version": 2,
        "mode": mode,
        "purpose": purpose,
        "snapshot_sha256": snapshot,
        "candidate_revision": revision,
        "history_cutoff": history_cutoff,
        "excluded": list(excluded),
        "families": list(families),
    }


def _parse(document: dict[str, Any]) -> gate.AllowList:
    raw = json.dumps(document).encode()
    return gate.parse_allow_list(raw, expected_sha256=hashlib.sha256(raw).hexdigest())


def _evaluate(allow, actual=None, census=None, **kwargs):
    run, run_census = _run()
    return gate.evaluate(
        allow,
        run if actual is None else actual,
        run_census if census is None else census,
        mode=kwargs.pop("mode", "apply"),
        snapshot_sha256=kwargs.pop("snapshot_sha256", SNAP),
        candidate_revision=kwargs.pop("candidate_revision", REV),
        history_cutoff=kwargs.pop("history_cutoff", None),
        purpose=kwargs.pop("purpose", "production"),
    )


def _good_list() -> gate.AllowList:
    return _parse(_document(_entry(), _entry(CHECK, BAD_TOTALS, column="*")))


# --- the digest ---------------------------------------------------------------------------------------------------


def test_keys_digest_is_order_free_and_distinct_keys_only() -> None:
    assert gate.keys_digest(["b", "a", "a"]) == gate.keys_digest(["a", "b"])
    assert gate.keys_digest(["a", "b"]) != gate.keys_digest(["a", "c"])
    assert gate.keys_digest(["a", "b"]) == hashlib.sha256(b"a\nb\n").hexdigest()


# --- format ---------------------------------------------------------------------------------------------------------


def test_a_well_formed_list_parses_and_remembers_its_own_sha() -> None:
    raw = json.dumps(_document(_entry())).encode()
    allow = gate.parse_allow_list(raw, expected_sha256=hashlib.sha256(raw).hexdigest())
    assert allow.mode == "apply" and allow.file_sha256 == hashlib.sha256(raw).hexdigest()
    (family,) = allow.families
    assert family.rule == "exact" and family.count == 5 and family.ruling == "register v3244 D1"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(version=1),  # the pre-scope format is refused, not read
        lambda d: d.update(mode="rehearsal"),
        lambda d: d.update(snapshot_sha256=""),
        lambda d: d.pop("candidate_revision"),
        lambda d: d.pop("history_cutoff"),
        lambda d: d.pop("excluded"),
        lambda d: d.update(history_cutoff="31/12/2025"),
        lambda d: d.update(excluded=[{"source_table": "a", "destination_table": "b"}]),
        lambda d: d.update(
            excluded=[
                {
                    "source_table": "a",
                    "destination_table": "b",
                    "sub_origin": 0,
                    "history_cutoff": 0,
                    "straddle": 0,
                    "unbalanced_unit": 0,
                }
            ]
        ),  # an excluded entry needs a non-zero count
        lambda d: d["families"][0].update(ruling="xxx"),  # a ruling is "register v<number> ..."
        lambda d: d.update(unexpected=1),
        lambda d: d.update(families={}),
        lambda d: d["families"][0].update(ruling=""),  # an entry without a ruling fails validation
        lambda d: d["families"][0].update(ruling="  "),
        lambda d: d["families"][0].pop("ruling"),
        lambda d: d["families"][0].pop("scope"),  # F-3: every entry states its scope
        lambda d: d["families"][0].update(scope=""),
        lambda d: d["families"][0].update(scope="permanent"),  # only rehearsal or production
        lambda d: d["families"][0].update(scope=None),
        lambda d: d.pop("purpose"),
        lambda d: d.update(purpose="staging"),
        lambda d: d.update(purpose=None),
        lambda d: d.update(purpose="production") or d["families"][0].update(scope="rehearsal"),
        lambda d: d["families"][0].update(count=0),
        lambda d: d["families"][0].update(count=True),
        lambda d: d["families"][0].update(count="5"),
        lambda d: d["families"][0].update(rule="most"),
        lambda d: d["families"][0].pop("keys_sha256"),  # exact needs a digest
        lambda d: d["families"][0].update(keys_sha256="XYZ"),
        lambda d: d["families"][0].update(extra="x"),
        lambda d: d["families"].append(dict(d["families"][0])),  # duplicate family
        lambda d: d["families"][0].update(rule="all_source_rows"),  # all_source_rows carries no digest
    ],
)
def test_a_malformed_list_is_refused(mutate) -> None:
    document = _document(_entry())
    mutate(document)
    with pytest.raises(gate.AllowListError):
        _parse(document)


def test_a_rehearsal_list_may_hold_both_scopes_and_remembers_them() -> None:
    allow = _parse(
        _document(
            _entry(scope="rehearsal"), _entry(CHECK, BAD_TOTALS, column="*", scope="production"), purpose="rehearsal"
        )
    )
    assert allow.purpose == "rehearsal" and [f.scope for f in allow.families] == ["rehearsal", "production"]
    gate.check_binding(allow, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="rehearsal")


def test_a_production_run_refuses_a_rehearsal_entry_before_writing() -> None:
    # A rehearsal-purpose list (the only kind that may hold a rehearsal entry) offered to a production run.
    allow = _parse(_document(_entry(scope="rehearsal"), purpose="rehearsal"))
    with pytest.raises(gate.AllowListError, match="purpose"):
        gate.check_binding(allow, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production")
    # Even a list that claims production cannot be built with one (parse refuses it) ...
    with pytest.raises(gate.AllowListError, match="rehearsal-scope"):
        _parse(_document(_entry(scope="rehearsal"), purpose="production"))
    # ... and if a list object reached the check with one, the check names the count and refuses
    sneaked = replace(_good_list(), families=(replace(_good_list().families[0], scope="rehearsal"),))
    with pytest.raises(gate.AllowListError, match=r"rehearsal-only entries \(1 found\)"):
        gate.check_binding(sneaked, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production")
    # the evaluation itself also stops on it (defence in depth) and on a run that declared nothing
    result = _evaluate(sneaked)
    assert "rehearsal_scope_in_non_rehearsal_run" in {v["kind"] for v in result["violations"]}
    undeclared = _evaluate(_good_list(), purpose=None)
    assert {"run_purpose_undeclared", "binding_purpose"} <= {v["kind"] for v in undeclared["violations"]}
    assert result["passed"] is False and undeclared["passed"] is False


def test_a_wildcard_column_cannot_be_mixed_with_a_named_column() -> None:
    with pytest.raises(gate.AllowListError, match="cannot also be listed"):
        _parse(_document(_entry(column="*"), _entry(column="supplier_invoice_number")))


def test_the_sha_quoted_in_the_go_must_match_the_file() -> None:
    raw = json.dumps(_document(_entry())).encode()
    for wrong in ("0" * 64, "", "ABC", hashlib.sha256(raw + b" ").hexdigest()):
        with pytest.raises(gate.AllowListError):
            gate.parse_allow_list(raw, expected_sha256=wrong)
    with pytest.raises(gate.AllowListError, match="valid JSON"):
        gate.parse_allow_list(b"{not json", expected_sha256=hashlib.sha256(b"{not json").hexdigest())


def test_load_allow_list_reads_a_file_and_refuses_a_directory(tmp_path: Path) -> None:
    path = tmp_path / "allowed.json"
    raw = json.dumps(_document(_entry())).encode()
    path.write_bytes(raw)
    assert gate.load_allow_list(path, expected_sha256=hashlib.sha256(raw).hexdigest()).families
    with pytest.raises(gate.AllowListError):
        gate.load_allow_list(tmp_path, expected_sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(gate.AllowListError):
        gate.load_allow_list(tmp_path / "missing.json", expected_sha256=hashlib.sha256(raw).hexdigest())


def test_binding_to_snapshot_revision_and_mode_is_checked_before_any_write() -> None:
    allow = _good_list()
    gate.check_binding(allow, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production")
    for kwargs in (
        {"mode": "dry_run", "snapshot_sha256": SNAP, "candidate_revision": REV, "purpose": "production"},
        {"mode": "apply", "snapshot_sha256": "b" * 64, "candidate_revision": REV, "purpose": "production"},
        {"mode": "apply", "snapshot_sha256": SNAP, "candidate_revision": "other", "purpose": "production"},
        {
            "mode": "apply",
            "snapshot_sha256": SNAP,
            "candidate_revision": REV,
            "history_cutoff": "2025-12-31",
            "purpose": "production",
        },
        # F-3: another purpose, and a run that does not declare one, are both refused before any write
        {"mode": "apply", "snapshot_sha256": SNAP, "candidate_revision": REV, "purpose": "rehearsal"},
        {"mode": "apply", "snapshot_sha256": SNAP, "candidate_revision": REV, "purpose": None},
        {"mode": "apply", "snapshot_sha256": SNAP, "candidate_revision": REV},
        {"mode": "apply", "snapshot_sha256": SNAP, "candidate_revision": REV, "purpose": "prod"},
    ):
        with pytest.raises(gate.AllowListError):
            gate.check_binding(allow, **kwargs)


# --- the verdict ----------------------------------------------------------------------------------------------------


def test_a_matching_list_passes() -> None:
    result = _evaluate(_good_list())
    assert result["passed"] is True and result["violations"] == [] and result["entries_matched"] == 2
    assert result["supplied"] is True and result["list_sha256"] == _good_list().file_sha256
    codes = {f["code"] for f in result["families_actual"]}
    assert codes == {SUPERSEDED, CHECK}
    assert "inv-001" not in json.dumps(result)  # counts and digests only, never keys


def test_no_list_never_passes_and_counts_the_unlisted_families() -> None:
    result = _evaluate(None)
    assert result["passed"] is False and result["supplied"] is False
    assert result["violations"] == [{"kind": "no_list_supplied", "unlisted_families": 2}]


def test_an_unlisted_rejection_stops() -> None:
    allow = _parse(_document(_entry()))  # the check-violation family is not listed
    result = _evaluate(allow)
    assert result["passed"] is False
    (violation,) = result["violations"]
    assert violation["kind"] == "unlisted_family" and violation["code"] == CHECK and violation["actual"] == 2


def test_more_or_fewer_rows_than_listed_stop() -> None:
    run, census = _run()
    more = dict(run)
    more[(SRC, DST, "supplier_invoice_number", SUPERSEDED)] = gate.ActualFamily(set(LOSERS) | {"inv-006"})
    fewer = dict(run)
    fewer[(SRC, DST, "supplier_invoice_number", SUPERSEDED)] = gate.ActualFamily(set(LOSERS[:-1]))
    for actual, count in ((more, 6), (fewer, 4)):
        result = _evaluate(_good_list(), actual, census)
        assert [v["kind"] for v in result["violations"]] == ["count_mismatch"]
        assert result["violations"][0]["listed"] == 5 and result["violations"][0]["actual"] == count


def test_a_listed_family_that_no_longer_occurs_stops() -> None:
    run, census = _run()
    gone = {k: v for k, v in run.items() if k[3] != CHECK}
    result = _evaluate(_good_list(), gone, census)
    assert [(v["kind"], v["listed"], v["actual"]) for v in result["violations"]] == [("count_mismatch", 2, 0)]


def test_the_same_count_with_different_rows_stops_on_the_digest() -> None:
    run, census = _run()
    swapped = dict(run)
    swapped[(SRC, DST, "supplier_invoice_number", SUPERSEDED)] = gate.ActualFamily({*LOSERS[:-1], "inv-999"})
    result = _evaluate(_good_list(), swapped, census)
    assert [v["kind"] for v in result["violations"]] == ["digest_mismatch"]
    assert result["passed"] is False


def test_a_list_bound_to_another_snapshot_revision_or_mode_stops() -> None:
    for kwargs, kind in (
        ({"snapshot_sha256": "b" * 64}, "binding_snapshot_sha256"),
        ({"candidate_revision": "other"}, "binding_candidate_revision"),
        ({"mode": "dry_run"}, "binding_mode"),
    ):
        result = _evaluate(_good_list(), **kwargs)
        assert kind in {v["kind"] for v in result["violations"]} and result["passed"] is False


def test_a_wildcard_entry_covers_every_column_of_its_code() -> None:
    run, census = _run()
    split = dict(run)
    del split[(SRC, DST, "*", CHECK)]
    split[(SRC, DST, "total", CHECK)] = gate.ActualFamily({BAD_TOTALS[0]})
    split[(SRC, DST, "tax_total", CHECK)] = gate.ActualFamily({BAD_TOTALS[1]})
    assert _evaluate(_good_list(), split, census)["passed"] is True


def test_all_source_rows_needs_every_source_row_to_be_refused() -> None:
    keys = [f"p-{n}" for n in range(8)]
    actual = {("main.payment", "mod_p.payments", "*", "policy_refused"): gate.ActualFamily(set(keys))}
    entry = {
        "source_table": "main.payment",
        "destination_table": "mod_p.payments",
        "column": "*",
        "code": "policy_refused",
        "rule": "all_source_rows",
        "count": 8,
        "ruling": "register v3250 policy",
        "scope": "production",
    }
    allow = _parse(_document(entry))
    census = {"entries": [{"source_table": "main.payment", "destination_table": "mod_p.payments", "source_rows": 8}]}
    assert _evaluate(allow, actual, census)["passed"] is True
    census["entries"][0]["source_rows"] = 9  # a row that was not refused
    result = _evaluate(allow, actual, census)
    assert [v["kind"] for v in result["violations"]] == ["not_all_source_rows"]


def test_a_skipped_spec_with_rows_must_be_listed_all_source_rows() -> None:
    run, census = _run(extra_skipped=7)
    listed = {
        "source_table": "main.documents",
        "destination_table": "mod_documents.documents",
        "column": "*",
        "code": SKIPPED,
        "rule": "all_source_rows",
        "count": 7,
        "ruling": "register v3250 attachments excluded",
        "scope": "production",
    }
    allow = _parse(_document(_entry(), _entry(CHECK, BAD_TOTALS, column="*"), listed))
    assert _evaluate(allow, run, census)["passed"] is True
    unlisted = _evaluate(_good_list(), run, census)
    assert [(v["kind"], v["code"]) for v in unlisted["violations"]] == [("unlisted_family", SKIPPED)]
    as_exact = dict(listed, rule="exact", keys_sha256="0" * 64)
    result = _evaluate(_parse(_document(_entry(), _entry(CHECK, BAD_TOTALS, column="*"), as_exact)), run, census)
    assert [v["kind"] for v in result["violations"]] == ["exact_needs_keys"]
    changed = dict(listed, count=8)
    assert [
        v["kind"]
        for v in _evaluate(_parse(_document(_entry(), _entry(CHECK, BAD_TOTALS, column="*"), changed)), run, census)[
            "violations"
        ]
    ] == ["count_mismatch"]


def test_unread_tables_missing_sources_and_mint_steps_each_need_a_ruling() -> None:
    _run_families, census = _run()
    census.update(
        unpaired_tables=[
            {"source_table": "main.employee_loan", "rows": 3, "disposition": "table_not_imported:named"},
            {"source_table": "main.old_thing", "rows": 2, "disposition": "table_not_imported:unnamed"},
            {"source_table": "main.alembic_version", "rows": 1, "disposition": "technical"},
            {"source_table": "main.empty", "rows": 0, "disposition": "empty"},
        ],
        missing_sources=["public.cash_advance"],
        mint_steps=[
            {"step": "payee_bank_instructions", "refused": True, "blockers": 0, "excluded_sub_origin": 0},
            {"step": "tax_rules", "refused": False, "blockers": 2, "excluded_sub_origin": 5},
            {"step": "tenants", "refused": False, "blockers": 0, "excluded_sub_origin": 0},
        ],
    )
    families = gate.collect_families([], census)
    assert {(k[0], k[3]): f.count for k, f in families.items() if f.count_only is not None} == {
        ("main.employee_loan", "table_not_imported:named"): 3,
        ("main.old_thing", "table_not_imported:unnamed"): 2,
        ("public.cash_advance", "source_missing"): 1,
        ("mint:payee_bank_instructions", "mint_refused:payee_bank_instructions"): 1,
        ("mint:tax_rules", "mint_blocked:tax_rules"): 2,
        ("mint:tax_rules", "mint_excluded_sub_origin:tax_rules"): 5,
    }  # technical and empty tables, and clean mint steps, need nothing
    entries = [
        {
            "source_table": src,
            "destination_table": "-",
            "column": "*",
            "code": code,
            "rule": "all_source_rows",
            "count": f.count,
            "ruling": "register v3250 out of scope",
            "scope": "production",
        }
        for (src, _dst, _col, code), f in families.items()
    ]
    allow = _parse(_document(*entries))
    assert gate.evaluate(
        allow, families, census, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production"
    )["passed"]
    # without the rulings the same run cannot pass, and a changed count stops
    none = gate.evaluate(
        _parse(_document()),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert none["passed"] is False and len(none["violations"]) == len(families)
    entries[0]["count"] += 1
    changed = gate.evaluate(
        _parse(_document(*entries)),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert [v["kind"] for v in changed["violations"]] == ["count_mismatch"]


def test_an_assumption_is_a_count_only_family_that_needs_a_ruling() -> None:
    _run_families, census = _run()
    census["assumptions"] = [
        {
            "code": "asset_condition_assumed_good",
            "source_table": "public.asset",
            "destination_table": "mod_assets.assets",
            "count": 1107,
        },
        {
            "code": "never_happened",
            "source_table": "public.asset",
            "destination_table": "mod_assets.assets",
            "count": 0,
        },
    ]
    families = gate.collect_families([], census)
    key = ("public.asset", "mod_assets.assets", "*", "assumption:asset_condition_assumed_good")
    assert {k: f.count for k, f in families.items() if f.count_only is not None} == {key: 1107}  # a zero is no family
    entry = {
        "source_table": key[0],
        "destination_table": key[1],
        "column": "*",
        "code": key[3],
        "rule": "all_source_rows",
        "count": 1107,
        "ruling": "register v3250 M2",
        "scope": "production",
    }
    ruled = gate.evaluate(
        _parse(_document(entry)),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert ruled["passed"] is True
    # unruled, it stops; a different count stops (the assumption changed: the list is rebuilt, never edited)
    unruled = gate.evaluate(
        _parse(_document()),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert [(v["kind"], v["code"]) for v in unruled["violations"]] == [
        ("unlisted_family", "assumption:asset_condition_assumed_good")
    ]
    changed = gate.evaluate(
        _parse(_document({**entry, "count": 1106})),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert [v["kind"] for v in changed["violations"]] == ["count_mismatch"]
    # the candidate list for review names it too, with no ruling
    candidate = gate.candidate_list(
        families, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production"
    )
    assert [(f["code"], f["rule"], f["ruling"]) for f in candidate["families"]] == [
        ("assumption:asset_condition_assumed_good", "all_source_rows", "")
    ]


def test_a_superseded_table_and_its_orphan_rows_are_gate_families() -> None:
    _run_families, census = _run()
    census["unpaired_tables"] = [
        {"source_table": "public.parties", "rows": 600, "disposition": "superseded", "orphans": 0},
        {"source_table": "public.party_persons", "rows": 600, "disposition": "superseded", "orphans": 3},
        {"source_table": "public.other", "rows": 5, "disposition": "superseded", "orphans": None},
        {"source_table": "public.empty", "rows": 0, "disposition": "superseded", "orphans": None},
    ]
    families = gate.collect_families([], census)
    found = {(k[0], k[3]): f.count for k, f in families.items() if f.count_only is not None}
    assert found == {
        ("public.parties", "table_superseded"): 600,  # ruled by M4; the zero orphan count is not a family
        ("public.party_persons", "table_superseded"): 600,
        ("public.party_persons", "superseded_orphan_rows"): 3,  # a non-zero orphan count reaches the gate
        ("public.other", "table_superseded"): 5,
        ("public.other", "superseded_orphan_count_unreadable"): 1,
    }
    unruled = gate.evaluate(
        _parse(_document()),
        families,
        census,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
    )
    assert unruled["passed"] is False and len(unruled["violations"]) == len(found)


def test_the_excluded_counts_and_the_history_cutoff_are_part_of_the_binding() -> None:
    run, census = _run()
    census["entries"][0]["excluded"] = {"sub_origin": 0, "history_cutoff": 7, "straddle": 1, "unbalanced_unit": 0}
    pair = {"source_table": SRC, "destination_table": DST}
    listed = dict(pair, sub_origin=0, history_cutoff=7, straddle=1, unbalanced_unit=0)
    entries = (_entry(), _entry(CHECK, BAD_TOTALS, column="*"))
    good = _parse(_document(*entries, history_cutoff="2025-12-31", excluded=[listed]))
    assert _evaluate(good, run, census, history_cutoff="2025-12-31")["passed"] is True
    # a different cutoff, or different excluded numbers, is a violation even though every family matches
    other_cutoff = _evaluate(good, run, census, history_cutoff="2026-01-31")
    assert [v["kind"] for v in other_cutoff["violations"]] == ["binding_history_cutoff"]
    census["entries"][0]["excluded"]["history_cutoff"] = 8
    changed = _evaluate(good, run, census, history_cutoff="2025-12-31")
    assert [v["kind"] for v in changed["violations"]] == ["excluded_mismatch"]
    unlisted = _evaluate(
        _parse(_document(*entries, history_cutoff="2025-12-31")), run, census, history_cutoff="2025-12-31"
    )
    assert [v["kind"] for v in unlisted["violations"]] == ["excluded_mismatch"]
    candidate = gate.candidate_list(
        run,
        mode="apply",
        snapshot_sha256=SNAP,
        candidate_revision=REV,
        purpose="production",
        history_cutoff="2025-12-31",
        census=census,
    )
    assert candidate["history_cutoff"] == "2025-12-31"
    assert candidate["excluded"] == [dict(pair, sub_origin=0, history_cutoff=8, straddle=1, unbalanced_unit=0)]


def test_the_candidate_list_is_a_review_draft_that_cannot_be_used_as_is() -> None:
    run, census = _run(extra_skipped=7)
    candidate = gate.candidate_list(
        run, mode="apply", snapshot_sha256=SNAP, candidate_revision=REV, purpose="production"
    )
    assert candidate["mode"] == "apply" and candidate["snapshot_sha256"] == SNAP
    assert {f["ruling"] for f in candidate["families"]} == {""}
    rules = {f["code"]: f["rule"] for f in candidate["families"]}
    assert rules == {SUPERSEDED: "exact", CHECK: "exact", SKIPPED: "all_source_rows"}
    with pytest.raises(gate.AllowListError, match="ruling"):
        _parse(candidate)
    for family in candidate["families"]:  # once every entry is tied to a ruling it is exactly the list that passes
        family["ruling"] = "register v3244 D1"
        family["scope"] = "production"
    assert _evaluate(_parse(candidate), run, census)["passed"] is True
    assert "inv-001" not in json.dumps(candidate)


# --- the CLI (SQLite stand-ins, as in test_importer_cli) --------------------------------------------------------------


def _manifest(tmp_path: Path, purpose: str | None = "production") -> Path:
    path = tmp_path / "manifest.json"
    document: dict[str, Any] = {
        "snapshot_sha256": SNAP,
        "source_database": "legacy_snapshot_20261108",
        "destination_database": "erp_v2_candidate",
        "candidate_revision": REV,
        "tenant_extent": ["11111111-1111-1111-1111-111111111111"],
    }
    if purpose is not None:
        document["purpose"] = purpose
    path.write_text(json.dumps(document))
    return path


@pytest.fixture
def populated_payment_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two legacy supplier payments that policy refuses: a run with exactly one refusal family of two rows."""

    from erp_v2.importer import cli
    from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

    source_url, dest_url = f"sqlite:///{tmp_path / 'src.db'}", f"sqlite:///{tmp_path / 'dest.db'}"
    with sa.create_engine(source_url).begin() as s:
        s.execute(sa.text("CREATE TABLE supplier_payment (payment_id TEXT)"))
        s.execute(sa.text("INSERT INTO supplier_payment VALUES ('p1'), ('p2')"))
    payment = replace(
        next(p for p in ALL_WAVE_PAIRINGS if p.source == "public.supplier_payment"),
        destination="settlement_observations",
    )
    table = sa.Table("settlement_observations", sa.MetaData(), sa.Column("id", sa.String))
    monkeypatch.setattr(cli, "_ALL_PAIRINGS", (payment,))
    monkeypatch.setattr(cli, "_destination_tables", lambda: {payment.destination: table})
    monkeypatch.setattr(cli, "run_transitions", lambda *args, **kwargs: ())
    monkeypatch.setattr(cli, "_sub_origin_receipt", lambda *args: {"incomplete": []})
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")

    def run(
        *extra: str, name: str = "r.json", purpose: str | None = "production"
    ) -> tuple[int, dict[str, Any] | None, Path]:
        monkeypatch.setenv("LEGACY_DATABASE_URL", source_url)  # the CLI takes (and removes) both on each run
        monkeypatch.setenv("MIGRATION_DATABASE_URL", dest_url)
        receipt = tmp_path / name
        code = main(
            ["execute", "--manifest", str(_manifest(tmp_path, purpose)), "--receipt", str(receipt), "--apply", *extra]
        )
        return code, (json.loads(receipt.read_text()) if receipt.exists() else None), receipt

    return run


def test_execute_calls_the_utc_step_on_the_destination_connection(populated_payment_run, monkeypatch) -> None:
    """Removing the call from `cmd_execute` must fail this test (review N-1): the SET TIME ZONE function is tested on
    its own, so only a run through the real command proves the pin is applied."""

    from erp_v2.importer import cli

    seen: list[object] = []
    monkeypatch.setattr(cli, "_set_destination_utc", lambda connection: seen.append(connection))
    _code, receipt, _path = populated_payment_run()
    assert receipt is not None
    assert len(seen) == 1 and isinstance(seen[0], sa.Connection)
    assert str(seen[0].engine.url.database).endswith("dest.db")  # the DESTINATION connection, not the source


def test_cli_without_a_list_reports_the_census_and_a_candidate_and_is_not_accepted(populated_payment_run, tmp_path):
    code, receipt, path = populated_payment_run()
    assert code == 3 and receipt is not None
    assert receipt["accepted"] is False
    assert receipt["rejection_gate"]["supplied"] is False and receipt["rejection_gate"]["passed"] is False
    census = receipt["table_census"]
    (entry,) = [e for e in census["entries"] if e["disposition"] == "executed"]
    assert entry["source_rows"] == 2 and entry["imported"] == 0 and entry["refused_rows"] == 2
    assert entry["refused"] == {"historical_ap_payment_not_settlement_evidence": 2}
    assert entry["check1_balanced"] is True
    assert census["mode"] == "apply" and census["proven"] is False  # a SQLite stand-in cannot prove CHECK 2
    # L-3: every exception carries `landed` and its destination
    assert {(e["landed"], e["destination_table"]) for e in receipt["exceptions"]} == {
        (False, "settlement_observations")
    }
    candidate = path.with_name(path.name + ".allowed-rejections.candidate.json")
    assert stat.S_IMODE(os.stat(candidate).st_mode) == 0o600
    assert receipt["rejection_gate"]["candidate_list_sha256"] == hashlib.sha256(candidate.read_bytes()).hexdigest()


def test_cli_with_the_reviewed_list_passes_the_gate_and_a_changed_list_exits_4(populated_payment_run, tmp_path):
    _code, _receipt, path = populated_payment_run()
    candidate = json.loads(path.with_name(path.name + ".allowed-rejections.candidate.json").read_text())
    for family in candidate["families"]:
        family["ruling"] = "register v3250 policy refusal"
        family["scope"] = "production"
    listed = tmp_path / "allowed.json"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()

    code, receipt, _ = populated_payment_run("--allowed-rejections", str(listed), "--allowed-rejections-sha256", digest)
    assert receipt is not None and receipt["rejection_gate"]["passed"] is True
    assert receipt["rejection_gate"]["list_sha256"] == digest and receipt["rejection_gate"]["violations"] == []
    assert receipt["accepted"] is False  # the SQLite stand-in cannot prove the census; accepted needs the proof too
    assert code == 5  # the gate passed but the run is not accepted: a distinct code, never 3 and never 0

    candidate["families"][0]["count"] = 3  # the data changed: a list is rebuilt, never edited, so this must stop
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    code, receipt, _ = populated_payment_run(
        "--allowed-rejections", str(listed), "--allowed-rejections-sha256", digest, name="r2.json"
    )
    assert code == 4 and receipt is not None
    assert [v["kind"] for v in receipt["rejection_gate"]["violations"]] == ["count_mismatch"]
    assert receipt["accepted"] is False


def test_cli_refuses_a_wrong_sha_a_lone_flag_and_an_unbound_list_before_writing(populated_payment_run, tmp_path):
    _code, _receipt, path = populated_payment_run()
    candidate = json.loads(path.with_name(path.name + ".allowed-rejections.candidate.json").read_text())
    for family in candidate["families"]:
        family["ruling"] = "register v3250 policy refusal"
        family["scope"] = "production"
    listed = tmp_path / "allowed.json"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()

    code, receipt, _ = populated_payment_run(
        "--allowed-rejections", str(listed), "--allowed-rejections-sha256", "0" * 64, name="wrong.json"
    )
    assert code == 2 and receipt is None
    code, receipt, _ = populated_payment_run("--allowed-rejections", str(listed), name="lone.json")
    assert code == 2 and receipt is None
    candidate["snapshot_sha256"] = "b" * 64
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    code, receipt, _ = populated_payment_run(
        "--allowed-rejections", str(listed), "--allowed-rejections-sha256", digest, name="unbound.json"
    )
    assert code == 2 and receipt is None


def test_cli_refuses_a_list_when_the_run_declares_no_purpose_or_production_with_a_rehearsal_list(
    populated_payment_run, tmp_path
):
    _code, receipt, path = populated_payment_run(purpose="rehearsal")
    assert receipt is not None and receipt["manifest"]["purpose"] == "rehearsal"
    assert receipt["rejection_gate"]["purpose"] == "rehearsal"
    candidate = json.loads(path.with_name(path.name + ".allowed-rejections.candidate.json").read_text())
    assert candidate["purpose"] == "rehearsal" and {f["scope"] for f in candidate["families"]} == {""}
    # Rulings filled in, scopes still blank: the PARSER refuses, and it is the scope that it refuses (the ruling is
    # checked first, so a blank candidate would fail for the ruling and prove nothing about the scope).
    unscoped = json.loads(json.dumps(candidate))
    for family in unscoped["families"]:
        family["ruling"] = "register v3250 policy refusal"
    raw = json.dumps(unscoped).encode()
    with pytest.raises(gate.AllowListError, match="scope"):
        gate.parse_allow_list(raw, expected_sha256=hashlib.sha256(raw).hexdigest())
    for family in candidate["families"]:
        family["ruling"] = "register v3250 policy refusal"
        family["scope"] = "rehearsal"
    listed = tmp_path / "allowed.json"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    flags = ("--allowed-rejections", str(listed), "--allowed-rejections-sha256", digest)

    code, receipt, _ = populated_payment_run(
        *flags, name="ok.json", purpose="rehearsal"
    )  # the rehearsal run may use it
    assert code == 5 and receipt is not None and receipt["rejection_gate"]["passed"] is True
    # no declared purpose: refused before any write, whatever the list says
    code, receipt, _ = populated_payment_run(*flags, name="none.json", purpose=None)
    assert code == 2 and receipt is None
    # a production run with a rehearsal-purpose list: refused before any write
    code, receipt, _ = populated_payment_run(*flags, name="prod.json", purpose="production")
    assert code == 2 and receipt is None
    # a production list that holds a rehearsal entry cannot exist; the same entries rewritten as production pass
    candidate["purpose"] = "production"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    code, receipt, _ = populated_payment_run(
        "--allowed-rejections",
        str(listed),
        "--allowed-rejections-sha256",
        digest,
        name="mixed.json",
        purpose="production",
    )
    assert code == 2 and receipt is None
    for family in candidate["families"]:
        family["scope"] = "production"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    code, receipt, _ = populated_payment_run(
        "--allowed-rejections",
        str(listed),
        "--allowed-rejections-sha256",
        digest,
        name="prod2.json",
        purpose="production",
    )
    assert code == 5 and receipt is not None and receipt["rejection_gate"]["passed"] is True


# --- reaching `proven` and `accepted` through the real command (SQLite stand-ins) ------------------------------------


@pytest.fixture
def clean_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A complete, clean apply: two rows land, one technical table sits unread. Only the ledger-completeness verdict
    is stubbed (a SQLite harness has no journal family); the census, gate, accepted flag and exit code are the real
    code path. `knobs` change what the run meets (extra unread tables, a missing source, a mint step, ...)."""

    from erp_v2.importer import cli
    from erp_v2.importer.minting import MINT_TARGET_TABLES, MintResult
    from erp_v2.importer.spec import DestinationColumn, build_spec

    src_url, dst_path = f"sqlite:///{tmp_path / 'src.db'}", tmp_path / "dst.db"
    knobs: dict[str, Any] = {
        "resolution": {},
        "sub_incomplete": [],
        "mints": (),
        "landed_allowed": {"One", "Two"},  # the words the stand-in "module" can read in widgets_out.name
    }
    with sa.create_engine(src_url).begin() as c:
        c.execute(sa.text("CREATE TABLE widgets (widget_id TEXT, name TEXT)"))
        c.execute(sa.text("INSERT INTO widgets VALUES ('w1', 'One'), ('w2', 'Two')"))
        c.execute(sa.text("CREATE TABLE alembic_version (version_num TEXT)"))
        c.execute(sa.text("INSERT INTO alembic_version VALUES ('abc')"))
    spec = build_spec(
        source_table="main.widgets",
        destination_table="widgets_out",
        source_columns=("widget_id", "name"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("name", nullable=False, has_default=False),
        ),
        renames={"id": "widget_id"},
    )
    tables = {
        "widgets_out": sa.Table("widgets_out", sa.MetaData(), sa.Column("id", sa.String), sa.Column("name", sa.String))
    }
    for name in MINT_TARGET_TABLES:  # every mint table resolves; none is created, so each counts 0 before and after
        tables[name] = sa.Table(name.rpartition(".")[2], sa.MetaData(), sa.Column("id", sa.String))
    monkeypatch.setattr(
        cli, "_resolve_sources", lambda engine, pairings: ({"main.widgets"}, {}, knobs["resolution"], ())
    )
    monkeypatch.setattr(cli, "build_specs", lambda present, cols, dest: ((spec,), ()))
    monkeypatch.setattr(cli, "_destination_tables", lambda: tables)
    # The landed-value check (importer fix 5) over the stand-in table: the real vocabulary names Starter tables that a
    # SQLite harness does not have (and a table missing from the metadata is now an unavailable check, never a skip).
    from erp_v2.importer import landed_vocabulary as lv

    monkeypatch.setattr(
        lv,
        "landed_vocabulary",
        lambda: (lv.VocabularyColumn("widgets_out", "name", "stand-in", frozenset(knobs["landed_allowed"])),),
    )
    monkeypatch.setattr(cli, "run_transitions", lambda *args, **kwargs: ())
    monkeypatch.setattr(cli, "_sub_origin_receipt", lambda *args: {"incomplete": knobs["sub_incomplete"]})
    monkeypatch.setattr(cli, "ledger_complete", lambda checks: True)
    monkeypatch.setattr(cli.EnrolmentMaps, "mint_results", lambda self: knobs["mints"])
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    counter = {"n": 0}

    def list_file(*families: dict[str, Any]) -> tuple[str, str]:
        counter["n"] += 1
        path = tmp_path / f"list{counter['n']}.json"
        path.write_text(json.dumps(_document(*families)))
        return str(path), hashlib.sha256(path.read_bytes()).hexdigest()

    def run(*families: dict[str, Any] | None, with_list: bool = True) -> tuple[int, dict[str, Any]]:
        counter["n"] += 1
        dst_path.unlink(missing_ok=True)  # the importer refuses a non-empty destination: each run starts fresh
        with sa.create_engine(f"sqlite:///{dst_path}").begin() as c:
            c.execute(sa.text("CREATE TABLE widgets_out (id TEXT, name TEXT)"))
        monkeypatch.setenv("LEGACY_DATABASE_URL", src_url)
        monkeypatch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{dst_path}")
        receipt = tmp_path / f"receipt{counter['n']}.json"
        argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt), "--apply"]
        if with_list:
            listed, digest = list_file(*[f for f in families if f is not None])
            argv += ["--allowed-rejections", listed, "--allowed-rejections-sha256", digest]
        code = main(argv)
        return code, json.loads(receipt.read_text())

    run.knobs = knobs  # type: ignore[attr-defined]
    run.source_url = src_url  # type: ignore[attr-defined]
    run.mint_result = MintResult  # type: ignore[attr-defined]
    return run


def _unread(table: str, count: int, code: str = "table_not_imported:unnamed") -> dict[str, Any]:
    return {
        "source_table": table,
        "destination_table": "-",
        "column": "*",
        "code": code,
        "rule": "all_source_rows",
        "count": count,
        "ruling": "register v3250 out of scope",
        "scope": "production",
    }


def test_a_clean_apply_with_a_complete_list_is_proven_and_accepted_with_exit_0(clean_run) -> None:
    code, receipt = clean_run()
    census = receipt["table_census"]
    assert census["proven"] is True and census["mode"] == "apply"
    assert all(not v for k, v in census["failures"].items() if k != "dry_run_never_proven"), census["failures"]
    (entry,) = census["entries"]
    assert (entry["source_rows"], entry["imported"], entry["refused_rows"]) == (2, 2, 0)
    rows = {r["destination_table"]: r for r in census["destination_tables"]}
    assert (rows["widgets_out"]["before"], rows["widgets_out"]["after"], rows["widgets_out"]["balanced"]) == (
        0,
        2,
        True,
    )
    technical = [u for u in census["unpaired_tables"] if u["source_table"] == "main.alembic_version"]
    assert [u["disposition"] for u in technical] == ["technical"]  # explicit disposition, needs no ruling
    assert receipt["rejection_gate"]["passed"] is True and receipt["census_error"] is None
    assert receipt["accepted"] is True and code == 0
    # the check really ran over the landed rows, and `accepted` says what the run declared itself to be (M-3)
    assert census["landed_values"] == [
        {"destination_table": "widgets_out", "column": "name", "rows": 2, "unreadable_rows": 0, "unreadable_words": 0}
    ]
    assert receipt["purpose"] == "production" and receipt["manifest"]["purpose"] == "production"


def test_an_unreadable_landed_word_through_the_real_command_is_never_proven_or_accepted(
    clean_run, monkeypatch: pytest.MonkeyPatch
) -> None:
    clean_run.knobs["landed_allowed"] = {"One"}  # the destination now holds `Two`, which the "module" cannot read
    code, receipt = clean_run()
    census = receipt["table_census"]
    assert census["proven"] is False and receipt["accepted"] is False
    assert census["failures"]["landed_values_unreadable"] == ["widgets_out.name"]
    assert receipt["rejection_gate"]["passed"] is True  # nothing to rule on: it cannot be ruled away
    assert code == 5  # the gate passed, the run is not accepted
    assert census["landed_values"][0]["unreadable_rows"] == 1 and census["landed_values"][0]["unreadable_words"] == 1
    assert "Two" not in json.dumps(census)  # counts only, never the word
    # an unknown destination table in the vocabulary: the check cannot be taken, so the run is not proven either
    clean_run.knobs["landed_allowed"] = {"One", "Two"}
    from erp_v2.importer import landed_vocabulary as lv

    monkeypatch.setattr(
        lv, "landed_vocabulary", lambda: (lv.VocabularyColumn("not_a_table", "name", "stand-in", frozenset({"x"})),)
    )
    code, receipt = clean_run()
    assert receipt["table_census"]["failures"]["landed_values_check_unavailable"] == ["not_a_table.name"]
    assert receipt["table_census"]["proven"] is False and receipt["accepted"] is False and code == 5


def test_without_a_list_the_same_run_is_proven_but_not_accepted(clean_run) -> None:
    code, receipt = clean_run(with_list=False)
    assert receipt["table_census"]["proven"] is True
    assert receipt["accepted"] is False and receipt["rejection_gate"]["supplied"] is False
    assert code == 0  # complete is true here; without a list the packet decides on `accepted`, never on the code


def test_a_non_empty_unread_table_needs_a_ruling_and_can_then_be_accepted(clean_run) -> None:
    with sa.create_engine(clean_run.source_url).begin() as c:
        c.execute(sa.text("CREATE TABLE employee_loan (loan_id TEXT)"))
        c.execute(sa.text("INSERT INTO employee_loan VALUES ('l1'), ('l2'), ('l3')"))
    code, receipt = clean_run()  # an empty list: the unread table has no ruling
    assert receipt["table_census"]["proven"] is True and receipt["accepted"] is False and code == 4
    (violation,) = receipt["rejection_gate"]["violations"]
    assert (violation["kind"], violation["code"], violation["actual"]) == (
        "unlisted_family",
        "table_not_imported:named",
        3,
    )
    code, receipt = clean_run(_unread("main.employee_loan", 3, "table_not_imported:named"))
    assert receipt["accepted"] is True and code == 0
    code, receipt = clean_run(_unread("main.employee_loan", 2, "table_not_imported:named"))
    assert receipt["accepted"] is False and code == 4


def test_a_source_missing_from_the_extract_does_not_disappear(clean_run) -> None:
    clean_run.knobs["resolution"] = {"missing": ["public.cash_advance"]}
    code, receipt = clean_run()
    assert receipt["table_census"]["missing_sources"] == ["public.cash_advance"]
    assert receipt["accepted"] is False and code == 4
    code, receipt = clean_run(_unread("public.cash_advance", 1, "source_missing"))
    assert receipt["accepted"] is True and code == 0


def test_a_refused_mint_step_makes_the_run_unaccepted_until_it_is_ruled(clean_run) -> None:
    clean_run.knobs["mints"] = (
        clean_run.mint_result("payee_bank_instructions", refused="SECRET-REASON", blockers=["x"]),
    )
    code, receipt = clean_run()
    codes = {v["code"] for v in receipt["rejection_gate"]["violations"]}
    assert codes == {"mint_refused:payee_bank_instructions", "mint_blocked:payee_bank_instructions"}
    assert receipt["accepted"] is False and code == 4
    assert "SECRET-REASON" not in json.dumps(receipt["table_census"])  # counts and names, never the text
    ruled = (
        _unread("mint:payee_bank_instructions", 1, "mint_refused:payee_bank_instructions"),
        _unread("mint:payee_bank_instructions", 1, "mint_blocked:payee_bank_instructions"),
    )
    code, receipt = clean_run(*ruled)
    assert receipt["accepted"] is True and code == 0


def test_an_incomplete_sub_origin_check_is_not_accepted(clean_run) -> None:
    clean_run.knobs["sub_incomplete"] = ["sub_customer_check_unreadable"]
    code, receipt = clean_run()
    assert receipt["rejection_gate"]["passed"] is True and receipt["table_census"]["proven"] is True
    assert receipt["accepted"] is False and code == 5  # the gate passed: a different exit code from a gate failure


def test_a_census_failure_after_the_commit_still_writes_the_receipt(clean_run, monkeypatch) -> None:
    from erp_v2.importer import cli

    def boom(**_kwargs):
        raise RuntimeError("census exploded")

    monkeypatch.setattr(cli.table_census, "build_table_census", boom)
    code, receipt = clean_run()
    assert code == 5 and receipt["accepted"] is False and receipt["census_error"] == "RuntimeError"
    assert receipt["table_census"]["proven"] is False and receipt["table_census"]["error"] == "RuntimeError"
    assert receipt["rejection_gate"]["violations"] == [{"kind": "census_or_gate_error", "error": "RuntimeError"}]
    assert receipt["written"] == 2 and receipt["complete"] is True  # the apply itself is still fully reported


def test_a_minted_vehicle_register_entry_needs_a_ruling_before_the_run_is_accepted(clean_run) -> None:
    # Ruling M3: the vehicle_assets mint is a counted assumption, so the gate lists it; it is never silent.
    clean_run.knobs["mints"] = (
        clean_run.mint_result(
            "vehicle_assets",
            created=23,
            details={
                "vehicle_asset_minted": 23,
                "vehicle_asset_condition_assumed_good": 23,
                "vehicle_asset_serial_withheld_duplicate_vin": 0,
            },
        ),
    )
    code, receipt = clean_run()
    assert receipt["table_census"]["assumptions"] == [
        {
            "code": "vehicle_asset_condition_assumed_good",
            "source_table": "public.vehicle",
            "destination_table": "mod_assets.assets",
            "count": 23,
        },
        {
            "code": "vehicle_asset_minted",
            "source_table": "public.vehicle",
            "destination_table": "mod_assets.assets",
            "count": 23,
        },
    ]
    assert {v["code"] for v in receipt["rejection_gate"]["violations"]} == {
        "assumption:vehicle_asset_condition_assumed_good",
        "assumption:vehicle_asset_minted",
    }
    assert receipt["accepted"] is False and code == 4

    def ruled(code_name: str, count: int) -> dict[str, Any]:
        return {
            "source_table": "public.vehicle",
            "destination_table": "mod_assets.assets",
            "column": "*",
            "code": f"assumption:{code_name}",
            "rule": "all_source_rows",
            "count": count,
            "ruling": "register v3250 M3",
            "scope": "production",
        }

    code, receipt = clean_run(ruled("vehicle_asset_condition_assumed_good", 23), ruled("vehicle_asset_minted", 23))
    assert receipt["rejection_gate"]["violations"] == [] and receipt["accepted"] is True and code == 0


def test_a_map_assumption_reaches_the_receipt_and_the_gate(clean_run, monkeypatch) -> None:
    from erp_v2.importer import cli

    monkeypatch.setattr(
        cli.EnrolmentMaps,
        "assumptions",
        lambda self: {"asset_condition": {"asset_condition_from_evidence": 3, "asset_condition_assumed_good": 7}},
    )
    code, receipt = clean_run()
    assert receipt["table_census"]["assumptions"] == [
        {
            "code": "asset_condition_assumed_good",
            "source_table": "public.asset",
            "destination_table": "mod_assets.assets",
            "count": 7,
        }
    ]  # the evidence count is context, not an assumption
    assert [v["code"] for v in receipt["rejection_gate"]["violations"]] == ["assumption:asset_condition_assumed_good"]
    assert receipt["accepted"] is False and code == 4


# --- review N-1: a --history-cutoff with stray spaces must not lose the receipt after the commit --------------------


def test_a_cutoff_with_stray_spaces_is_normalised_before_any_write_and_the_receipt_survives(populated_payment_run):
    code, receipt, path = populated_payment_run("--history-cutoff", "  2025-12-31 ")
    assert receipt is not None, "the receipt must exist: the apply has committed"
    assert code == 3 and receipt["history_cutoff"] == "2025-12-31"
    candidate = json.loads(path.with_name(path.name + ".allowed-rejections.candidate.json").read_text())
    assert candidate["history_cutoff"] == "2025-12-31"  # the form the list binds


def test_a_cutoff_that_is_not_a_date_is_refused_before_any_write(populated_payment_run):
    for index, bad in enumerate(("not-a-date", "   ", "2025-13-45")):
        code, receipt, _ = populated_payment_run("--history-cutoff", bad, name=f"bad{index}.json")
        assert code == 2 and receipt is None


def test_a_list_bound_to_the_normalised_cutoff_matches_a_spaced_flag(populated_payment_run, tmp_path):
    _code, _receipt, path = populated_payment_run("--history-cutoff", "2025-12-31")
    candidate = json.loads(path.with_name(path.name + ".allowed-rejections.candidate.json").read_text())
    for family in candidate["families"]:
        family["ruling"] = "register v3250 policy refusal"
        family["scope"] = "production"
    listed = tmp_path / "allowed.json"
    listed.write_text(json.dumps(candidate))
    digest = hashlib.sha256(listed.read_bytes()).hexdigest()
    code, receipt, _ = populated_payment_run(
        "--history-cutoff",
        " 2025-12-31\t",
        "--allowed-rejections",
        str(listed),
        "--allowed-rejections-sha256",
        digest,
        name="spaced.json",
    )
    assert receipt is not None and receipt["rejection_gate"]["passed"] is True and code == 5
