"""R8 PR-4b structure guards (non-PG): who may write the late-item VAT state."""

from __future__ import annotations

import ast
from pathlib import Path

from route_support import ROOT

SRC = ROOT / "src" / "erp_v2"


def _rel(path: Path) -> str:
    return str(path.relative_to(SRC))


def _trees():
    for path in sorted(SRC.rglob("*.py")):
        yield path, ast.parse(path.read_text())


def _names(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            out.add(node.id)
        elif isinstance(node, ast.Attribute):
            out.add(node.attr)
        elif isinstance(node, ast.alias):
            out.add(node.name.split(".")[-1])
    return out


def _calls(tree: ast.AST, names: set[str]) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if called in names:
                return True
    return False


def test_only_the_release_time_module_writes_late_positions_evidence_and_the_closeout() -> None:
    allowed = {"holdings/late_vat.py", "billing_gl/models.py", "holdings/models.py", "billing_gl/vat_plan.py"}
    offenders = [
        _rel(p)
        for p, t in _trees()
        if (
            _calls(t, {"LateItemVat"})
            or {"ORIGIN_LATE", "KIND_LATE_VAT_CLOSEOUT", "late_closeout_document_id"} & _names(t)
        )
        and _rel(p) not in allowed
    ]
    # models define the constants; vat_plan.py only locks and reads (it never names ORIGIN_LATE: asserted below)
    assert offenders == []
    assert "ORIGIN_LATE" not in (SRC / "billing_gl" / "vat_plan.py").read_text()
    writers = [_rel(p) for p, t in _trees() if _calls(t, {"LateItemVat"})]
    assert writers == ["holdings/late_vat.py"]


def test_only_the_loader_writes_the_basis_tables() -> None:
    writers = [_rel(p) for p, t in _trees() if _calls(t, {"LateBasis", "LateBasisLoad"})]
    assert writers == ["billing_gl/late_bases.py"]


def test_only_the_late_adapter_calls_the_release_time_vat_module() -> None:
    users = [_rel(p) for p, t in _trees() if "late_vat" in _names(t) and _rel(p) != "holdings/late_vat.py"]
    assert users == ["holdings/late_adapter.py"]
    assert not any("late_vat" in line for line in (SRC / "billing_gl" / "mapper.py").read_text().splitlines())


def test_the_mapper_never_writes_a_late_item_row_or_position() -> None:
    names = _names(ast.parse((SRC / "billing_gl" / "mapper.py").read_text()))
    assert "ORIGIN_LATE" not in names and not _calls(
        ast.parse((SRC / "billing_gl" / "mapper.py").read_text()), {"LateItemVat"}
    )
    # it only READS the evidence: a select, never an add of one
    assert "LateItemVat" in names


def test_the_wiring_is_the_default_reader_adapter_and_nothing_else_changes_the_other_owners() -> None:
    from erp_v2.holdings import late_adapter, release

    adapters = release.default_adapters()
    assert isinstance(adapters["1400"], late_adapter.OpeningLateItemAdapter)
    assert "__init__" not in vars(late_adapter.OpeningLateItemAdapter)  # no constructor: no injected reader
    source = (SRC / "holdings" / "late_adapter.py").read_text()
    assert "HoldingReleaseReader(db)" in source and "reader_factory" not in source
    for code, refusal in (
        ("2000", "release_owner_unbound:2000"),
        ("1410", "release_owner_unbound:1410"),
        ("2040", "release_owner_unavailable"),
        ("2045", "release_owner_unavailable"),
        ("prepayment", "prepayment_release_unavailable"),
    ):
        assert isinstance(adapters[code], release.RefusingAdapter) and adapters[code]._code == refusal


def test_nothing_in_holdings_takes_the_document_lock_a_second_time() -> None:
    """The release holds each document lock on its OWN connection before its snapshot; a ``load_doc`` that locks, a
    ``lock_document`` or a ``persist`` inside its transaction would wait on that idle connection forever (L3)."""
    offenders: list[str] = []
    for path, tree in _trees():
        if not _rel(path).startswith("holdings/"):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if called in {"persist", "lock_document"} and "vat_plan" in ast.dump(func):
                offenders.append(f"{_rel(path)}:{node.lineno}")
            if called == "load_doc" and not any(
                k.arg == "lock" and isinstance(k.value, ast.Constant) and k.value.value is False for k in node.keywords
            ):
                offenders.append(f"{_rel(path)}:{node.lineno}")
    assert offenders == []
