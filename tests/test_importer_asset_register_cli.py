"""The asset register reconciliation as `execute` runs it (review R-6): the real command on SQLite stand-ins, with the
harness shape of test_importer_rejection_gate.py. The census, the gate and the ledger result are replaced by passing
ones first, so `accepted` can only turn false because of THIS check (with the stand-in tables it is already false)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from test_importer_rejection_gate import _manifest

from erp_v2.importer import asset_register, cli
from erp_v2.importer import census as table_census
from erp_v2.importer import rejection_gate as gate
from erp_v2.importer.cli import main
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

BALANCED: dict[str, Any] = {"ran": True, "balanced": True, "reason": None, "error": None, "findings": []}
UNBALANCED: dict[str, Any] = {
    "ran": True,
    "balanced": False,
    "reason": None,
    "error": None,
    "findings": [{"kind": "assignment_holder_differs", "scope": "", "count": 2}],
}


@pytest.fixture
def run_execute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source_url, dest_url = f"sqlite:///{tmp_path / 'src.db'}", f"sqlite:///{tmp_path / 'dest.db'}"
    with sa.create_engine(source_url).begin() as s:
        s.execute(sa.text("CREATE TABLE supplier_payment (payment_id TEXT)"))  # empty: nothing is refused or landed
    payment = replace(
        next(p for p in ALL_WAVE_PAIRINGS if p.source == "public.supplier_payment"),
        destination="settlement_observations",
    )
    table = sa.Table("settlement_observations", sa.MetaData(), sa.Column("id", sa.String))
    monkeypatch.setattr(cli, "_ALL_PAIRINGS", (payment,))
    monkeypatch.setattr(cli, "_destination_tables", lambda: {payment.destination: table})
    monkeypatch.setattr(cli, "run_transitions", lambda *args, **kwargs: ())
    monkeypatch.setattr(cli, "_sub_origin_receipt", lambda *args: {"incomplete": []})
    # a passing census, gate and ledger: only the reconciliation can turn `accepted` false
    monkeypatch.setattr(
        table_census,
        "build_table_census",
        lambda **kwargs: {"version": 1, "mode": "apply", "proven": True, "entries": []},
    )
    monkeypatch.setattr(gate, "collect_families", lambda *args, **kwargs: {})
    monkeypatch.setattr(gate, "evaluate", lambda *args, **kwargs: {"passed": True, "violations": []})
    monkeypatch.setattr(gate, "candidate_list", lambda *args, **kwargs: {"families": []})
    monkeypatch.setattr(cli, "ledger_complete", lambda checks: True)
    monkeypatch.setenv("ERP_IMPORT_APPROVED", "1")
    monkeypatch.setenv("ERP_IMPORT_APPLY_OK", "1")
    counter = iter(range(100))

    def run(*, apply: bool) -> dict[str, Any]:
        monkeypatch.setenv("LEGACY_DATABASE_URL", source_url)
        monkeypatch.setenv("MIGRATION_DATABASE_URL", dest_url)
        receipt = tmp_path / f"r{next(counter)}.json"
        argv = ["execute", "--manifest", str(_manifest(tmp_path)), "--receipt", str(receipt)]
        main([*argv, "--apply"] if apply else argv)
        assert receipt.exists(), "the receipt must be written whatever the reconciliation did"
        return json.loads(receipt.read_text())

    return run


def _fake(monkeypatch: pytest.MonkeyPatch, result: Any, calls: list[dict[str, Any]] | None = None) -> None:
    def receipt_section(source, destination, reports, tenant, *, dry_run=False):
        if calls is not None:
            calls.append({"tenant": tenant, "dry_run": dry_run, "reports": list(reports)})
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(asset_register, "receipt_section", receipt_section)


def test_an_apply_whose_reconciliation_balances_is_accepted_and_the_section_is_in_the_receipt(
    run_execute, monkeypatch
) -> None:
    calls: list[dict[str, Any]] = []
    _fake(monkeypatch, BALANCED, calls)
    receipt = run_execute(apply=True)
    assert receipt["asset_register_reconciliation"] == BALANCED
    assert receipt["complete"] is True  # the other tests' "complete is false" mean something only because of this
    assert receipt["accepted"] is True  # with the other results replaced by passing ones, nothing else blocks
    assert len(calls) == 1 and calls[0]["dry_run"] is False


def test_an_apply_whose_reconciliation_does_not_balance_is_neither_complete_nor_accepted(
    run_execute, monkeypatch
) -> None:
    _fake(monkeypatch, UNBALANCED)
    receipt = run_execute(apply=True)  # the receipt is written all the same
    assert receipt["asset_register_reconciliation"] == UNBALANCED
    assert receipt["complete"] is False and receipt["accepted"] is False


def test_an_apply_whose_section_says_neither_true_nor_false_is_blocked(run_execute, monkeypatch) -> None:
    skipped = {"ran": False, "balanced": None, "reason": "dry_run", "error": None, "findings": []}
    _fake(monkeypatch, skipped)
    receipt = run_execute(apply=True)  # on an apply only `balanced: true` passes
    assert receipt["complete"] is False and receipt["accepted"] is False


def test_a_reconciliation_that_raises_is_named_and_blocks_but_never_loses_the_receipt(run_execute, monkeypatch) -> None:
    _fake(monkeypatch, RuntimeError("private detail"))
    receipt = run_execute(apply=True)
    section = receipt["asset_register_reconciliation"]
    assert section["balanced"] is False and section["error"] == "RuntimeError"
    assert "private detail" not in json.dumps(receipt)
    assert receipt["complete"] is False and receipt["accepted"] is False


def test_the_real_function_that_raises_inside_is_also_named_and_blocks(run_execute, monkeypatch) -> None:
    # both register tables are stood in by the one report this run has, so the real function proceeds to compare
    monkeypatch.setattr(asset_register, "ASSET_TABLE", "settlement_observations")
    monkeypatch.setattr(asset_register, "ASSIGNMENT_TABLE", "settlement_observations")

    def boom(*args, **kwargs):
        raise sa.exc.OperationalError("select", {}, Exception("private detail"))

    monkeypatch.setattr(asset_register, "reconcile", boom)
    receipt = run_execute(apply=True)
    section = receipt["asset_register_reconciliation"]
    assert (section["ran"], section["balanced"], section["error"]) == (False, False, "OperationalError")
    assert receipt["accepted"] is False and "private detail" not in json.dumps(receipt)


def test_a_dry_run_says_it_was_skipped_never_a_pass_and_never_a_failure(run_execute, monkeypatch) -> None:
    monkeypatch.setattr(asset_register, "ASSET_TABLE", "settlement_observations")
    monkeypatch.setattr(asset_register, "ASSIGNMENT_TABLE", "settlement_observations")

    def must_not_compare(*args, **kwargs):
        raise AssertionError("a dry run writes no assets: there is nothing to compare")

    monkeypatch.setattr(asset_register, "reconcile", must_not_compare)
    dry = run_execute(apply=False)
    assert dry["asset_register_reconciliation"] == {
        "ran": False,
        "balanced": None,
        "reason": "dry_run",
        "error": None,
        "findings": [],
    }
    # `complete` is what it would be without the section at all
    _fake(monkeypatch, None)
    assert run_execute(apply=False)["complete"] == dry["complete"]
