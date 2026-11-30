"""Billing a14/a15 adoption (ERP v2 PR-2): the V7 kinds stay BLOCKED by name, nothing records a late item,
the refusal `opening_import_has_late_items` is terminal, and the a14/a15 permissions have no exposed surface.

Non-PG. The restricted-writer grant check is in test_ar_opening_pg.py (hosted CI).
"""

from __future__ import annotations

import ast
import dataclasses
import json
import subprocess
import sys
import typing
from decimal import Decimal
from uuid import uuid4

import pytest
from dotmac_billing.errors import BillingRuleViolation
from dotmac_billing.opening_late_items import AccountingFactV7
from route_support import ROOT, subprocess_env
from sqlalchemy.exc import OperationalError

from erp_v2.billing_gl import rules, vat_plan
from erp_v2.billing_gl.rules import Disp, Effect, Env, FactView
from erp_v2.holdings import release
from erp_v2.holdings.errors import HoldingRefused

SRC = ROOT / "src" / "erp_v2"
V7_KINDS = ("opening_late_debit_recorded", "opening_late_credit_applied", "opening_late_item_reversed")
LATE_ITEM_CODE = "billing.opening_late_item.record"
A14_A15_CODES = (LATE_ITEM_CODE, "billing.withholding.release", "billing.withholding.freeze")


def _view(kind: str, delta: str = "100") -> FactView:
    return FactView(
        version=7,
        kind=kind,
        fact_id=uuid4(),
        billing_account_id=uuid4(),
        currency="NGN",
        occurred_at=None,
        committed_at=None,
        effects=(Effect("receivable", Decimal(delta)),),
    )


def _env() -> Env:
    return Env(
        functional_currency="NGN",
        receivable_account=str(uuid4()),
        prepayment_account=str(uuid4()),
        prepaid_funding_account=None,
        cash_accounts={},
        seal_at=None,
        settlement_sources=(),
        reversed_kind=None,
    )


def _source_trees():
    for path in sorted(SRC.rglob("*.py")):
        yield path, ast.parse(path.read_text())


# ---------------------------------------------------------------- V7 dispatch


def test_the_v7_literal_is_exactly_the_three_dispatched_kinds() -> None:
    hints = typing.get_type_hints(AccountingFactV7)
    assert set(typing.get_args(hints["effect_kind"])) == set(V7_KINDS)
    assert {key for key in rules.DISPATCH if key[0] == 7} == {(7, kind) for kind in V7_KINDS}


def test_the_reversal_stays_blocked_by_name_and_is_never_decoded() -> None:
    rule = rules.rule_for(7, "opening_late_item_reversed")
    assert rule.action == rules.BLOCK and rule.needs_fact is False
    decision = rules.decide(rule, _view("opening_late_item_reversed"), _env())
    assert (decision.disposition, decision.reason) == (Disp.BLOCKED, "v7_reversal_unsupported")
    assert decision.lines == ()


@pytest.mark.parametrize("kind", ("opening_late_debit_recorded", "opening_late_credit_applied"))
def test_a_late_debit_or_credit_never_posts_it_skips_only_behind_its_evidence(kind: str) -> None:
    from datetime import UTC, datetime, timedelta

    rule = rules.rule_for(7, kind)
    assert rule.action == rules.SKIP_LATE and rule.needs_fact is True
    sealed = datetime(2026, 1, 1, tzinfo=UTC)

    def view(moment):
        return dataclasses.replace(_view(kind), committed_at=moment)

    def env(**kw):
        return dataclasses.replace(_env(), seal_at=kw.pop("seal_at", sealed), **kw)

    after = sealed + timedelta(days=1)
    ok = rules.decide(rule, view(after), env(late_evidence=True))
    assert (ok.disposition, ok.reason, ok.lines) == (Disp.SKIP, "late_item_vat_at_release", ())
    for decision, reason in (
        (rules.decide(rule, view(after), env()), "late_vat_evidence_missing"),
        (rules.decide(rule, view(sealed), env(late_evidence=True)), "v7_before_seal"),
        (rules.decide(rule, view(None), env(late_evidence=True)), "opening_seal_unavailable"),
        (rules.decide(rule, view(after), env(late_evidence=True, seal_at=None)), "opening_seal_unavailable"),
    ):
        assert (decision.disposition, decision.reason) == (Disp.BLOCKED, reason)


def test_an_invented_v7_kind_still_blocks_as_unknown() -> None:
    decision = rules.decide(rules.rule_for(7, "opening_late_item_invented"), _view("x"), _env())
    assert (decision.disposition, decision.reason) == (Disp.BLOCKED, "unknown_fact_kind")


def test_no_migration_item_literal_remains_in_src() -> None:
    # R8 rename: the kinds are opening_late_*; the pre-rename names must never appear.
    for path in SRC.rglob("*.py"):
        text = path.read_text()
        assert "migration_item" not in text and "migration_late" not in text, path


def test_opening_late_item_documents_are_carried_not_waiting() -> None:
    assert vat_plan.CARRIED_AUTHORING_MODES == frozenset({"imported_open_item", "opening_late_item"})


# --------------------------------------------------------- holdings adapters


def test_1400_still_refuses_and_prepayment_refuses_under_the_accurate_code() -> None:
    adapters = release.default_adapters()
    for code, refusal in (("1400", "ar_release_requires_r8_vat"), ("prepayment", "prepayment_release_unavailable")):
        for call in (
            lambda a: a.preview(None, None, command={}),
            lambda a: a.execute(None, None, command={}, preview={}),
            lambda a: a.party_subledger(None, None, None),
            lambda a: a.subledger_total(None, None),
        ):
            with pytest.raises(HoldingRefused) as e:
                call(adapters[code])
            assert e.value.code == refusal


# --------------------------------------------------------- terminal refusal


def test_opening_import_has_late_items_is_terminal_not_retried() -> None:
    calls = {"n": 0}

    def attempt():
        calls["n"] += 1
        raise BillingRuleViolation("opening_import_has_late_items", "late items exist")

    with pytest.raises(BillingRuleViolation) as e:
        release.with_retry(attempt)
    assert calls["n"] == 1
    assert e.value.code == "billing.opening_import_has_late_items"


def test_only_sqlstate_40001_is_retried() -> None:
    assert release.SERIALIZATION_FAILURE == "40001"

    class Orig(Exception):
        sqlstate = "40001"

    n = {"c": 0}

    def flaky():
        n["c"] += 1
        if n["c"] < 2:
            raise OperationalError("stmt", {}, Orig())
        return {"ok": True}

    assert release.with_retry(flaky) == {"ok": True} and n["c"] == 2


def _referenced_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.split(".")[-1])
    return names


def test_src_never_calls_the_opening_import_reversal() -> None:
    # Any future caller must treat `opening_import_has_late_items` as terminal; today there is none.
    banned = {"reverse_opening_account_import", "reverse_opening_account_import_v2"}
    assert [str(p) for p, tree in _source_trees() if banned & _referenced_names(tree)] == []


LATE_ADAPTER = SRC / "holdings" / "late_adapter.py"


def test_src_never_reverses_or_releases_withholding_and_never_wires_the_reader_protocol() -> None:
    # Reversal of a late item is unsupported in ERP (plan 6A.6); a14 withholding is untouched.
    banned = {
        "reverse_opening_late_item",
        "ReverseOpeningLateItemV1",
        "release_withholding_component",
        "reverse_withholding_release",
        "ReleaseWithholdingComponent",
        "ReverseWithholdingRelease",
        "ActorPermissionReader",
    }
    assert [str(p) for p, tree in _source_trees() if banned & _referenced_names(tree)] == []


def test_only_the_late_adapter_references_the_record_functions() -> None:
    record = {
        "record_opening_late_debit",
        "record_opening_late_credit",
        "RecordOpeningLateDebitV1",
        "RecordOpeningLateCreditV1",
    }
    assert [p for p, tree in _source_trees() if record & _referenced_names(tree)] == [LATE_ADAPTER]


def test_nothing_constructs_the_late_adapter_so_no_late_item_can_be_recorded() -> None:
    # PR-4a: the adapter is unwired. No src module other than its own may reference it, and no default adapter is it.
    users = [p for p, tree in _source_trees() if {"OpeningLateItemAdapter", "late_adapter"} & _referenced_names(tree)]
    assert users == [LATE_ADAPTER] or users == []
    assert not any(type(a).__name__ == "OpeningLateItemAdapter" for a in release.default_adapters().values())
    assert not any(getattr(a, "uses_actor", False) for a in release.default_adapters().values())


def test_src_names_none_of_the_a14_a15_permission_codes() -> None:
    for path, tree in _source_trees():  # the reader imports billing's constant; no literal is spelled in src
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in A14_A15_CODES, (path, node.value)


# ------------------------------------------------------------------ exposure

_GUARDS = """
import json
from dotmac_kernel.deps import PERMISSION_CODE_ATTR
from erp_v2.main import app

def calls(dependant, seen):
    for dep in getattr(dependant, "dependencies", ()):
        if id(dep) in seen:
            continue
        seen.add(id(dep))
        if dep.call is not None:
            yield dep.call
        yield from calls(dep, seen)

codes = set()
for route in app.routes:
    contexts = getattr(route, "effective_route_contexts", None)
    for ctx in contexts() if callable(contexts) else (route,):
        dependant = getattr(ctx, "dependant", None)
        if dependant is None:
            continue
        for call in calls(dependant, set()):
            code = getattr(call, PERMISSION_CODE_ATTR, None)
            if code:
                codes.add(code)
print("CODES:" + json.dumps(sorted(codes)))
"""


def test_no_mounted_route_is_guarded_by_an_a14_or_a15_permission() -> None:
    done = subprocess.run(  # noqa: S603 - fixed interpreter and fixed source
        [sys.executable, "-c", _GUARDS],
        cwd=ROOT,
        env=subprocess_env(),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    line = next(line for line in done.stdout.splitlines() if line.startswith("CODES:"))
    codes = set(json.loads(line[len("CODES:") :]))
    assert codes, "the walk saw no permission-guarded route; it would be hollow"
    assert codes.isdisjoint(A14_A15_CODES)
