"""The period-reopen door is reachable from the opening apply only (AST scan, no database)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "erp_v2"
DOOR = SRC / "migration_ledger" / "period_reopen.py"
OPENING = SRC / "migration_ledger" / "opening.py"


def _files():
    return [p for p in SRC.rglob("*.py") if "migrations" not in p.parts]


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text())


def test_accounting_reopen_period_is_referenced_only_by_the_door():
    found = []
    for path in _files():
        for node in ast.walk(_tree(path)):
            if (isinstance(node, ast.Attribute) and node.attr == "reopen_period") or (
                isinstance(node, ast.Name) and node.id == "reopen_period"
            ):
                found.append(path)
            if isinstance(node, ast.ImportFrom) and any(a.name == "reopen_period" for a in node.names):
                found.append(path)
            if isinstance(node, ast.FunctionDef) and node.name == "reopen_period":
                found.append(path)
    assert set(found) == {DOOR}


def test_the_door_is_imported_and_called_only_by_the_opening_apply():
    importers, callers = set(), set()
    for path in _files():
        for node in ast.walk(_tree(path)):
            if isinstance(node, ast.ImportFrom) and (
                (node.module or "").endswith("period_reopen") or any(a.name == "period_reopen" for a in node.names)
            ):
                importers.add(path)
            if isinstance(node, ast.Import) and any(a.name.endswith("period_reopen") for a in node.names):
                importers.add(path)
            if isinstance(node, ast.Attribute) and node.attr == "reopen_for_opening":
                callers.add(path)
    assert importers == {OPENING}
    assert callers == {OPENING}


def test_no_route_web_or_feature_module_imports_the_migration_ledger():
    offenders = []
    for path in _files():
        routed = path.name in {"routes.py", "feature.py"} or path.name.endswith("_routes.py") or "web" in path.parts
        if not routed:
            continue
        for node in ast.walk(_tree(path)):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *[f"{node.module}.{a.name}" for a in node.names]]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            if any(n.startswith("erp_v2.migration_ledger") for n in names):
                offenders.append(str(path.relative_to(SRC)))
    assert offenders == []


def test_journals_service_never_defines_a_reopen():
    names = {n.name for n in ast.walk(_tree(SRC / "journals" / "service.py")) if isinstance(n, ast.FunctionDef)}
    assert not {n for n in names if "reopen" in n}
