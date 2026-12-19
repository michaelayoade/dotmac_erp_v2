"""Importer fix 7 (stock history, design c0-asset-stock-design section 2, rulings of 2026-12-19): SQLite units.

v1 ``inventory_transaction`` (8,702 movements) lands in ``mod_inventory.stock_movements``; every movement lands or is
listed by id once, and named lines appear only where the rule calls for them. The pure rules are judged on plain
movements (``plan_movements``); the landing, the mint step, the reconciliation, the census and the gate run the REAL
pairing (built against the locked Starter table) over SQLite stand-ins. The nine tests of section 2.5 are marked
``[2.5-n]``; each fails if its rule is removed. The real destination (constraints, foreign keys, NOT NULL columns) is
judged in tests/test_importer_stock_history_pg.py.

Every amount, id and date here is invented. Nothing is posted by any step under test."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from dotmac_inventory.contracts import MovementKind
from dotmac_inventory.models import StockMovement

from erp_v2.importer import census, minting, rejection_gate, stock_history
from erp_v2.importer import landed_vocabulary as lv
from erp_v2.importer.cli import EXECUTE_POST_MINTS
from erp_v2.importer.enrolment import COUNTED_MAP_BUILDERS, MAP_BUILDERS, EnrolmentMaps, required_maps, unbuilt_maps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.minting import MintContext
from erp_v2.importer.stock_history import (
    REASON_CUTOVER,
    REASON_OPENING,
    SourceMovement,
    plan_movements,
    reconcile,
)
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

MOVEMENTS = "mod_inventory.stock_movements"
TENANT = "t0000000000000000000000000000001"
D = Decimal


def _id(n: int) -> str:
    return f"{n:032x}"


ITEM, WH, LOT = _id(0x11), _id(0x21), _id(0x31)
_AUTO = object()


def _t(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 1, day, hour, tzinfo=UTC)


def _dec(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def mv(
    n: int,
    word: str,
    quantity,
    before,
    after,
    *,
    day: int = 1,
    unit="5",
    total=_AUTO,
    item: str = ITEM,
    warehouse: str = WH,
    lot: str | None = None,
    name: str | None = None,
    journal: bool = False,
    when: datetime | None = None,
) -> SourceMovement:
    """One v1 movement. The total cost defaults to the unit cost times the stored quantity (v1's own habit)."""

    if total is _AUTO:
        total = None if unit is None or quantity is None else _dec(unit) * _dec(quantity)
    moment = when if when is not None else _t(day)
    return SourceMovement(
        key=_id(n),
        item=item,
        warehouse=warehouse,
        lot=lot,
        type=word,
        occurred_at=moment,
        created_at=moment,
        quantity=_dec(quantity),
        before=_dec(before),
        after=_dec(after),
        unit_cost=_dec(unit),
        total_cost=_dec(total),
        currency="NGN",
        journal=journal,
        name=name,
    )


def plan_of(*movements: SourceMovement, name_source: str = "sync_entity") -> stock_history.StockPlan:
    return plan_movements(movements, name_source=name_source)


def landed_total(plan: stock_history.StockPlan) -> Decimal:
    """v2's quantity after the landed movements AND the named lines (one item and warehouse in these plans)."""

    rows = sum((r.quantity_delta for r in plan.rows.values() if r.refusal is None), D(0))
    lines = sum((line.quantity_delta for h in plan.histories for line in h.lines), D(0))
    return rows + lines


def v1_valuation_level(movements: list[SourceMovement]) -> Decimal:
    """A test-side copy of v1's own quantity logic (wac_valuation.compute_rebuild_rows): in v1's order, a count (an
    ADJUSTMENT or COUNT_ADJUSTMENT whose quantity before equals its after) sets the level, anything else moves it by
    after minus before. Deliberately not the importer's code."""

    level = D(0)
    for m in sorted(movements, key=lambda x: (x.name is None, x.name or "", x.occurred_at, x.created_at, x.key)):
        if m.type in ("ADJUSTMENT", "COUNT_ADJUSTMENT") and m.before == m.after:
            level = m.after
        else:
            level += m.after - m.before
    return level


def _only(plan: stock_history.StockPlan) -> stock_history.HistoryPlan:
    (history,) = plan.histories
    return history


# --- the closed maps ---------------------------------------------------------------------------------------------


def test_the_type_maps_are_closed_and_every_kind_is_a_locked_word() -> None:
    assert set(stock_history.KIND_BY_TYPE) == {
        "RECEIPT",
        "RETURN",
        "ASSEMBLY",
        "ISSUE",
        "SALE",
        "SCRAP",
        "DISASSEMBLY",
        "TRANSFER",
        "ADJUSTMENT",
        "COUNT_ADJUSTMENT",
    }
    words = {str(m.value) for m in MovementKind}
    assert {kind for pair in stock_history.KIND_BY_TYPE.values() for kind in pair} <= words
    assert stock_history.LINE_KIND in words
    # the module has no return, sale or opening kind: a return in is a receipt, a return out is an issue
    assert stock_history.KIND_BY_TYPE["RETURN"] == ("receipt", "issue")
    assert not {"return", "sale", "opening", "receipt_line"} & {
        k for p in stock_history.KIND_BY_TYPE.values() for k in p
    }


def test_the_movement_kind_is_a_landed_vocabulary_column() -> None:
    columns = {(c.destination_table, c.column): c for c in lv.landed_vocabulary()}
    entry = columns[(MOVEMENTS, "kind")]
    assert entry.allowed == frozenset(str(m.value) for m in MovementKind)
    assert (MOVEMENTS, "kind") in {(c.destination_table, c.column) for c in lv.landed_vocabulary()}


# --- the rules on plain movements --------------------------------------------------------------------------------


def test_a_clean_history_lands_every_movement_with_no_line_and_a_hand_checked_value() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 4, 10, 6, day=2))
    history = _only(plan)
    assert history.refusal is None and history.lines == () and not history.affected
    first, second = plan.rows[_id(1)], plan.rows[_id(2)]
    assert (first.kind, first.quantity_delta, first.quantity_after) == ("receipt", D(10), D(10))
    assert (first.unit_cost, first.value_delta, first.value_after) == (D(5), D(50), D(50))
    assert (second.kind, second.quantity_delta, second.quantity_after) == ("issue", D(-4), D(6))
    assert (second.value_delta, second.value_after) == (D(-20), D(30))
    assert history.v1_on_hand == D(6) == history.v2_end
    assert plan.counts() == dict.fromkeys(stock_history.COUNTS, 0)
    assert plan.blocking_histories == 0 and plan.by_reason() == {}


def test_the_change_is_after_minus_before_never_the_stored_quantity() -> None:
    # v1 stored 4 but the shelf went 10 -> 8: the landed change is -2 (a named cutover line covers v1's own sum)
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 4, 10, 8, day=2))
    assert plan.rows[_id(2)].quantity_delta == D(-2)
    assert plan.rows[_id(2)].quantity_after == D(8)


@pytest.mark.parametrize(
    ("days", "opening", "cutover"),
    [
        ((1, 2, 3), None, None),  # recorded in order
        ((1, 1, 1), None, None),  # equal times: the id breaks the tie
        ((3, 2, 1), None, None),  # reversed: still never below zero
        ((2, 1, 3), D(4), D(-4)),  # swapped: the issue comes first, so one opening and one cutover line
    ],
)
def test_2_5_1_swapped_or_equal_times_land_with_the_same_end_quantity(days, opening, cutover) -> None:
    a, b, c = days
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=a),
        mv(2, "ISSUE", 4, 10, 6, day=b),
        mv(3, "RECEIPT", 5, 6, 11, day=c),
    )
    history = _only(plan)
    assert history.refusal is None
    assert all(r.refusal is None for r in plan.rows.values())  # no movement is refused for a break between neighbours
    assert landed_total(plan) == D(11) == history.v1_on_hand == history.v2_end
    assert (history.opening.quantity_delta if history.opening else None) == opening
    assert (history.cutover.quantity_delta if history.cutover else None) == cutover
    assert all(r.quantity_after >= 0 and r.value_after >= 0 for r in plan.rows.values())


def test_the_erpnext_name_orders_before_the_date_and_a_history_without_names_falls_back_to_the_date() -> None:
    receipt = {"name": "SLE-1", "day": 2}
    issue = {"name": "SLE-2", "day": 1}
    named = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=issue["day"], name=issue["name"]),
        mv(2, "RECEIPT", 10, 0, 10, day=receipt["day"], name=receipt["name"]),
    )
    assert _only(named).lines == ()  # the receipt (name SLE-1) is replayed first although it is dated later
    unnamed = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1),
        mv(2, "RECEIPT", 10, 0, 10, day=2),
        name_source="none",
    )
    assert _only(unnamed).opening is not None  # by date the issue is first: one named opening line
    assert unnamed.counts()[stock_history.COUNT_ORDER_WITHOUT_NAME] == 2  # counted: the order is the date's alone
    assert named.counts()[stock_history.COUNT_ORDER_WITHOUT_NAME] == 0


def test_2_5_2_a_count_with_before_equal_after_sets_the_level_like_v1s_own_valuation() -> None:
    movements = [
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 3, 10, 7, day=2),
        mv(3, "ADJUSTMENT", 0, 5, 5, day=3, unit=None),  # ERPNext style: the counted level, not the change
    ]
    plan = plan_of(*movements)
    count = plan.rows[_id(3)]
    assert count.refusal is None and count.is_count and count.kind == "adjustment"
    assert (count.quantity_delta, count.quantity_after) == (D(-2), D(5))  # counted 5, running 7: lands as -2
    landed_by_rows = sum((r.quantity_delta for r in plan.rows.values() if r.refusal is None), D(0))
    assert landed_by_rows == v1_valuation_level(movements) == D(5)  # the same level v1's valuation reaches
    assert plan.counts()[stock_history.COUNT_COUNT_LANDED] == 1
    # v1's on-hand figure IGNORES this count (its stored quantity is 0): one named cutover line conforms v2 to it, and
    # the store's count in v1 (below) is what removes the line
    history = _only(plan)
    assert history.v1_on_hand == D(7) and history.cutover is not None and history.cutover.quantity_delta == D(2)


def test_after_the_store_counts_in_v1_the_count_needs_no_line() -> None:
    # v1's own count screen writes COUNT_ADJUSTMENT with the signed variance: on-hand and level agree
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 3, 10, 7, day=2),
        mv(3, "COUNT_ADJUSTMENT", -2, 7, 5, day=3, unit=None),
    )
    history = _only(plan)
    assert plan.rows[_id(3)].is_count and plan.rows[_id(3)].quantity_delta == D(-2)
    assert history.v1_on_hand == D(5) == history.v2_end and history.lines == ()


def test_2_5_3_a_supplier_return_lowers_stock_and_the_named_difference_is_twice_the_return() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2, unit=5, total=15))
    ret = plan.rows[_id(2)]
    assert (ret.kind, ret.quantity_delta, ret.quantity_after) == ("issue", D(-3), D(7))
    assert (ret.value_delta, ret.value_after) == (D(-15), D(35))
    assert ret.return_decrease and plan.counts()[stock_history.COUNT_RETURN_DECREASE] == 1
    history = _only(plan)
    # v1's on-hand figure adds every RETURN (13); v2 lowered stock (7): the one named line carries 6 = 2 x 3
    assert history.v1_on_hand == D(13) and history.cutover is not None and history.cutover.quantity_delta == D(6)
    # a return that raises stock (a customer return) is a receipt and is not counted as a decrease
    back = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 2, 10, 12, day=2))
    assert back.rows[_id(2)].kind == "receipt" and not back.rows[_id(2)].return_decrease


def test_2_5_4_a_count_on_a_return_history_gives_no_extra_line() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "RETURN", 3, 10, 7, day=2),
        mv(3, "ADJUSTMENT", 0, 7, 7, day=3, unit=None),  # the store counted 7: exactly what the shelf holds
    )
    count = plan.rows[_id(3)]
    assert count.refusal == stock_history.REFUSE_COUNT_NO_CHANGE  # listed by id: v2 refuses a zero movement
    history = _only(plan)
    assert history.no_change == 1 and history.counts == 0 and history.opening is None
    assert [line.reason for line in history.lines] == [
        REASON_CUTOVER
    ]  # the return's own difference, nothing for the count
    assert plan.counts()[stock_history.COUNT_COUNT_LANDED] == 0


def test_a_movement_that_changes_nothing_is_listed_and_never_guessed() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 2, 10, 10, day=2))
    assert plan.rows[_id(2)].refusal == stock_history.REFUSE_NO_CHANGE
    assert plan.by_reason() == {stock_history.REFUSE_NO_CHANGE: 1}
    assert plan.rows[_id(2)].as_entry() == {"_refusal": stock_history.REFUSE_NO_CHANGE}


def test_2_5_5_exactly_one_opening_line_when_starting_above_zero() -> None:
    plan = plan_of(mv(1, "RECEIPT", 3, 5, 8, day=1, unit=2))
    history = _only(plan)
    assert history.starts_above_zero and history.cutover is None
    (line,) = history.lines
    assert line.reason == REASON_OPENING and line.quantity_delta == D(5)
    assert line.occurred_at == _t(1) - timedelta(microseconds=1)  # before the first movement
    assert (line.unit_cost, line.value_delta, line.value_after) == (D(2), D(10), D(10))  # the first recorded cost
    assert plan.rows[_id(1)].quantity_after == D(8) and plan.rows[_id(1)].value_after == D(16)
    assert landed_total(plan) == D(8) == history.v2_end


def test_2_5_5_exactly_one_cutover_line_when_the_history_ends_wrong_and_none_when_clean() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 4, 10, 8, day=3),  # v1 stored 4, the shelf moved 2: v1's own sum is 6, the chain ends at 8
    )
    history = _only(plan)
    (line,) = history.lines
    assert history.opening is None and line.reason == REASON_CUTOVER and line.quantity_delta == D(-2)
    assert line.occurred_at == _t(3) == plan.cutover_at  # the latest movement date of the extract
    assert (line.unit_cost, line.value_delta, line.value_after) == (D(5), D(-10), D(30))  # the running average
    assert history.last_value == D(30) and history.v2_end == D(6) == history.v1_on_hand
    assert not _only(plan_of(mv(1, "RECEIPT", 1, 0, 1))).lines  # clean: none


def test_a_named_line_is_an_adjustment_with_a_clear_reference_and_a_stable_id() -> None:
    plan = plan_of(mv(1, "RECEIPT", 3, 5, 8, day=1, unit=2))
    ids = []
    for _ in range(2):
        (row,) = stock_history.line_rows(plan, tenant=TENANT, mint_id=lambda ref: f"id:{ref}", actor="importer")
        ids.append(row["id"])
    assert ids[0] == ids[1]
    assert row["kind"] == "adjustment" and row["lot_id"] is None
    assert row["source_ref"] == f"legacy-stock-line:opening_line:{ITEM}:{WH}"
    assert len(row["source_ref"]) <= 240 and not re.search(r"receipt|issue|sale", row["source_ref"])
    assert row["created_at"] == row["updated_at"] == row["occurred_at"]
    assert row["movement_group_id"] == row["id"] and row["actor_ref"] == "importer"


def test_2_5_6_negative_v1_on_hand_is_refused_by_name_and_blocks_acceptance() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 2, 0, 2, day=1),
        mv(2, "ISSUE", 5, 2, -3, day=2),
        mv(3, "RECEIPT", 7, 0, 7, day=1, item=_id(0x12)),  # another history, unaffected
    )
    bad = next(h for h in plan.histories if h.item == ITEM)
    assert bad.refusal == stock_history.REFUSE_NEGATIVE_ON_HAND and bad.lines == () and bad.affected
    assert plan.rows[_id(1)].refusal == plan.rows[_id(2)].refusal == stock_history.REFUSE_NEGATIVE_ON_HAND
    assert plan.rows[_id(3)].refusal is None
    assert plan.blocking_histories == 1
    assert plan.rows[_id(1)].as_entry() == {"_refusal": stock_history.REFUSE_NEGATIVE_ON_HAND}
    # a count that leaves the shelf below zero is a whole-history named refusal too (never a negative landed row)
    below = plan_of(mv(1, "RECEIPT", 2, 0, 2), mv(2, "COUNT_ADJUSTMENT", 0, 2, -1, day=2))
    assert _only(below).refusal == stock_history.REFUSE_NEGATIVE_AFTER_COUNT and below.blocking_histories == 0


@pytest.mark.parametrize(
    ("movement", "code"),
    [
        (mv(1, "SALVAGE", 1, 0, 1), stock_history.REFUSE_TYPE),
        (mv(1, None, 1, 0, 1), stock_history.REFUSE_TYPE),
        (mv(1, "RECEIPT", None, 0, 1), stock_history.REFUSE_QUANTITY),
        (mv(1, "RECEIPT", 1, None, 1), stock_history.REFUSE_QUANTITY),
        (mv(1, "RECEIPT", 1, 0, 1, unit=-1, total=None), stock_history.REFUSE_COST),
        (mv(1, "RECEIPT", 1, 0, 1, when=None), stock_history.REFUSE_DATE),
    ],
)
def test_an_unusable_field_is_a_named_refusal_of_that_movement_only(movement, code) -> None:
    if code == stock_history.REFUSE_DATE:
        movement = replace(movement, occurred_at=None)
    other = mv(2, "RECEIPT", 4, 0, 4, item=_id(0x13))
    plan = plan_of(movement, other)
    assert plan.rows[_id(1)].refusal == code and plan.rows[_id(2)].refusal is None


def test_the_cost_rules_estimate_cap_and_release_and_every_one_is_counted() -> None:
    estimated = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 4, 10, 6, day=2, unit=None))
    assert estimated.rows[_id(2)].unit_cost == D(5) and estimated.rows[_id(2)].value_delta == D(-20)
    assert estimated.counts()[stock_history.COUNT_COST_ESTIMATED] == 1
    capped = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 4, 10, 6, day=2, unit=20))
    assert (capped.rows[_id(2)].value_delta, capped.rows[_id(2)].value_after) == (D(-50), D(0))  # never more than left
    assert capped.counts()[stock_history.COUNT_COST_CAPPED] == 1
    released = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 10, 10, 0, day=2, unit=4))
    assert (released.rows[_id(2)].value_delta, released.rows[_id(2)].value_after) == (D(-50), D(0))  # zero quantity
    assert released.counts()[stock_history.COUNT_VALUE_RELEASED] == 1 and _only(released).lines == ()
    uncosted = plan_of(mv(1, "RECEIPT", 10, 0, 10, unit=None))
    assert (
        uncosted.rows[_id(1)].value_delta == D(0) and uncosted.counts()[stock_history.COUNT_RECEIPT_COST_MISSING] == 1
    )


def test_2_5_9_the_plan_is_the_same_whatever_order_the_rows_arrive_in_and_however_often_it_runs() -> None:
    movements = [
        mv(1, "RECEIPT", 10, 0, 10, day=1, lot=LOT),
        mv(2, "ISSUE", 4, 10, 8, day=2, lot=LOT),
        mv(3, "RETURN", 1, 8, 7, day=2),
        mv(4, "ADJUSTMENT", 0, 7, 7, day=3, unit=None),
        mv(5, "RECEIPT", 3, 5, 8, day=1, item=_id(0x14)),
    ]
    first = plan_movements(movements, name_source="erpnext_id")
    assert plan_movements(list(reversed(movements)), name_source="erpnext_id") == first
    assert plan_movements(movements, name_source="erpnext_id") == first
    rows = [stock_history.line_rows(p, tenant=TENANT, mint_id=lambda ref: f"id:{ref}", actor=None) for p in (first,)]
    assert rows[0] == stock_history.line_rows(first, tenant=TENANT, mint_id=lambda ref: f"id:{ref}", actor=None)


# --- the real pairing over SQLite stand-ins ----------------------------------------------------------------------

SRC_COLUMNS = (
    "transaction_id",
    "organization_id",
    "item_id",
    "warehouse_id",
    "lot_id",
    "transaction_type",
    "transaction_date",
    "created_at",
    "quantity",
    "quantity_before",
    "quantity_after",
    "unit_cost",
    "total_cost",
    "currency_code",
    "journal_entry_id",
    "created_by_user_id",
    "erpnext_id",
)
_DEST_DDL = (
    "CREATE TABLE mod_inventory.items (id TEXT PRIMARY KEY)",
    "CREATE TABLE mod_inventory.warehouses (id TEXT PRIMARY KEY)",
    "CREATE TABLE mod_inventory.lots (id TEXT PRIMARY KEY)",
    "CREATE TABLE mod_inventory.stock_movements (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, "
    "movement_group_id TEXT NOT NULL, kind TEXT NOT NULL, item_id TEXT NOT NULL, warehouse_id TEXT NOT NULL, "
    "lot_id TEXT, quantity_delta NUMERIC NOT NULL, unit_cost NUMERIC NOT NULL, value_delta NUMERIC NOT NULL, "
    "cost_variance NUMERIC NOT NULL, quantity_after NUMERIC NOT NULL, value_after NUMERIC NOT NULL, "
    "currency_code TEXT NOT NULL, source_ref TEXT NOT NULL, actor_ref TEXT, occurred_at TEXT NOT NULL, "
    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT '')",
    "CREATE TABLE ledger_lines (id TEXT PRIMARY KEY, account_code TEXT, debit NUMERIC, credit NUMERIC)",
)

# id -> (item, type, quantity, before, after, day, unit, lot, journal)
I1, I2, I3, I5, I6 = (_id(0x101), _id(0x102), _id(0x103), _id(0x105), _id(0x106))
WORLD = (
    (1, I1, "RECEIPT", 10, 0, 10, 1, 5, LOT, "J1"),
    (2, I1, "ISSUE", 4, 10, 6, 2, 5, LOT, "J2"),
    (3, I2, "ISSUE", 3, 5, 2, 1, 5, None, None),  # v1's own on-hand is -3: refused by name
    (4, I3, "RECEIPT", 6, 0, 6, 1, 5, None, None),
    (5, I3, "ADJUSTMENT", 0, 6, 6, 2, None, None, None),  # a count that changes nothing: listed
    (8, I5, "RECEIPT", 3, 5, 8, 1, 2, None, None),  # starts above zero: one opening line
    (9, I6, "RECEIPT", 10, 0, 10, 1, 5, None, None),
    (10, I6, "ISSUE", 4, 10, 8, 3, 5, None, None),  # ends wrong: one cutover line
)


def _insert(conn, table: str, rows) -> None:
    for row in rows:
        names = ", ".join(row)
        marks = ", ".join(f":{c}" for c in row)
        conn.execute(sa.text(f"INSERT INTO {table} ({names}) VALUES ({marks})"), row)  # noqa: S608


def _source_row(n, item, word, quantity, before, after, day, unit, lot, journal) -> dict:
    return {
        "transaction_id": _id(n),
        "organization_id": TENANT,
        "item_id": item,
        "warehouse_id": WH,
        "lot_id": lot,
        "transaction_type": word,
        "transaction_date": f"2026-01-{day:02d} 00:00:00",
        "created_at": f"2026-01-{day:02d} 00:00:00",
        "quantity": quantity,
        "quantity_before": before,
        "quantity_after": after,
        "unit_cost": unit,
        "total_cost": None if unit is None else unit * quantity,
        "currency_code": "NGN",
        "journal_entry_id": journal,
        "created_by_user_id": None,
        "erpnext_id": None,
    }


def _world(rows=WORLD, *, ledger_debit_j1: int = 50, extra_ledger: bool = False):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE inventory_transaction ({', '.join(SRC_COLUMNS)})"))
    _insert(src, "inventory_transaction", [_source_row(*r) for r in rows])
    src.execute(
        sa.text(
            "CREATE TABLE posted_ledger_line (journal_entry_id TEXT, account_code TEXT, "
            "debit_amount NUMERIC, credit_amount NUMERIC)"
        )
    )
    src.execute(
        sa.text("INSERT INTO posted_ledger_line VALUES ('J1', '1300', :d, 0), ('J2', '1300', 0, 20)"),
        {"d": ledger_debit_j1},
    )
    if extra_ledger:
        src.execute(sa.text("INSERT INTO posted_ledger_line VALUES ('J9', '1300', 7, 0)"))
    dst = sa.create_engine("sqlite://").connect()
    dst.execute(sa.text("ATTACH DATABASE ':memory:' AS mod_inventory"))
    for ddl in _DEST_DDL:
        dst.execute(sa.text(ddl))
    for item in sorted({r[1] for r in rows}):
        dst.execute(sa.text("INSERT INTO mod_inventory.items VALUES (:i)"), {"i": item})
    dst.execute(sa.text("INSERT INTO mod_inventory.warehouses VALUES (:i)"), {"i": WH})
    dst.execute(sa.text("INSERT INTO mod_inventory.lots VALUES (:i)"), {"i": LOT})
    dst.execute(sa.text("INSERT INTO ledger_lines VALUES ('l1', '1300', 50, 0), ('l2', '1300', 0, 20)"))
    return src, dst


def _specs():
    pairings = [
        replace(p, source="inventory_transaction")
        for p in ALL_WAVE_PAIRINGS
        if p.destination == MOVEMENTS and p.source == "public.inventory_transaction"
    ]
    assert len(pairings) == 1
    specs, _generated = build_specs(
        pairings, {"inventory_transaction": SRC_COLUMNS}, {MOVEMENTS: StockMovement.__table__}
    )
    return specs


def _land(src, dst):
    (spec,) = _specs()
    maps = EnrolmentMaps(src, dst)
    report = execute_transform(src, dst, spec, id_maps=maps.for_spec(spec))
    return report, maps


def _ctx() -> MintContext:
    return MintContext(tenant_id=TENANT, actor_id="importer")


def _rows(dst, table: str = MOVEMENTS):
    return dst.execute(sa.text(f"SELECT * FROM {table} ORDER BY id")).mappings().all()  # noqa: S608


def test_the_pairing_is_executable_and_reads_every_computed_field_from_the_basis_map() -> None:
    (spec,) = _specs()
    assert spec.executable and spec.missing_required == ()
    assert set(spec.lookups) == {"kind", "quantity_delta", "unit_cost", "value_delta", "quantity_after", "value_after"}
    assert {m for m, _key, _field in spec.lookups.values()} == {"stock_movement_basis"}
    assert "stock_movement_basis" in MAP_BUILDERS and "stock_movement_basis" in COUNTED_MAP_BUILDERS
    assert unbuilt_maps((spec,)) == frozenset() and "stock_movement_basis" in required_maps((spec,))
    # v1's stored quantity, cost and total are no destination column any more: nothing is copied from them
    assert not {"quantity", "total_cost", "transaction_type"} & set(spec.column_map.values())


def test_every_movement_lands_or_is_listed_by_id_once() -> None:
    src, dst = _world()
    report, _maps = _land(src, dst)
    landed = {r["id"] for r in _rows(dst)}
    listed = {e.source_key for e in report.exceptions}
    ids = {_id(r[0]) for r in WORLD}
    assert landed | listed == ids and not landed & listed and len(report.exceptions) == len(listed)
    assert landed == {_id(n) for n in (1, 2, 4, 8, 9, 10)}
    assert {e.source_key: e.reason for e in report.exceptions} == {
        _id(3): f"transform_queue:{stock_history.REFUSE_NEGATIVE_ON_HAND}",
        _id(5): f"transform_queue:{stock_history.REFUSE_COUNT_NO_CHANGE}",
    }
    by_id = {r["id"]: r for r in _rows(dst)}
    assert {r["kind"] for r in by_id.values()} <= {str(m.value) for m in MovementKind}
    assert (by_id[_id(2)]["kind"], by_id[_id(2)]["quantity_delta"], by_id[_id(2)]["value_after"]) == ("issue", -4, 30)
    assert by_id[_id(1)]["tenant_id"] == TENANT and by_id[_id(1)]["currency_code"] == "NGN"
    assert by_id[_id(1)]["source_ref"] == f"legacy:inventory_transaction:{_id(1)}"  # a movement keeps its own reference


def _mint(src, dst):
    return minting.mint_stock_history_lines(src, dst, _ctx())


def test_the_mint_makes_exactly_the_lines_the_rule_calls_for_and_runs_twice_to_the_same_rows() -> None:
    src, dst = _world()
    _land(src, dst)
    first = _mint(src, dst)
    assert first.created == 2 and first.existing == 0 and first.blockers == []
    assert first.details == {
        stock_history.DETAIL_OPENING: 1,
        stock_history.DETAIL_CUTOVER: 1,
        stock_history.DETAIL_LINE_COST_MISSING: 0,
        stock_history.DETAIL_PARENT_NOT_LANDED: 0,
    }
    lines = [r for r in _rows(dst) if str(r["source_ref"]).startswith(stock_history.LINE_SOURCE_PREFIX)]
    assert {r["source_ref"] for r in lines} == {
        f"legacy-stock-line:opening_line:{I5}:{WH}",
        f"legacy-stock-line:cutover_line:{I6}:{WH}",
    }
    assert all(r["kind"] == "adjustment" and r["lot_id"] is None and r["tenant_id"] == TENANT for r in lines)
    before = [dict(r) for r in _rows(dst)]
    again = _mint(src, dst)
    assert again.created == 0 and again.existing == 2
    assert [dict(r) for r in _rows(dst)] == before
    # a second fresh landing gives the same ids and values (the mint ids are derived, never random)
    src2, dst2 = _world()
    _land(src2, dst2)
    _mint(src2, dst2)
    assert [dict(r) for r in _rows(dst2)] == before


def test_a_history_whose_item_did_not_land_gets_no_line_and_is_counted() -> None:
    src, dst = _world()
    _land(src, dst)
    dst.execute(sa.text("DELETE FROM mod_inventory.items WHERE id = :i"), {"i": I5})
    result = _mint(src, dst)
    assert result.created == 1 and result.details[stock_history.DETAIL_PARENT_NOT_LANDED] == 1
    assert result.details[stock_history.DETAIL_OPENING] == 0


def test_the_mint_is_registered_after_the_specs_and_names_its_only_table() -> None:
    assert stock_history.STEP in dict(minting.MINT_STEPS)
    assert stock_history.STEP in EXECUTE_POST_MINTS  # reachable: it runs after the movements have landed
    assert MOVEMENTS in minting.MINT_TARGET_TABLES
    source = Path(minting.__file__).read_text()
    body = source[source.index("def mint_stock_history_lines") : source.index("MINT_STEPS: Final")]
    assert re.findall(r'_insert\(dest, "([A-Za-z0-9_.]+)"', body) == [MOVEMENTS]


def test_2_5_7_quantity_per_item_warehouse_and_lot_equals_v1_and_every_id_is_landed_or_listed_once() -> None:
    src, dst = _world()
    _land(src, dst)
    _mint(src, dst)
    result = reconcile(src, dst)
    assert result.findings == () and result.balanced
    assert (result.source_movements, result.landed, result.listed) == (8, 6, 2)
    assert dict(result.by_reason) == {
        stock_history.REFUSE_COUNT_NO_CHANGE: 1,
        stock_history.REFUSE_NEGATIVE_ON_HAND: 1,
    }
    assert dict(result.named_lines) == {REASON_OPENING: 1, REASON_CUTOVER: 1}
    assert result.quantity_histories_checked == 4 and result.lots_differing == 0  # I2 is refused: not checked


def test_2_5_7_a_wrong_quantity_a_lost_movement_and_a_surplus_line_are_findings_not_silence() -> None:
    src, dst = _world()
    _land(src, dst)
    _mint(src, dst)
    dst.execute(sa.text("UPDATE mod_inventory.stock_movements SET quantity_delta = 99 WHERE id = :i"), {"i": _id(4)})
    dst.execute(sa.text("DELETE FROM mod_inventory.stock_movements WHERE id = :i"), {"i": _id(9)})
    kinds = {f.kind for f in reconcile(src, dst).findings}
    assert {"history_quantity_differs", "movement_missing_without_a_reason"} <= kinds
    src2, dst2 = _world()
    _land(src2, dst2)
    # the refused history must hold no landed quantity at all
    dst2.execute(
        sa.text(
            "INSERT INTO mod_inventory.stock_movements VALUES ('x1', :t, 'x1', 'receipt', :i, :w, NULL, "
            "1, 1, 1, 0, 1, 1, 'NGN', 'x', NULL, '2026-01-01', '2026-01-01', '')"
        ),
        {"t": TENANT, "i": I2, "w": WH},
    )
    assert "refused_history_has_landed_quantity" in {f.kind for f in reconcile(src2, dst2).findings}


def test_the_value_gap_is_split_into_named_causes_and_the_rest_is_shown_never_plugged() -> None:
    src, dst = _world()
    _land(src, dst)
    _mint(src, dst)
    value = reconcile(src, dst).value
    assert value is not None
    # movements: 30 + 30 + 16 + 30 = 106 (the two named lines offset: +10, -10); ledger 1300: 50 - 20 = 30
    assert (value.movements_value, value.ledger_balance, value.gap) == (D(106), D(30), D(76))
    assert (value.counts, value.no_journal, value.named_lines) == (D(0), D(76), D(0))
    assert (value.cost_adjusted, value.ledger_without_movement, value.unexplained) == (D(0), D(0), D(0))
    # a ledger entry no landed movement cites is a named cause (it lowers the gap), not unexplained
    src2, dst2 = _world(extra_ledger=True)
    _land(src2, dst2)
    _mint(src2, dst2)
    other = reconcile(src2, dst2).value
    assert other is not None and other.ledger_without_movement == D(-7) and other.unexplained == D(0)
    # a posted amount that differs from the movement's own recorded value is shown as unexplained, never absorbed
    src3, dst3 = _world(ledger_debit_j1=55)
    _land(src3, dst3)
    _mint(src3, dst3)
    off = reconcile(src3, dst3).value
    assert off is not None and off.unexplained == D(-5) and off.gap == D(71)


def test_the_value_gap_is_not_guessed_when_v1s_ledger_is_not_in_the_extract() -> None:
    src, dst = _world()
    src.execute(sa.text("DROP TABLE posted_ledger_line"))
    _land(src, dst)
    assert reconcile(src, dst).value is None


def test_2_5_8_the_stock_import_posts_nothing_and_changes_no_ledger_line() -> None:
    src, dst = _world()
    ledger_before = _rows(dst, "ledger_lines")
    parents_before = {
        t: len(_rows(dst, t)) for t in ("mod_inventory.items", "mod_inventory.warehouses", "mod_inventory.lots")
    }
    src_ledger_before = src.execute(sa.text("SELECT * FROM posted_ledger_line ORDER BY 1, 2")).all()
    _land(src, dst)
    _mint(src, dst)
    assert [dict(r) for r in _rows(dst, "ledger_lines")] == [dict(r) for r in ledger_before]
    assert {t: len(_rows(dst, t)) for t in parents_before} == parents_before
    assert src.execute(sa.text("SELECT * FROM posted_ledger_line ORDER BY 1, 2")).all() == src_ledger_before
    # and by construction: the module writes nothing, and the one mint step inserts into the one movements table
    text = Path(stock_history.__file__).read_text()
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|TRUNCATE)\b", text)
    assert "mod_accounting" not in text and "ledger_lines" not in text


def test_the_basis_counts_reach_the_census_and_every_refusal_and_count_reaches_the_gate() -> None:
    src, dst = _world()
    report, maps = _land(src, dst)
    mint_result = _mint(src, dst)
    assert census.MAP_ASSUMPTION_TABLES["stock_movement_basis"] == ("public.inventory_transaction", MOVEMENTS)
    assert census.MINT_ASSUMPTION_TABLES[stock_history.STEP] == ("public.inventory_transaction", MOVEMENTS)
    snapshot = {"inventory_transaction": len(WORLD)}
    found = census.collect_assumptions(maps.assumptions(), (mint_result,), snapshot)
    by_code = {(a["code"], a["source_table"], a["destination_table"]): a["count"] for a in found}
    assert by_code == {
        (stock_history.DETAIL_OPENING, "inventory_transaction", MOVEMENTS): 1,
        (stock_history.DETAIL_CUTOVER, "inventory_transaction", MOVEMENTS): 1,
    }

    def build(blocks: int) -> dict:
        return census.build_table_census(
            apply=True,
            snapshot=snapshot,
            reports=[report],
            skipped=(),
            generated_destinations=(),
            named_tables={},
            destination_before={MOVEMENTS: 0},
            destination_after={MOVEMENTS: len(_rows(dst))},
            minted={MOVEMENTS: mint_result.created},
            mint_steps=census.mint_step_summary([mint_result]),
            landed_values={"checked": [], "unreadable": [], "unavailable": []},
            assumptions=found,
            stock_history_blocks=blocks,
        )

    plan = maps.stock_plan()
    assert plan is not None and plan.blocking_histories == 1
    clean = build(0)
    assert clean["proven"], clean["failures"]  # nothing else is wrong with this run ...
    section = build(plan.blocking_histories)  # ... so the negative on-hand history alone keeps it unproven
    assert section["proven"] is False and section["failures"]["stock_history_negative_on_hand"] == 1
    families = rejection_gate.collect_families(census.attribute_exceptions([report], ()), section)
    codes = {key[3] for key in families}
    assert codes == {
        f"transform_queue:{stock_history.REFUSE_NEGATIVE_ON_HAND}",
        f"transform_queue:{stock_history.REFUSE_COUNT_NO_CHANGE}",
        f"assumption:{stock_history.DETAIL_OPENING}",
        f"assumption:{stock_history.DETAIL_CUTOVER}",
    }
    verdict = rejection_gate.evaluate(
        rejection_gate.AllowList("apply", "rehearsal", "snap", "rev", None, {}, (), "f" * 64),
        families,
        section,
        mode="apply",
        snapshot_sha256="snap",
        candidate_revision="rev",
        purpose="rehearsal",
    )
    assert not verdict["passed"]
    assert {v["code"] for v in verdict["violations"] if v["kind"] == "unlisted_family"} == codes


def test_the_counted_conditions_of_a_history_are_census_assumptions_with_real_tables() -> None:
    rows = (
        (1, I1, "RECEIPT", 10, 0, 10, 1, None, None, None),  # a receipt v1 never costed
        (2, I1, "ISSUE", 4, 10, 6, 2, None, None, None),  # an issue costed at the running average
        (3, I1, "RETURN", 1, 6, 5, 3, 5, None, None),  # a supplier return that lowers stock
        (4, I1, "ADJUSTMENT", 0, 5, 3, 4, 5, None, None),
    )
    src, dst = _world(rows)
    _report, maps = _land(src, dst)
    found = census.collect_assumptions(maps.assumptions(), (), {"inventory_transaction": len(rows)})
    codes = {a["code"] for a in found}
    assert {
        stock_history.COUNT_RECEIPT_COST_MISSING,
        stock_history.COUNT_COST_ESTIMATED,
        stock_history.COUNT_RETURN_DECREASE,
    } <= codes
    assert all(a["destination_table"] == MOVEMENTS and a["source_table"] == "inventory_transaction" for a in found)


def test_the_affected_histories_are_listed_with_codes_in_the_side_file_and_counts_only_in_the_receipt() -> None:
    src, dst = _world()
    src.execute(sa.text("CREATE TABLE item (item_id TEXT, item_code TEXT)"))
    src.execute(sa.text("CREATE TABLE warehouse (warehouse_id TEXT, warehouse_code TEXT)"))
    src.execute(sa.text("INSERT INTO item VALUES (:i, 'ITEM-FIVE')"), {"i": I5})
    src.execute(sa.text("INSERT INTO warehouse VALUES (:w, 'WH-MAIN')"), {"w": WH})
    _land(src, dst)
    plan = stock_history.build_plan(src)
    detail = stock_history.histories_detail(plan, src)
    affected = {(a["item_id"], a["warehouse_id"]): a for a in detail["affected"]}
    assert set(affected) == {(I2, WH), (I3, WH), (I5, WH), (I6, WH)}  # I1 is clean and is not listed
    assert (affected[(I5, WH)]["item"], affected[(I5, WH)]["warehouse"]) == ("ITEM-FIVE", "WH-MAIN")
    assert D(affected[(I5, WH)]["opening_line"]) == 5 and D(affected[(I6, WH)]["cutover_line"]) == -2
    assert affected[(I2, WH)]["refusal"] == stock_history.REFUSE_NEGATIVE_ON_HAND
    assert detail["listed_movement_ids"] == {
        stock_history.REFUSE_COUNT_NO_CHANGE: [_id(5)],
        stock_history.REFUSE_NEGATIVE_ON_HAND: [_id(3)],
    }
    summary = stock_history.summary(plan)
    text = repr(summary)
    assert "ITEM-FIVE" not in text and "WH-MAIN" not in text and I5 not in text and _id(5) not in text
    assert summary["histories"] == 5 and summary["histories_affected"] == 4
    assert (
        summary["opening_lines"] == 1 and summary["cutover_lines"] == 1 and summary["negative_on_hand_histories"] == 1
    )
    assert summary["landing_movements"] == 6 and sum(summary["listed_by_reason"].values()) == 2


def test_no_estate_address_or_secret_appears_in_the_stock_modules() -> None:
    text = (Path(stock_history.__file__).read_text() + Path(__file__).read_text()).lower()
    assert not re.search(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
    assert ("pass" + "word") not in text and ("to" + "ken") not in text
