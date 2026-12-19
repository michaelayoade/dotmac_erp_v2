"""Claims/orders batch, part 1 (spec c0-status-words-design B-1 and B-3): units.

B-1: a child is not skipped over a link column the importer never fills; a link it does fill still waits for its parent.
B-3: exactly a destination trigger's own refusal (SQLSTATE P0001) is a refused row; nothing else is added.
"""

from __future__ import annotations

from types import SimpleNamespace

import sqlalchemy as sa

from erp_v2.importer import cli
from erp_v2.importer.pipeline import filled_columns, partition_parent_blocked
from erp_v2.importer.receipt_detail import is_trigger_refusal
from erp_v2.importer.spec import TransformSpec
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

CLAIMS = "mod_expenses.expense_claims"
REQUESTS = "mod_expenses.expense_requests"
ORDERS = "mod_procurement.purchase_orders"
EVALUATIONS = "mod_procurement.bid_evaluations"
REQUISITIONS = "mod_procurement.purchase_requisitions"

# v1 columns of public.expense_claim and public.purchase_order (dotmac_erp @ 7f45538b models; no link to a request,
# a requisition or an evaluation exists on either table)
LEGACY = {
    "public.expense_claim": (
        "claim_id",
        "organization_id",
        "claim_number",
        "employee_id",
        "claim_date",
        "purpose",
        "total_claimed_amount",
        "total_approved_amount",
        "currency_code",
        "status",
        "created_at",
    ),
    "public.purchase_order": (
        "po_id",
        "organization_id",
        "supplier_id",
        "po_number",
        "po_date",
        "currency_code",
        "subtotal",
        "total_amount",
        "status",
        "created_at",
    ),
}


def _specs() -> dict[str, TransformSpec]:
    pairings = tuple(p for p in ALL_WAVE_PAIRINGS if p.destination in (CLAIMS, ORDERS))
    specs, _ = build_specs(pairings, LEGACY, cli._destination_tables())
    return {s.destination_table: s for s in specs}


def _parent_spec(destination: str) -> TransformSpec:
    return TransformSpec(f"src_{destination}", destination, {"id": "id"}, (), ())


def test_real_claims_and_orders_do_not_fill_their_links() -> None:
    specs = _specs()
    assert "request_id" not in filled_columns([specs[CLAIMS]])
    assert not {"source_evaluation_id", "source_requisition_id"} & filled_columns([specs[ORDERS]])


def test_claims_and_orders_run_although_their_link_parents_do_not() -> None:
    specs = _specs()
    all_specs = (*specs.values(), _parent_spec(REQUESTS), _parent_spec(EVALUATIONS), _parent_spec(REQUISITIONS))
    runnable = tuple(specs.values())  # the three parents are not running
    kept, skipped = partition_parent_blocked(all_specs, runnable, cli._destination_tables())
    assert {s.destination_table for s in kept} == {CLAIMS, ORDERS}
    assert not skipped


def test_a_filled_link_still_waits_for_its_parent() -> None:
    specs = _specs()
    filled = TransformSpec(
        "public.expense_claim",
        CLAIMS,
        {**specs[CLAIMS].column_map, "request_id": "request_id"},
        (),
        (),
    )
    all_specs = (filled, _parent_spec(REQUESTS))
    kept, skipped = partition_parent_blocked(all_specs, (filled,), cli._destination_tables())
    assert (kept, skipped) == ((), (filled,))
    kept, skipped = partition_parent_blocked(all_specs, all_specs, cli._destination_tables())
    assert kept == all_specs and not skipped


def _error(cls, sqlstate):
    return cls("stmt", {}, SimpleNamespace(sqlstate=sqlstate), connection_invalidated=False)


def test_only_a_p0001_programming_error_is_a_trigger_refusal() -> None:
    assert is_trigger_refusal(_error(sa.exc.ProgrammingError, "P0001"))
    for state in ("42P01", "42703", "42501", "P0002", None):  # undefined table/column, permission, no_data_found
        assert not is_trigger_refusal(_error(sa.exc.ProgrammingError, state)), state
    # the same code on any other class is not added (Integrity/Data errors keep their own handling)
    assert not is_trigger_refusal(_error(sa.exc.IntegrityError, "P0001"))
    assert not is_trigger_refusal(_error(sa.exc.OperationalError, "P0001"))
    assert not is_trigger_refusal(RuntimeError("P0001"))
