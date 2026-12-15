"""Operator CLI: census receipt, manifest binding, execute locks."""

from __future__ import annotations

import json

import pytest

from erp_v2.importer.cli import main
from erp_v2.importer.snapshot import ManifestError, SnapshotManifest

GOOD = {
    "snapshot_sha256": "a" * 64,
    "source_database": "legacy_snapshot_20261108",
    "destination_database": "erp_v2_candidate",
    "candidate_revision": "deadbeef",
    "tenant_extent": ["11111111-1111-1111-1111-111111111111"],
}


def _manifest(tmp_path, payload=GOOD):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(payload))
    return path


def test_census_receipt(tmp_path) -> None:
    receipt = tmp_path / "r.json"
    assert main(["census", "--receipt", str(receipt)]) == 0
    data = json.loads(receipt.read_text())
    assert data["legacy_tables_named"] == 426
    assert "e2_0041_ar_opening_hold_admissions" in data["destination_heads"]
    assert data["pairings_total"] > 100


def test_manifest_validation(tmp_path) -> None:
    assert SnapshotManifest.load(_manifest(tmp_path)).tenant_extent
    bad = dict(GOOD, snapshot_sha256="xyz")
    with pytest.raises(ManifestError):
        SnapshotManifest.load(_manifest(tmp_path, bad))
    same = dict(GOOD, destination_database=GOOD["source_database"])
    with pytest.raises(ManifestError, match="differ"):
        SnapshotManifest.load(_manifest(tmp_path, same))


def test_plan_without_source_dsn_is_pairings_only(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("LEGACY_DATABASE_URL", raising=False)
    receipt = tmp_path / "r.json"
    code = main(["plan", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt)])
    assert code == 0
    data = json.loads(receipt.read_text())
    assert data["manifest"]["snapshot_sha256"] == "a" * 64
    assert "pairings-only" in data["mode"]


def test_execute_is_triple_locked(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("ERP_IMPORT_APPROVED", raising=False)
    assert (
        main(
            [
                "execute",
                "--manifest",
                str(_manifest(tmp_path)),
                "--receipt",
                str(tmp_path / "r.json"),
            ]
        )
        == 2
    )
    assert main(["execute", "--receipt", str(tmp_path / "r.json")]) == 2


def test_billing_plan_receipt(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ERP_SELLER_LEGAL_NAME", "Dotmac Ltd")
    monkeypatch.setenv("ERP_SELLER_ADDRESS_LINE", "1 Harbour Rd")
    invoices = tmp_path / "inv.json"
    invoices.write_text(
        json.dumps(
            [
                {
                    "invoice_id": "inv-1",
                    "invoice_number": "INV-1",
                    "customer_key": "cust-1",
                    "customer_legal_name": "Customer Ltd",
                    "customer_address_line": "2 Way",
                    "invoice_date": "2026-01-05T00:00:00+00:00",
                    "due_date": "2026-02-04",
                    "currency_code": "NGN",
                    "subtotal": "930.23",
                    "tax_amount": "69.77",
                    "tax_treatments": [["standard_rated", "0.075"]],  # a taxed invoice names its treatment and rate
                    "total_amount": "1000.00",
                    "status": "posted",
                    "dotmac_sub_id": None,
                    "splynx_id": None,
                    "customer_dotmac_sub_id": None,
                },
                {
                    "invoice_id": "sub-1",
                    "invoice_number": "S-1",
                    "customer_key": "cust-1",
                    "invoice_date": "2026-01-05T00:00:00+00:00",
                    "currency_code": "NGN",
                    "total_amount": "500.00",
                    "status": "posted",
                    "dotmac_sub_id": "sub-ext-1",
                    "splynx_id": None,
                    "customer_dotmac_sub_id": None,
                },
            ]
        )
    )
    receipt = tmp_path / "r.json"
    code = main(
        [
            "billing-plan",
            "--manifest",
            str(_manifest(tmp_path)),
            "--invoices-json",
            str(invoices),
            "--source-account-key",
            "cust-1",
            "--account-id",
            "22222222-2222-2222-2222-222222222222",
            "--receipt",
            str(receipt),
        ]
    )
    assert code == 0
    data = json.loads(receipt.read_text())
    # F1 reversed (v1677): the Sub-origin invoice is translated like any other; origin is provenance only.
    assert data["items"] == 2 and data["open_ar_minor"] == 150000
    assert "sub_origin_exclusions" not in data
    assert data["census"]["carryable"] is True and data["census"]["invoices"] == 2


def test_reflected_plan_survives_forbidden_runtime_env_names(tmp_path) -> None:
    """Regression (Gate 4 rehearsal): the CLI's default DSN env
    names are exactly the ones the runtime binding forbids; the CLI
    must take them out of the environment before importing the
    assembly, or every reflected plan/execute crashes."""

    import json as _json
    import os as _os
    import subprocess as _sp
    import sys as _sys

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        _json.dumps(
            {
                "snapshot_sha256": "a" * 64,
                "source_database": "legacy",
                "destination_database": "dest",
                "candidate_revision": "test",
                "tenant_extent": ["00000000-0000-0000-0000-000000000001"],
            }
        )
    )
    receipt = tmp_path / "receipt.json"
    env = {
        **_os.environ,
        "LEGACY_DATABASE_URL": "sqlite://",
        "MIGRATION_DATABASE_URL": "sqlite://",
    }
    env.pop("DATABASE_URL", None)
    proc = _sp.run(  # noqa: S603
        [
            _sys.executable,
            "-m",
            "erp_v2.importer",
            "plan",
            "--manifest",
            str(manifest),
            "--receipt",
            str(receipt),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    # exit 3: the sqlite stand-in destination has no tables, so the F23 guard honestly reports "not checked"
    assert proc.returncode == 3, proc.stderr[-2000:]
    payload = _json.loads(receipt.read_text())
    assert payload["destination_guard"]["refusal"] == "import_guard_incomplete"
    assert payload["mode"] == "reflected"
    assert payload["source_resolution"]["missing"], "empty sqlite must report missing sources"


def test_execute_run_constants_declared_supply() -> None:
    import argparse as _ap

    from erp_v2.importer.cli import _execute_run_constants
    from erp_v2.importer.snapshot import SnapshotManifest

    manifest = SnapshotManifest(
        snapshot_sha256="a" * 64,
        source_database="legacy",
        destination_database="dest",
        candidate_revision="rev1",
        tenant_extent=("00000000-0000-0000-0000-000000000001",),
    )
    args = _ap.Namespace(minor_units=2, source_owner="legacy-erp", source_version=None)
    constants = _execute_run_constants(args, manifest)
    assert constants["tenant_id"] == "00000000000000000000000000000001"  # CHAR(32) hex
    assert constants["minor_units"] == 2
    assert constants["source_owner"] == "legacy-erp"
    assert constants["source_version"] == "rev1"
    assert "created_by_id" not in constants  # no actor env in test process


def test_execute_apply_commits_per_spec(tmp_path, monkeypatch) -> None:
    """Regression (Gate 4): --apply commits per spec; wrapping the
    destination in engine.begin() made the first per-spec commit
    close the transaction context and every later statement raise
    'Can't operate on closed transaction inside context manager'.
    """
    import sqlalchemy as sa

    from erp_v2.importer import cli
    from erp_v2.importer.spec import DestinationColumn, build_spec

    src_path, dst_path = tmp_path / "src.db", tmp_path / "dst.db"
    src = sa.create_engine(f"sqlite:///{src_path}")
    dst = sa.create_engine(f"sqlite:///{dst_path}")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE widgets (widget_id TEXT, name TEXT)"))
        c.execute(sa.text("INSERT INTO widgets VALUES ('w1','One'), ('w2','Two')"))
        c.execute(sa.text("CREATE TABLE gadgets (gadget_id TEXT, name TEXT)"))
        c.execute(sa.text("INSERT INTO gadgets VALUES ('g1','Gizmo')"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE widgets_out (id TEXT, name TEXT)"))
        c.execute(sa.text("CREATE TABLE gadgets_out (id TEXT, name TEXT)"))

    def _spec(src_name, dst_name, pk):
        return build_spec(
            source_table=src_name,
            destination_table=dst_name,
            source_columns=(pk, "name"),
            destination_columns=(
                DestinationColumn("id", nullable=False, has_default=False),
                DestinationColumn("name", nullable=False, has_default=False),
            ),
            renames={"id": pk},
        )

    specs = (_spec("widgets", "widgets_out", "widget_id"), _spec("gadgets", "gadgets_out", "gadget_id"))
    monkeypatch.setattr(
        cli,
        "_resolve_sources",
        lambda engine, pairings: ({"widgets", "gadgets"}, {}, {}, ()),
    )
    monkeypatch.setattr(cli, "build_specs", lambda present, cols, dest: (specs, ()))
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("LEGACY_DATABASE_URL", f"sqlite:///{src_path}")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{dst_path}")
    receipt = tmp_path / "r.json"
    code = main(["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt), "--apply"])
    assert code == 0
    data = json.loads(receipt.read_text())
    assert data["written"] == 3 and data["dry_run"] is False
    with dst.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM widgets_out")).scalar() == 2
        assert c.execute(sa.text("SELECT count(*) FROM gadgets_out")).scalar() == 1


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("shape", ["populated", "empty", "missing", "ambiguous", "unreadable"])
def test_execute_payment_refusal_receipt_and_exit_code(tmp_path, monkeypatch, apply, shape):
    from dataclasses import replace

    import sqlalchemy as sa

    from erp_v2.importer import cli
    from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

    source_path, dest_path = tmp_path / "src.db", tmp_path / "dest.db"
    source_url, dest_url = f"sqlite:///{source_path}", f"sqlite:///{dest_path}"
    source = sa.create_engine(source_url)
    with source.begin() as s:
        if shape not in ("missing", "ambiguous"):
            key = "wrong_key" if shape == "unreadable" else "payment_id"
            s.execute(sa.text(f"CREATE TABLE supplier_payment ({key} TEXT)"))
            if shape == "populated":
                s.execute(sa.text("INSERT INTO supplier_payment VALUES ('p1'), ('p2')"))
    payment = next(p for p in ALL_WAVE_PAIRINGS if p.source == "public.supplier_payment")
    payment = replace(payment, destination="settlement_observations")
    monkeypatch.setattr(cli, "_ALL_PAIRINGS", (payment,))
    table = sa.Table("settlement_observations", sa.MetaData(), sa.Column("id", sa.String))
    monkeypatch.setattr(cli, "_destination_tables", lambda: {payment.destination: table})
    monkeypatch.setattr(cli, "run_transitions", lambda *args, **kwargs: ())
    monkeypatch.setattr(cli, "_sub_origin_receipt", lambda *args: {"incomplete": []})
    if shape == "ambiguous":
        # Source reflection reports multiple holders, rather than choosing
        # either. Exercise CLI completion with the actual resolver's shape.
        monkeypatch.setattr(
            cli,
            "_resolve_sources",
            lambda *args: ((), {}, {"ambiguous": [payment.source], "refusal_sources_incomplete": [payment.source]}, ()),
        )
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("LEGACY_DATABASE_URL", source_url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", dest_url)
    receipt_path = tmp_path / "refusal.json"
    argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt_path)]
    if apply:
        argv.append("--apply")
    assert main(argv) == (0 if shape == "empty" else 3)
    receipt = json.loads(receipt_path.read_text())
    assert receipt["complete"] is (shape == "empty")
    # DR11 A regression: ``complete`` is unchanged, and a run with no ledger family is never ledger-complete
    assert receipt["ledger_complete"] is False and receipt["ledger_checks"]["ledger_reports_present"] is False
    assert len(receipt["exceptions_sha256"]) == 64
    from erp_v2.importer.ledger_complete import exceptions_sha256_from_receipt

    assert exceptions_sha256_from_receipt(receipt) == receipt["exceptions_sha256"]  # the parser's recompute agrees
    assert receipt["written"] == 0
    assert receipt["read"] == (2 if shape == "populated" else 0)
    if shape == "populated":
        assert {e["source_key"] for e in receipt["exceptions"]} == {"p1", "p2"}
        assert {e["reason"] for e in receipt["exceptions"]} == {"historical_ap_payment_not_settlement_evidence"}
    if shape == "unreadable":
        assert receipt["source_row_refusals"][0]["source_error"] == "source_row_refusal_census_unreadable"
    if shape in ("missing", "ambiguous"):
        assert receipt["source_resolution"]["refusal_sources_incomplete"] == [payment.source]


def test_billing_preflight_sub_origin_partition_is_translated_not_skipped(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ERP_SELLER_LEGAL_NAME", "Dotmac Ltd")
    monkeypatch.setenv("ERP_SELLER_ADDRESS_LINE", "1 Harbour Rd")
    invoices = tmp_path / "inv.json"
    invoices.write_text(
        json.dumps(
            [
                {
                    "invoice_id": "sub-1",
                    "invoice_number": "S-1",
                    "customer_key": "cust-1",
                    "customer_legal_name": "Customer Ltd",
                    "customer_address_line": "2 Way",
                    "invoice_date": "2026-01-05T00:00:00+00:00",
                    "currency_code": "NGN",
                    "total_amount": "500.00",
                    "status": "posted",
                    "dotmac_sub_id": "sub-ext-1",
                    "splynx_id": None,
                    "customer_dotmac_sub_id": None,
                }
            ]
        )
    )
    receipt = tmp_path / "r.json"
    code = main(
        [
            "billing-preflight",
            "--manifest",
            str(_manifest(tmp_path)),
            "--invoices-json",
            str(invoices),
            "--source-account-key",
            "cust-1",
            "--account-id",
            "22222222-2222-2222-2222-222222222222",
            "--expected-position-fingerprint",
            "fp",
            "--posting-watermark",
            "wm",
            "--migration-authority-ref",
            "ref",
            "--source-authority-ref",
            "ref",
            "--economic-cutoff",
            "2026-02-01T00:00:00+00:00",
            "--recorded-cutoff",
            "2026-02-01T00:00:00+00:00",
            "--source-schema-heads",
            "h1",
            "--receipt",
            str(receipt),
        ]
    )
    assert code in (0, 3)  # importable depends on the verifier; the partition is NOT a no-op
    data = json.loads(receipt.read_text())
    assert "nothing_to_import" not in data and "sub_origin_exclusions" not in data
    assert data["census"]["carryable"] is True and data["census"]["items"] == 1


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("include_consumer", [False, True])
@pytest.mark.parametrize("producer_skip", ["unsupplied", "non_executable", "generated_stage_only"])
def test_execute_required_skips_cannot_hide_behind_successful_reports(
    tmp_path, monkeypatch, apply, include_consumer, producer_skip
):
    """A blocked item map must not erase PO exceptions into a green receipt.

    Without the consumer, the producer's own skip still makes the run
    incomplete. Generated/command pairings remain outside this batch.
    """
    import sqlalchemy as sa

    from erp_v2.importer import cli
    from erp_v2.importer.spec import TransformSpec
    from erp_v2.importer.wave2 import Pairing

    source_path, dest_path = tmp_path / "source.db", tmp_path / "destination.db"
    source_url, dest_url = f"sqlite:///{source_path}", f"sqlite:///{dest_path}"
    source_engine, dest_engine = sa.create_engine(source_url), sa.create_engine(dest_url)
    with source_engine.begin() as source:
        source.execute(sa.text("CREATE TABLE widgets (id TEXT)"))
        source.execute(sa.text("INSERT INTO widgets VALUES ('widget-1')"))
    with dest_engine.begin() as destination:
        destination.execute(sa.text("CREATE TABLE widgets_out (id TEXT)"))
    success = TransformSpec("widgets", "widgets_out", {"id": "id"}, (), ())
    producer = TransformSpec(
        "item",
        "mod_inventory.items",
        {"id": "id"},
        ("base_uom",) if producer_skip == "non_executable" else (),
        (),
        run_supplied=("created_by_id",) if producer_skip == "unsupplied" else (),
    )
    consumer = TransformSpec(
        "purchase_order_line",
        "mod_procurement.purchase_order_lines",
        {"id": "id", "item_ref": "item_ref"},
        (),
        (),
        lookups={"unit": ("inventory_item", "item_ref", "base_uom")},
    )
    specs = (success,)
    if producer_skip != "generated_stage_only":
        specs = ((consumer,) if include_consumer else ()) + (producer, success)
    generated = (Pairing("mod_example.command_owned", None),)
    monkeypatch.setattr(cli, "_resolve_sources", lambda *args: ((), {}, {}, ()))
    monkeypatch.setattr(cli, "_destination_tables", lambda: {})
    monkeypatch.setattr(cli, "build_specs", lambda *args: (specs, generated))
    monkeypatch.setattr(cli, "_sub_origin_receipt", lambda *args: {"incomplete": []})

    def transitions(source, destination, executed, **kwargs):
        assert executed == (success,)  # no financial/lifecycle mutations from skipped specs
        return ()

    monkeypatch.setattr(cli, "run_transitions", transitions)
    monkeypatch.delenv("ERP_ENROLMENT_ACTOR_ID", raising=False)
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("LEGACY_DATABASE_URL", source_url)
    monkeypatch.setenv("MIGRATION_DATABASE_URL", dest_url)
    receipt_path = tmp_path / "skipped.json"
    argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt_path)]
    if apply:
        argv.append("--apply")
    complete = producer_skip == "generated_stage_only"
    assert main(argv) == (0 if complete else 3)
    receipt = json.loads(receipt_path.read_text())
    assert receipt["complete"] is complete
    assert receipt["ledger_complete"] is False  # no ledger-family spec ran: never ledger-complete, whatever `complete`
    assert all(v is True or v is False for v in receipt["ledger_checks"].values())
    assert receipt["read"] == 1 and receipt["written"] == 1
    assert not receipt["exceptions"] and not receipt["enrolment_maps_built"]
    assert receipt["specs_skipped_non_executable"] == (
        [producer.destination_table] if producer_skip == "non_executable" else []
    )
    assert receipt["specs_skipped_unsupplied_run_constants"] == (
        [producer.destination_table] if producer_skip == "unsupplied" else []
    )
    assert receipt["specs_skipped_parent_not_imported"] == (
        [consumer.destination_table] if include_consumer and not complete else []
    )
    with dest_engine.connect() as destination:
        assert destination.execute(sa.text("SELECT count(*) FROM widgets_out")).scalar_one() == int(apply)
        assert sa.inspect(destination).get_table_names() == ["widgets_out"]


def test_every_mint_step_is_invoked_by_the_execute_path() -> None:
    """A MINT_STEPS entry nobody calls silently never runs (run g: functional_currency_settings)."""

    from erp_v2.importer import cli
    from erp_v2.importer.minting import MAP_MINTS, MINT_STEPS

    invoked = {*cli.EXECUTE_PRE_MINTS, *cli.EXECUTE_POST_MINTS, *MAP_MINTS.values()}
    assert {name for name, _fn in MINT_STEPS} == invoked
    # Tenants first; the functional currency FKs to tenants and precedes every spec.
    assert cli.EXECUTE_PRE_MINTS[:2] == ("kernel_tenants", "functional_currency_settings")
    assert not set(cli.EXECUTE_PRE_MINTS) & set(cli.EXECUTE_POST_MINTS)


@pytest.mark.parametrize("actor", [None, "", "  "])
def test_apply_refuses_legacy_voids_without_migration_actor_before_any_write(tmp_path, monkeypatch, capsys, actor):
    import sqlalchemy as sa

    from erp_v2.importer import cli
    from erp_v2.importer.spec import DestinationColumn, build_spec

    src_path, dst_path = tmp_path / "src.db", tmp_path / "dst.db"
    src, dst = sa.create_engine(f"sqlite:///{src_path}"), sa.create_engine(f"sqlite:///{dst_path}")
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE journal_entry (journal_entry_id TEXT, status TEXT)"))
        c.execute(sa.text("INSERT INTO journal_entry VALUES ('j1','VOID'), ('j2','POSTED')"))
        c.execute(sa.text("CREATE TABLE widgets (widget_id TEXT, name TEXT)"))
        c.execute(sa.text("INSERT INTO widgets VALUES ('w1','One')"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE widgets_out (id TEXT, name TEXT)"))
    cols = (
        DestinationColumn("id", nullable=False, has_default=False),
        DestinationColumn("name", nullable=False, has_default=False),
    )
    journal = build_spec(
        source_table="journal_entry",
        destination_table="mod_accounting.journal_entries",
        source_columns=("journal_entry_id", "status"),
        destination_columns=(cols[0], DestinationColumn("status", nullable=False, has_default=False)),
        renames={"id": "journal_entry_id"},
        constants={"status": "DRAFT"},
    )
    widgets = build_spec(
        source_table="widgets",
        destination_table="widgets_out",
        source_columns=("widget_id", "name"),
        destination_columns=cols,
        renames={"id": "widget_id"},
    )
    monkeypatch.setattr(cli, "_resolve_sources", lambda engine, pairings: ({"widgets"}, {}, {}, ()))
    monkeypatch.setattr(cli, "build_specs", lambda present, cols_, dest: ((widgets, journal), ()))
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("LEGACY_DATABASE_URL", f"sqlite:///{src_path}")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{dst_path}")
    if actor is None:
        monkeypatch.delenv("ERP_ENROLMENT_ACTOR_ID", raising=False)
    else:
        monkeypatch.setenv("ERP_ENROLMENT_ACTOR_ID", actor)
    receipt = tmp_path / "r.json"
    argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt)]

    assert main([*argv, "--apply"]) == 2
    assert "legacy_void_requires_migration_actor" in capsys.readouterr().err
    assert not receipt.exists()
    with dst.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM widgets_out")).scalar() == 0

    # Dry-run reports it instead of refusing.
    monkeypatch.setenv("LEGACY_DATABASE_URL", f"sqlite:///{src_path}")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{dst_path}")
    assert main(argv) in (0, 3)
    report = json.loads(receipt.read_text())["legacy_void_governance"]
    assert report == {
        "void_journals": 1,
        "migration_actor_missing": True,
        "refusal": "legacy_void_requires_migration_actor",
    }


def test_apply_refuses_when_legacy_void_count_query_fails_before_any_write(tmp_path, monkeypatch, capsys):
    import sqlalchemy as sa

    from erp_v2.importer import cli
    from erp_v2.importer.spec import DestinationColumn, build_spec

    src_path, dst_path = tmp_path / "src.db", tmp_path / "dst.db"
    src, dst = sa.create_engine(f"sqlite:///{src_path}"), sa.create_engine(f"sqlite:///{dst_path}")
    with src.begin() as c:  # no journal_entry table: the count query errors
        c.execute(sa.text("CREATE TABLE widgets (widget_id TEXT, name TEXT)"))
        c.execute(sa.text("INSERT INTO widgets VALUES ('w1','One')"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE widgets_out (id TEXT, name TEXT)"))
    cols = (
        DestinationColumn("id", nullable=False, has_default=False),
        DestinationColumn("name", nullable=False, has_default=False),
    )
    journal = build_spec(
        source_table="journal_entry",
        destination_table="mod_accounting.journal_entries",
        source_columns=("journal_entry_id",),
        destination_columns=(cols[0],),
        renames={"id": "journal_entry_id"},
    )
    widgets = build_spec(
        source_table="widgets",
        destination_table="widgets_out",
        source_columns=("widget_id", "name"),
        destination_columns=cols,
        renames={"id": "widget_id"},
    )
    monkeypatch.setattr(cli, "_resolve_sources", lambda engine, pairings: ({"widgets"}, {}, {}, ()))
    monkeypatch.setattr(cli, "build_specs", lambda present, cols_, dest: ((widgets, journal), ()))
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    monkeypatch.setenv("ERP_ENROLMENT_ACTOR_ID", "11111111-2222-3333-4444-555555555555")
    receipt = tmp_path / "r.json"
    argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt)]

    def env():
        monkeypatch.setenv("LEGACY_DATABASE_URL", f"sqlite:///{src_path}")
        monkeypatch.setenv("MIGRATION_DATABASE_URL", f"sqlite:///{dst_path}")

    env()
    assert main([*argv, "--apply"]) == 2
    assert "legacy_void_count_unavailable" in capsys.readouterr().err
    assert not receipt.exists()
    with dst.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM widgets_out")).scalar() == 0

    # Plan/dry-run report it: the count is None (unavailable), never 0.
    assert cli._legacy_void_journal_count(src, (), (widgets,)) == 0  # no journal spec: genuinely zero
    assert cli._legacy_void_journal_count(src, (), (widgets, journal)) is None
