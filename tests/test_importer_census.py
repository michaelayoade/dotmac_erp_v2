"""Per-table census (importer-fix design section 5.1): stable reason codes, the two checks, dispositions, mint tallies.

SQLite stand-ins only; the real destination run is judged by the rehearsal's receipt."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from erp_v2.importer import census, minting
from erp_v2.importer.executor import RowException, TransformReport

SRC, DST = "main.invoices", "mod_payables.supplier_invoices"


def _report(read=5, written=3, exceptions=(), source_total=5, **kwargs) -> TransformReport:
    return TransformReport(
        source_table=kwargs.pop("source", SRC),
        destination_table=kwargs.pop("destination", DST),
        read=read,
        written=written,
        exceptions=list(exceptions),
        source_total=source_total,
        **kwargs,
    )


def _exc(key: str, reason: str = "r", *, landed: bool = False, column: str = "c", source: str = SRC) -> RowException:
    return RowException(source, key, column, reason, landed)


def _census(reports, **kwargs):
    kwargs.setdefault("apply", True)
    kwargs.setdefault("snapshot", {SRC: 5})
    kwargs.setdefault("skipped", ())
    kwargs.setdefault("generated_destinations", ())
    kwargs.setdefault("named_tables", {})
    kwargs.setdefault("destination_before", {DST: 0})
    kwargs.setdefault("destination_after", {DST: 3})
    # The landed-value check (importer fix 5) was taken and found nothing; its own tests are in test_importer_fix5_units
    kwargs.setdefault("landed_values", {"checked": [], "unreadable": [], "unavailable": []})
    return census.build_table_census(paid_claims_payable=0, walk_incomplete=0, reports=reports, **kwargs)


# --- stable codes -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        (
            "duplicate_key_superseded:uq_supplier_invoices_supplier_document",
            "duplicate_key_superseded:uq_supplier_invoices_supplier_document",
        ),
        ("transform_queue:job_applicant_status_unmapped", "transform_queue:job_applicant_status_unmapped"),
        (
            'destination rejected row (CheckViolation): violates constraint "ck_supplier_invoices_total"',
            "check_violation:ck_supplier_invoices_total",
        ),
        (
            'destination rejected row (UniqueViolation): violates constraint "uq_x"',
            "unique_violation:uq_x",
        ),
        (
            'destination rejected row (NotNullViolation): violates column "ap_control_account_id"',
            "not_null_violation:column:ap_control_account_id",
        ),
        (
            'destination rejected row (DataError): data exception (SQLSTATE class 22) column "round"',
            "data_error:data_exception:round",
        ),
        (
            "destination rejected row (DataError): data exception (SQLSTATE class 22)",
            "data_error:data_exception",
        ),
        (
            "destination rejected row (ProgrammingError): no SQLSTATE; message withheld",
            "programming_error:no_sqlstate",
        ),
        (
            'deferred update rejected (IntegrityError): violates constraint "fk_dept_parent"',
            "deferred_update:integrity_error:fk_dept_parent",
        ),
        (
            'transition to posted rejected (IntegrityError): violates constraint "ck_journal_balanced"',
            "transition_rejected:posted:integrity_error:ck_journal_balanced",
        ),
        (
            "foreign key parent absent in destination mod_people.employees (soft_parent:employee_ref)",
            "fk_parent_absent:soft_parent:employee_ref",
        ),
        (
            "foreign key parent absent in destination mod_payables.supplier_invoices (fk_lines_invoice)",
            "fk_parent_absent:fk_lines_invoice",
        ),
        (
            "no payroll_calculation lookup entry field 'assignment_id' for id value",
            "lookup_missing:payroll_calculation",
        ),
        ("no user_party id-map entry for source value", "id_map_missing:user_party"),
        ("legacy status 'REJECTED' has no module status; row imported at the initial status", None),
        ("legacy status 'ON_HOLD' has no ruled module lifecycle mapping", "transition_no_lifecycle_mapping:on_hold"),
        ("history_cutoff_undated", "history_cutoff_undated"),
        ("some free text with 12345 and a value", "other:some_free_text_with_12345_and_a_value"),
    ],
)
def test_reason_code(reason: str, code: str | None) -> None:
    got = census.reason_code(reason)
    if code is None:  # the no-module-status wording is owned by ledger_complete; only its shape is pinned here
        assert got == "transition_no_module_status:rejected"
    else:
        assert got == code


# --- check 1 ------------------------------------------------------------------------------------------------------


def test_a_balanced_table_is_proven_and_lists_counts_by_code_only() -> None:
    reports = [_report(exceptions=[_exc("row-secret-1", "ra"), _exc("row-secret-2", "rb")])]
    section = _census(reports)
    (entry,) = section["entries"]
    assert entry["source_rows"] == 5 and entry["imported"] == 3 and entry["refused_rows"] == 2
    assert entry["refused"] == {"ra": 1, "rb": 1}
    assert entry["check1_balanced"] and entry["snapshot_count_agrees"]
    assert section["proven"] is True and section["mode"] == "apply"
    assert "row-secret" not in repr(section)  # keys are digested by the gate, never listed here


def test_a_row_refused_for_two_reasons_is_one_refused_row() -> None:
    reports = [_report(written=4, exceptions=[_exc("k1", "ra"), _exc("k1", "rb")])]
    section = _census(reports, destination_after={DST: 4})
    (entry,) = section["entries"]
    assert entry["refused_rows"] == 1 and entry["check1_balanced"]


def test_a_landed_row_with_a_lost_link_is_imported_not_refused() -> None:
    reports = [_report(read=5, written=5, exceptions=[_exc("k1", "deferred", landed=True)])]
    section = _census(reports, destination_after={DST: 5})
    (entry,) = section["entries"]
    assert entry["landed_with_defect"] == 1 and entry["refused_rows"] == 0 and entry["imported"] == 5
    assert entry["check1_balanced"] and section["proven"]


def test_excluded_rows_balance_by_kind() -> None:
    report = _report(
        read=1,
        written=1,
        source_total=9,
        exceptions=[_exc("undated")],
        sub_origin_excluded=2,
        history_cutoff_excluded=3,
        history_cutoff_straddle_excluded=1,
        history_cutoff_unit_refused=1,
    )
    section = _census([report], snapshot={SRC: 9}, destination_after={DST: 1})
    (entry,) = section["entries"]
    assert entry["excluded"] == {"sub_origin": 2, "history_cutoff": 3, "straddle": 1, "unbalanced_unit": 1}
    assert entry["check1_balanced"] and section["proven"]  # 1 imported + 7 excluded + 1 refused = 9


def test_an_unbalanced_table_is_named_and_never_proven() -> None:
    section = _census([_report(written=2, exceptions=[_exc("k1")])])  # 2 + 1 refused != 5
    assert section["failures"]["check1_unbalanced"] == [f"{SRC} -> {DST}"]
    assert section["proven"] is False


def test_a_source_error_or_a_missing_count_is_never_balanced() -> None:
    assert _census([_report(source_error="source_row_refusal_census_unreadable")])["proven"] is False
    assert _census([_report(source_total=None)])["proven"] is False


def test_the_separate_snapshot_count_must_agree_with_the_spec_count() -> None:
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], snapshot={SRC: 6})
    assert section["failures"]["snapshot_count_disagrees"] == [f"{SRC} -> {DST}"]
    assert section["proven"] is False


def test_a_dry_run_reports_the_numbers_but_is_never_proven() -> None:
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], apply=False)
    assert section["entries"][0]["check1_balanced"] is True
    assert section["entries"][0]["imported_is_measured"] is False
    assert section["mode"] == "dry_run" and section["proven"] is False
    assert section["failures"]["dry_run_never_proven"] is True


# --- check 2 ------------------------------------------------------------------------------------------------------


def test_the_destination_is_counted_independently() -> None:
    reports = [_report(exceptions=[_exc("k1"), _exc("k2")])]
    assert _census(reports, destination_after={DST: 4})["failures"]["check2_unbalanced"] == [DST]
    assert _census(reports, destination_after={DST: 3})["proven"] is True
    assert _census(reports, destination_after={DST: None})["proven"] is False
    assert _census(reports, destination_before=None, destination_after=None)["proven"] is False


def test_minted_rows_and_every_spec_of_a_table_are_added() -> None:
    other = _report(source="main.more_invoices", read=2, written=2, source_total=2)
    reports = [_report(exceptions=[_exc("k1"), _exc("k2")]), other]
    section = _census(
        reports,
        snapshot={SRC: 5, "main.more_invoices": 2},
        destination_before={DST: 0, "mod_tax.tax_rules": 0},
        destination_after={DST: 5, "mod_tax.tax_rules": 6},
        minted={"mod_tax.tax_rules": 6},
    )
    rows = {r["destination_table"]: r for r in section["destination_tables"]}
    assert rows[DST]["imported"] == 5 and rows[DST]["balanced"]
    assert rows["mod_tax.tax_rules"]["minted"] == 6 and rows["mod_tax.tax_rules"]["balanced"]
    assert section["proven"] is True


def test_an_unresolved_mint_table_cannot_prove() -> None:
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], unresolved_mint_tables=["some_table"])
    assert section["proven"] is False and section["failures"]["unresolved_mint_tables"] == ["some_table"]


# --- every snapshot table has a disposition ---------------------------------------------------------------------------


def test_every_snapshot_table_is_listed_and_a_non_empty_unread_table_must_be_ruled() -> None:
    snapshot = {
        SRC: 5,
        "main.designation": 4,  # named for a module, no pairing: a gate family, not a disposition
        "main.employee_loan": 3,
        "main.alembic_version": 1,  # technical bookkeeping: explicit disposition, no ruling needed
        "main.old_thing": 2,  # in no list at all: also a gate family (unnamed)
        "main.empty_thing": 0,
        "main.empty_named": 0,
    }
    named = {"designation": "people", "employee_loan": "people", "empty_named": "people"}
    section = _census(
        [_report(exceptions=[_exc("k1"), _exc("k2")])],
        snapshot=snapshot,
        named_tables=named,
    )
    by_table = {u["source_table"]: u for u in section["unpaired_tables"]}
    assert set(by_table) == set(snapshot) - {SRC}
    assert by_table["main.designation"]["disposition"] == "table_not_imported:named"
    assert by_table["main.designation"]["module"] == "people"
    assert by_table["main.alembic_version"]["disposition"] == "technical"
    assert by_table["main.old_thing"]["disposition"] == "table_not_imported:unnamed"
    assert by_table["main.empty_thing"]["disposition"] == "empty"
    assert by_table["main.empty_named"]["disposition"] == "empty"
    assert section["snapshot_tables"] == 7 and section["snapshot_rows"] == 15
    assert section["unpaired_rows_named_not_imported"] == 7 and section["unpaired_rows_unnamed_not_imported"] == 2
    # The census itself is provable (arithmetic holds, every table accounted for); acceptance needs the rulings
    assert section["proven"] is True and section["failures"]["ambiguous_non_empty_tables"] == []


def test_alembic_version_is_the_explicit_technical_table() -> None:
    assert set(census.TECHNICAL_TABLES) == {"alembic_version"}


def test_an_unreadable_snapshot_count_cannot_prove() -> None:
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], snapshot={SRC: 5, "main.other": None})
    assert section["failures"]["unreadable_counts"] == ["main.other"] and section["proven"] is False


def test_an_ambiguous_source_prevents_proof() -> None:
    section = _census(
        [_report(exceptions=[_exc("k1"), _exc("k2")])],
        snapshot={SRC: 5, "main.twin": 3},
        named_tables={"twin": "people"},
        ambiguous_sources=["twin"],
    )
    assert section["failures"]["ambiguous_non_empty_tables"] == ["main.twin"]
    assert section["proven"] is False


def test_missing_sources_and_mint_steps_are_reported_for_the_gate() -> None:
    steps = census.mint_step_summary(
        [
            SimpleNamespace(step="payee_bank_instructions", refused="text", blockers=["a", "b"], excluded_sub_origin=4),
            SimpleNamespace(step="tax_rules", refused=None, blockers=[], excluded_sub_origin=0),
        ]
    )
    assert steps == [
        {"step": "payee_bank_instructions", "refused": True, "blockers": 2, "excluded_sub_origin": 4},
        {"step": "tax_rules", "refused": False, "blockers": 0, "excluded_sub_origin": 0},
    ]
    section = _census(
        [_report(exceptions=[_exc("k1"), _exc("k2")])],
        missing_sources=["public.cash_advance", "public.cash_advance"],
        mint_steps=steps,
    )
    assert section["missing_sources"] == ["public.cash_advance"] and section["mint_steps"] == steps
    assert "text" not in repr(section["mint_steps"])  # never the refusal text


def test_a_skipped_spec_is_listed_with_its_rows_and_reason() -> None:
    skipped = census.SkippedSpec("main.docs", "mod_documents.documents", census.SKIPPED_NON_EXECUTABLE)
    section = _census(
        [_report(exceptions=[_exc("k1"), _exc("k2")])],
        snapshot={SRC: 5, "main.docs": 7},
        skipped=[skipped],
        generated_destinations=["mod_banking.match_policies"],
    )
    entry = next(e for e in section["entries"] if e["source_table"] == "main.docs")
    assert entry["disposition"] == "skipped" and entry["imported"] == 0 and entry["source_rows"] == 7
    assert entry["reason_code"] == "spec_skipped:non_executable"
    assert section["generated_destinations"] == ["mod_banking.match_policies"]
    assert section["proven"] is True  # skipped tables are named; the gate decides whether they are allowed


def test_the_real_named_table_list_is_used_by_default() -> None:
    named = census.named_table_dispositions()
    assert named["employee"] == "people" and len(named) > 300


def test_classify_skipped_names_the_reason_by_identity() -> None:
    def spec(name, *, executable=True, refusal=None):
        return SimpleNamespace(
            source_table=f"main.{name}",
            destination_table=f"dest.{name}",
            executable=executable,
            source_row_refusal=refusal,
        )

    ran, blocked, broken, unsupplied = spec("ran"), spec("blocked"), spec("broken", executable=False), spec("unsup")
    skipped = census.classify_skipped([ran, blocked, broken, unsupplied], [ran], [blocked])
    assert {s.destination_table: s.reason for s in skipped} == {
        "dest.blocked": census.SKIPPED_PARENT_NOT_IMPORTED,
        "dest.broken": census.SKIPPED_NON_EXECUTABLE,
        "dest.unsup": census.SKIPPED_UNSUPPLIED,
    }


# --- attributing exceptions ---------------------------------------------------------------------------------------


def test_transition_exceptions_are_landed_unless_their_spec_refused_the_row() -> None:
    report = _report(exceptions=[_exc("refused"), _exc("defect", landed=True)])
    outcome = SimpleNamespace(
        destination_table=DST,
        exceptions=[_exc("refused", "t1"), _exc("fine", "t2")],
    )
    attributed = census.attribute_exceptions([report], [outcome])
    assert [(a.source_key, a.landed, a.origin) for a in attributed] == [
        ("refused", False, "spec"),
        ("defect", True, "spec"),
        ("refused", False, "transition"),  # the same row was refused by its spec: not a landed row
        ("fine", True, "transition"),
    ]
    assert {a.destination_table for a in attributed} == {DST}


# --- destination and snapshot counting (SQLite) ------------------------------------------------------------


def test_resolve_destination_name() -> None:
    keys = ["tenants", "mod_tax.tax_rules", "mod_a.twin", "mod_b.twin"]
    assert census.resolve_destination_name("mod_tax.tax_rules", keys) == "mod_tax.tax_rules"
    assert census.resolve_destination_name("tenants", keys) == "tenants"
    assert census.resolve_destination_name("tax_rules", keys) == "mod_tax.tax_rules"
    assert census.resolve_destination_name("twin", keys) is None  # two candidates
    assert census.resolve_destination_name("mod_x.tax_rules", keys) is None  # a qualified name must match exactly
    assert census.resolve_destination_name("nothing", keys) is None


def test_destination_counts_scope_by_tenant_and_treat_a_missing_table_as_empty() -> None:
    engine = sa.create_engine("sqlite://")
    meta = sa.MetaData()
    scoped = sa.Table("scoped", meta, sa.Column("id", sa.String), sa.Column("tenant_id", sa.String))
    whole = sa.Table("whole", meta, sa.Column("id", sa.String))
    absent = sa.Table("absent", meta, sa.Column("id", sa.String))
    with engine.begin() as c:
        scoped.create(c)
        whole.create(c)
        c.execute(sa.insert(scoped), [{"id": "1", "tenant_id": "t"}, {"id": "2", "tenant_id": "u"}])
        c.execute(sa.insert(whole), [{"id": "1"}, {"id": "2"}, {"id": "3"}])
    tables = {"scoped": scoped, "whole": whole, "absent": absent}
    with engine.connect() as c:
        got = census.destination_counts(c, tables, ["scoped", "whole", "absent", "unknown"], "t")
    assert got == {"scoped": 1, "whole": 3, "absent": 0, "unknown": None}


def test_snapshot_counts_lists_every_base_table(tmp_path: Path) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'snap.db'}")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE alpha (id TEXT)"))
        c.execute(sa.text("CREATE TABLE beta (id TEXT)"))
        c.execute(sa.text("INSERT INTO alpha VALUES ('1'), ('2')"))
        c.execute(sa.text("CREATE VIEW v_alpha AS SELECT * FROM alpha"))
    with engine.connect() as c:
        assert census.snapshot_counts(c) == {"main.alpha": 2, "main.beta": 0}


# --- the mint tally ---------------------------------------------------------------------------------------------------


def test_mint_target_tables_are_exactly_the_tables_the_steps_insert_into() -> None:
    source = Path(minting.__file__).read_text()
    inserted = set(re.findall(r'_insert\(dest, "([A-Za-z0-9_.]+)"', source))
    assert inserted == set(minting.MINT_TARGET_TABLES)


def _tenants_conn() -> sa.Connection:
    conn = sa.create_engine("sqlite://").connect()
    conn.execute(sa.text("CREATE TABLE tenants (id TEXT)"))
    return conn


def test_a_mint_step_reports_the_rows_it_inserted_per_table(monkeypatch: pytest.MonkeyPatch) -> None:
    def step(_source, dest, _ctx):
        minting._insert(dest, "tenants", [{"id": "a"}, {"id": "b"}])
        return minting.MintResult("fake", created=2)

    monkeypatch.setattr(minting, "MINT_STEPS", (("fake", step),))
    with _tenants_conn() as conn:
        result = minting.run_mint_step("fake", conn, conn, minting.MintContext(tenant_id=None))
        assert result.tables == {"tenants": 2}
        assert minting._TALLY_KEY not in conn.info  # a step never leaves its tally behind


def test_a_refused_mint_step_reports_no_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    def step(_source, dest, _ctx):
        minting._insert(dest, "tenants", [{"id": "a"}])
        raise minting.MintRefusal("nope")

    monkeypatch.setattr(minting, "MINT_STEPS", (("fake", step),))
    with _tenants_conn() as conn:
        result = minting.run_mint_step("fake", conn, conn, minting.MintContext(tenant_id=None))
        assert result.refused == "nope" and result.tables == {}
        assert conn.execute(sa.text("SELECT count(*) FROM tenants")).scalar() == 0  # the savepoint rolled back


def test_mint_tables_sum_per_destination_key_and_name_the_unresolved() -> None:
    results = [
        SimpleNamespace(tables={"tenants": 1, "mod_tax.tax_rules": 6}),
        SimpleNamespace(tables={"mod_tax.tax_rules": 0, "mystery": 2}),
    ]
    minted, unresolved = census.mint_tables(results, ["tenants", "mod_tax.tax_rules"])
    assert minted == {"tenants": 1, "mod_tax.tax_rules": 6} and unresolved == ["mystery"]


def test_receipt_gets_landed_on_every_exception() -> None:
    """L-3: the receipt's exception entries carry `landed` (and their destination table)."""

    from erp_v2.importer import cli

    source = Path(cli.__file__).read_text()
    assert '"landed": e.landed' in source and '"destination_table": e.destination_table' in source


# --- importer fix 3: superseded projection tables and counted assumptions -------------------------------------------


def test_the_kernel_party_projection_tables_are_listed_as_superseded_not_unread() -> None:
    # Design M4: public.parties / public.party_persons are rebuilt from public.people. They stay in the snapshot, so
    # the census lists them with an explicit disposition (and no gate family), by exact name only.
    snapshot = {SRC: 5, "public.parties": 578, "public.party_persons": 578, "other.parties": 4}
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], snapshot=snapshot, named_tables={})
    by_table = {u["source_table"]: u for u in section["unpaired_tables"]}
    assert by_table["public.parties"]["disposition"] == census.SUPERSEDED_DISPOSITION
    assert by_table["public.party_persons"]["disposition"] == census.SUPERSEDED_DISPOSITION
    assert "public.people" in by_table["public.parties"]["module"]
    # another schema's table of the same name is not covered by the explicit disposition
    assert by_table["other.parties"]["disposition"] == "table_not_imported:unnamed"
    assert section["unpaired_rows_unnamed_not_imported"] == 4 and section["unpaired_rows_named_not_imported"] == 0


def test_collect_assumptions_lists_every_counted_assumption_and_never_the_evidence_count() -> None:
    mints = [
        SimpleNamespace(
            step="vehicle_assets",
            details={"vehicle_asset_minted": 23, "vehicle_asset_serial_withheld_duplicate_vin": 0},
        ),
        SimpleNamespace(step="payee_bank_instructions", details={"migrated": 9}),  # named: counts, not assumptions
        SimpleNamespace(step="tax_rules", details={"anything": 4}),  # unregistered: listed, never skipped (L-1)
    ]
    found = census.collect_assumptions(
        {
            "asset_condition": {
                "asset_condition_from_evidence": 5,
                "asset_condition_assumed_good": 1107,
                "asset_condition_assumed_damaged": 16,
            },
            "unregistered_map": {"made_up_choice": 2},
        },
        mints,
        {"fa.asset": 1123, "fa.vehicle": 23},  # the snapshot's own table names (L-2)
    )
    assert found == [
        {
            "code": "asset_condition_assumed_damaged",
            "source_table": "fa.asset",
            "destination_table": "mod_assets.assets",
            "count": 16,
        },
        {
            "code": "asset_condition_assumed_good",
            "source_table": "fa.asset",
            "destination_table": "mod_assets.assets",
            "count": 1107,
        },
        # an assumption nobody wired still reaches the gate, against a placeholder table
        {"code": "made_up_choice", "source_table": "map:unregistered_map", "destination_table": "-", "count": 2},
        {
            "code": "vehicle_asset_minted",
            "source_table": "fa.vehicle",
            "destination_table": "mod_assets.assets",
            "count": 23,
        },
        {"code": "anything", "source_table": "mint:tax_rules", "destination_table": "-", "count": 4},
    ]
    assert census.collect_assumptions({}, []) == []


def test_the_census_carries_the_assumptions() -> None:
    assumed = [
        {"code": "b", "source_table": "public.asset", "destination_table": "x", "count": 1},
        {"code": "a", "source_table": "public.asset", "destination_table": "x", "count": 2},
    ]
    section = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], assumptions=assumed)
    assert [a["code"] for a in section["assumptions"]] == ["a", "b"]
    assert _census([_report(exceptions=[_exc("k1"), _exc("k2")])])["assumptions"] == []


def _superseded_snapshot() -> dict[str, int | None]:
    return {SRC: 5, "public.parties": 600, "public.party_persons": 600, "public.people": 600}


def test_a_superseded_table_carries_its_orphan_count_and_an_unchecked_one_cannot_prove() -> None:
    both = {"public.parties": 0, "public.party_persons": 0}
    section = _census(
        [_report(exceptions=[_exc("k1"), _exc("k2")])], snapshot=_superseded_snapshot(), superseded_orphans=both
    )
    by_table = {u["source_table"]: u for u in section["unpaired_tables"]}
    assert by_table["public.parties"]["orphans"] == 0 and section["proven"] is True
    unchecked = _census([_report(exceptions=[_exc("k1"), _exc("k2")])], snapshot=_superseded_snapshot())
    assert unchecked["proven"] is False
    assert set(unchecked["failures"]["unreadable_counts"]) == {"public.parties", "public.party_persons"}


def test_superseded_orphans_counts_party_rows_without_a_person() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE parties (id TEXT, party_type TEXT)"))
        c.execute(sa.text("CREATE TABLE party_persons (party_id TEXT)"))
        c.execute(sa.text("CREATE TABLE people (id TEXT)"))
        c.execute(sa.text("INSERT INTO people VALUES ('p1')"))
        c.execute(sa.text("INSERT INTO parties VALUES ('p1','person'), ('p2','person'), ('o1','organization')"))
        c.execute(sa.text("INSERT INTO party_persons VALUES ('p1'), ('p3')"))
    saved = dict(census.SUPERSEDED_TABLES)
    try:
        # the superseded names are exact snapshot names; SQLite's own schema is `main`
        census.SUPERSEDED_TABLES = {"main.parties": "x", "main.party_persons": "x"}  # type: ignore[misc]
        snapshot = {"main.parties": 3, "main.party_persons": 2, "main.people": 1}
        with engine.connect() as c:
            # Addendum 1 N-1: no party-type filter, so the organisation party `o1` is an orphan too
            assert census.superseded_orphans(c, snapshot) == {"main.parties": 2, "main.party_persons": 1}
            assert census.superseded_orphans(c, {"main.parties": 3, "main.party_persons": 2}) == {
                "main.parties": None,
                "main.party_persons": None,
            }  # no people table: unreadable, never "0"
    finally:
        census.SUPERSEDED_TABLES = saved  # type: ignore[misc]
