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
    Finding,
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
    created: datetime | None = None,
    voucher: str | None = None,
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
        created_at=created if created is not None else moment,
        quantity=_dec(quantity),
        before=_dec(before),
        after=_dec(after),
        unit_cost=_dec(unit),
        total_cost=_dec(total),
        currency="NGN",
        journal=journal,
        name=name,
        voucher=voucher,
    )


def plan_of(*movements: SourceMovement, name_source: str = "sync_entity") -> stock_history.StockPlan:
    return plan_movements(movements, name_source=name_source)


def landed_total(plan: stock_history.StockPlan) -> Decimal:
    """v2's quantity after the landed movements AND the named lines (one item and warehouse in these plans)."""

    rows = sum((r.quantity_delta for r in plan.rows.values() if r.refusal is None), D(0))
    lines = sum((line.quantity_delta for h in plan.histories for line in h.lines), D(0))
    return rows + lines


def v1_valuation_level(movements: list[SourceMovement]) -> Decimal:
    """A test-side copy of v1's own quantity logic (wac_valuation._build_rebuild_rows): in v1's order, an ADJUSTMENT or
    COUNT_ADJUSTMENT whose quantity before equals its after, with a total cost and a level above zero, sets the level;
    anything else moves it by after minus before. Deliberately not the importer's code."""

    level = D(0)
    for m in sorted(movements, key=lambda x: (x.name is None, x.name or "", x.occurred_at, x.created_at, x.key)):
        if (
            m.type in ("ADJUSTMENT", "COUNT_ADJUSTMENT")
            and m.before == m.after
            and (m.total_cost or 0) != 0
            and m.after > 0
        ):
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


def test_the_erpnext_name_orders_first_and_a_row_without_one_goes_by_creation_time() -> None:
    named = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-2"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-1"),
    )
    assert _only(named).lines == ()  # the receipt (name SLE-1) is replayed first although it is dated later
    unnamed = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, voucher="Stock Entry"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, voucher="Stock Entry"),
        name_source="none",
    )
    assert _only(unnamed).opening is not None  # by creation time the issue is first: one named opening line
    assert unnamed.counts()[stock_history.COUNT_ORDER_WITHOUT_NAME] == 2  # counted: the order is the date's alone
    assert named.counts()[stock_history.COUNT_ORDER_WITHOUT_NAME] == 0


def test_r1_only_unnamed_erpnext_vouchers_are_counted_and_the_receipt_gives_both_totals() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 5, 0, 5, name="SLE-1", voucher="Stock Entry"),
        mv(2, "ISSUE", 1, 5, 4, day=2, voucher="Stock Entry"),  # an ERPNext row whose name is missing
        mv(3, "ISSUE", 1, 4, 3, day=3),  # a v1 row: it never had an ERPNext name
    )
    assert plan.counts()[stock_history.COUNT_ORDER_WITHOUT_NAME] == 1
    summary = stock_history.summary(plan)
    assert (summary["movements_named_by_erpnext"], summary["movements_without_erpnext_name"]) == (1, 2)


def test_a_probe_reads_a_missing_table_as_absent_but_never_hides_another_error() -> None:
    conn = sa.create_engine("sqlite://").connect()
    assert stock_history._probe(conn, "SELECT 1 FROM nowhere") is None
    assert stock_history._probe(conn, "SELECT 1") == [(1,)]
    with pytest.raises(sa.exc.SQLAlchemyError):
        stock_history._probe(conn, "SELEC 1")  # not "undefined table": it must surface


def test_2_5_2_a_count_with_before_equal_after_sets_the_level_like_v1s_own_valuation() -> None:
    movements = [
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 3, 10, 7, day=2),
        mv(3, "ADJUSTMENT", 0, 5, 5, day=3, unit=5, total=25),  # ERPNext style: the counted level, not the change
    ]
    plan = plan_of(*movements)
    count = plan.rows[_id(3)]
    assert count.refusal is None and count.is_count and count.kind == "adjustment"
    assert (count.quantity_delta, count.quantity_after) == (D(-2), D(5))  # counted 5, running 7: lands as -2
    landed_by_rows = sum((r.quantity_delta for r in plan.rows.values() if r.refusal is None), D(0))
    assert landed_by_rows == v1_valuation_level(movements) == D(5)  # the same level v1's valuation reaches
    assert plan.counts()[stock_history.COUNT_COUNT_LANDED] == 1
    # v1's on-hand figure IGNORES this count (its stored quantity is 0): v1 shows 7. That is v1's known error, not a
    # difference to write into v2: no line, the history is counted for the store, and v2 keeps the level it reached
    history = _only(plan)
    assert history.v1_on_hand == D(7) and history.v2_end == D(5) and history.cutover is None
    assert history.needs_store_count and plan.counts()[stock_history.COUNT_NEEDS_STORE_COUNT] == 1


def test_after_the_store_counts_in_v1_the_history_is_settled_and_needs_no_line() -> None:
    # v1's own count screen writes COUNT_ADJUSTMENT with the signed variance: on-hand and level now agree at 5
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 3, 10, 7, day=2),
        mv(3, "ADJUSTMENT", 0, 5, 5, day=3, unit=5, total=25),
        mv(4, "COUNT_ADJUSTMENT", -2, 7, 5, day=4, unit=None),  # created AFTER the ERPNext count
    )
    history = _only(plan)
    assert plan.rows[_id(4)].refusal == stock_history.REFUSE_COUNT_NO_CHANGE  # the level is already 5
    assert history.v1_on_hand == D(5) == history.v2_end and history.lines == ()
    assert not history.needs_store_count and plan.counts()[stock_history.COUNT_NEEDS_STORE_COUNT] == 0


def test_2_5_3_a_supplier_return_lowers_stock_and_no_line_hides_v1s_error() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2, unit=5, total=15))
    ret = plan.rows[_id(2)]
    assert (ret.kind, ret.quantity_delta, ret.quantity_after) == ("issue", D(-3), D(7))
    assert (ret.value_delta, ret.value_after) == (D(-15), D(35))
    assert ret.return_decrease and plan.counts()[stock_history.COUNT_RETURN_DECREASE] == 1
    # v1 shows 13 (it adds every RETURN: too high by twice the 3 returned); the movement itself says 7. Only a count
    # can say which is true, so there is NO line: v2 keeps 7 and the history is counted for the store
    history = _only(plan)
    assert history.v1_on_hand == D(13) and history.v2_end == D(7) and history.lines == ()
    assert history.needs_store_count and plan.counts()[stock_history.COUNT_NEEDS_STORE_COUNT] == 1
    # a return that raises stock (a customer return) is a receipt and is not a known error
    back = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 2, 10, 12, day=2))
    assert back.rows[_id(2)].kind == "receipt" and not back.rows[_id(2)].return_decrease
    assert not _only(back).needs_store_count and _only(back).lines == ()


def test_a_count_line_posted_in_v1_after_the_error_settles_it_and_v1s_figure_then_wins() -> None:
    # v1 writes no movement when a count agrees with its screen (13): the posted count line is the only evidence
    movements = [mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2)]
    counted = plan_movements(movements, name_source="none", store_counts={(ITEM, WH): _t(5)})
    history = _only(counted)
    assert not history.needs_store_count and history.cutover is not None and history.cutover.quantity_delta == D(6)
    earlier = plan_movements(movements, name_source="none", store_counts={(ITEM, WH): _t(1)})
    assert _only(earlier).needs_store_count and _only(earlier).lines == ()  # a count BEFORE the error settles nothing


def test_2_5_4_a_count_on_a_return_history_gives_no_extra_line() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "RETURN", 3, 10, 7, day=2),
        mv(3, "COUNT_ADJUSTMENT", -6, 13, 7, day=3, unit=None),  # v1's screen showed 13; the store counted 7
    )
    count = plan.rows[_id(3)]
    assert count.refusal == stock_history.REFUSE_COUNT_NO_CHANGE  # listed by id: v2 refuses a zero movement
    history = _only(plan)
    assert history.no_change == 1 and history.counts == 0 and history.lines == ()
    assert history.v1_on_hand == D(7) == history.v2_end and not history.needs_store_count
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
    assert history.needs_store_count and history.v1_on_hand == D(3)  # v1 shows 3: no store count yet, so no line


def test_b1_starting_stock_is_never_added_to_v1s_figure() -> None:
    # v1 shows 3 (a receipt of 3, from 5 to 8). The store counts 8: v1's count writes +5 and now shows 8.
    plan = plan_of(
        mv(1, "RECEIPT", 3, 5, 8, day=1, unit=2),
        mv(2, "COUNT_ADJUSTMENT", 5, 3, 8, day=2, unit=None),
    )
    history = _only(plan)
    assert history.v1_on_hand == D(8) == history.v2_end == landed_total(plan)  # not 13
    assert [line.reason for line in history.lines] == [REASON_OPENING] and history.cutover is None
    assert plan.rows[_id(2)].refusal == stock_history.REFUSE_COUNT_NO_CHANGE
    assert not history.needs_store_count


def test_b3_a_same_day_issue_is_not_replayed_after_a_count_dated_midnight() -> None:
    # v1 dates a count at 00:00 of its day. Issue 4 at 10:00 (10 to 6); the store counts 3 that afternoon (6 to 3).
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 4, 10, 6, when=_t(2, 10)),
        mv(3, "COUNT_ADJUSTMENT", -3, 6, 3, when=_t(2, 0), created=_t(2, 15), unit=None),
    )
    history = _only(plan)
    assert history.refusal is None and plan.blocking_histories == 0  # by date alone it would go to -1 and be refused
    assert plan.rows[_id(3)].quantity_delta == D(-3) and plan.rows[_id(3)].quantity_after == D(3)
    assert history.v1_on_hand == D(3) == history.v2_end and history.lines == ()


def test_2_5_5_exactly_one_cutover_line_when_the_history_ends_wrong_and_none_when_clean() -> None:
    movements = [
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "ISSUE", 4, 10, 8, day=3),  # v1 stored 4, the shelf moved 2: v1's own sum is 6, the chain ends at 8
    ]
    # the chain does not reach v1's figure, so nothing proves 6: the history is HELD and gets no line (review E1)
    held = _only(plan_of(*movements))
    assert held.needs_store_count and held.lines == () and held.v2_end == D(8)
    # a store count posted in v1 after the last movement makes 6 the real stock: one cutover line then covers it
    plan = plan_movements(movements, name_source="none", store_counts={(ITEM, WH): _t(5)})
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
    # a count that leaves the shelf below zero is a whole-history named refusal too, and it blocks (R2)
    below = plan_of(mv(1, "RECEIPT", 2, 0, 2), mv(2, "COUNT_ADJUSTMENT", 0, 2, -1, day=2))
    assert _only(below).refusal == stock_history.REFUSE_NEGATIVE_AFTER_COUNT
    assert below.blocking_histories == 1  # R2: no ruling can accept it either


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
    "source_document_type",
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
        "source_document_type": None,
    }


def _world(rows=WORLD, *, ledger_debit_j1: int = 50, extra_ledger: bool = False, ledger=None):
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text(f"CREATE TABLE inventory_transaction ({', '.join(SRC_COLUMNS)})"))
    _insert(src, "inventory_transaction", [_source_row(*r) for r in rows])
    src.execute(
        sa.text(
            "CREATE TABLE posted_ledger_line (journal_entry_id TEXT, account_code TEXT, "
            "debit_amount NUMERIC, credit_amount NUMERIC)"
        )
    )
    for journal, debit, credit in ledger if ledger is not None else (("J1", ledger_debit_j1, 0), ("J2", 0, 20)):
        src.execute(
            sa.text("INSERT INTO posted_ledger_line VALUES (:j, '1300', :d, :c)"),
            {"j": journal, "d": debit, "c": credit},
        )
    if extra_ledger:
        src.execute(sa.text("INSERT INTO posted_ledger_line VALUES ('J9', '1300', 7, 0)"))
    # v1 posted a store count of I6 after its last movement: its figure (6) is then the real stock, and v2's chain
    # (8) differs from it, so one cutover line covers the difference (the only way a plain mismatch is settled)
    src.execute(sa.text("CREATE TABLE inventory_count (count_id TEXT, status TEXT, posted_at TEXT)"))
    src.execute(
        sa.text("CREATE TABLE inventory_count_line (count_id TEXT, item_id TEXT, warehouse_id TEXT, lot_id TEXT)")
    )
    src.execute(sa.text("INSERT INTO inventory_count VALUES ('c1', 'POSTED', '2026-01-09 00:00:00')"))
    src.execute(sa.text("INSERT INTO inventory_count_line VALUES ('c1', :i, :w, NULL)"), {"i": WORLD[-1][1], "w": WH})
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
        stock_history.DETAIL_LINE_WITHOUT_LOT: 0,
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
        (
            stock_history.COUNT_NEEDS_STORE_COUNT,
            "inventory_transaction",
            MOVEMENTS,
        ): 1,  # the history that started with 5
    }

    def build(blocks: int, unsettled: int = 0, not_rebuilt: int = 0) -> dict:
        return census.build_table_census(
            paid_claims_payable=0,
            walk_incomplete=0,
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
            stock_history_unsettled=unsettled,
            stock_balances_not_rebuilt=not_rebuilt,
        )

    plan = maps.stock_plan()
    assert plan is not None and plan.blocking_histories == 1
    clean = build(0)
    assert clean["proven"], clean["failures"]  # nothing else is wrong with this run ...
    section = build(plan.blocking_histories)  # ... so the negative on-hand history alone keeps it unproven
    assert section["proven"] is False and section["failures"]["stock_history_negative_on_hand"] == 1
    # a production run is also held by a history that needs a store count (the cli passes it only for production)
    assert plan.unsettled_histories == 1
    held = build(0, plan.unsettled_histories)
    assert held["proven"] is False and held["failures"]["stock_history_needs_store_count"] == 1
    # E3: a run that is not a rehearsal is unproven while the balances cannot be rebuilt, whatever else is clean
    not_rebuilt = build(0, 0, 1)
    assert not_rebuilt["proven"] is False and not_rebuilt["failures"]["stock_balances_not_rebuilt"] == 1
    assert clean["failures"]["stock_balances_not_rebuilt"] == 0
    families = rejection_gate.collect_families(census.attribute_exceptions([report], ()), section)
    codes = {key[3] for key in families}
    assert codes == {
        f"transform_queue:{stock_history.REFUSE_NEGATIVE_ON_HAND}",
        f"transform_queue:{stock_history.REFUSE_COUNT_NO_CHANGE}",
        f"assumption:{stock_history.DETAIL_OPENING}",
        f"assumption:{stock_history.DETAIL_CUTOVER}",
        f"assumption:{stock_history.COUNT_NEEDS_STORE_COUNT}",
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


def test_r3_a_history_that_landed_in_part_is_a_finding_not_silence() -> None:
    src, dst = _world()
    _land(src, dst)
    _mint(src, dst)
    # the lot did not land, so its movement is refused by the foreign key while the rest of the history landed
    dst.execute(sa.text("DELETE FROM mod_inventory.stock_movements WHERE id = :i"), {"i": _id(1)})
    dst.execute(sa.text("DELETE FROM mod_inventory.lots WHERE id = :i"), {"i": LOT})
    result = reconcile(src, dst)
    assert Finding("history_partly_landed", f"{I1}:{WH}") in result.findings and not result.balanced
    assert dict(result.by_reason)[stock_history.REFUSE_PARENT_NOT_LANDED] == 1


def test_a_posted_supplier_return_is_a_named_cause_of_the_value_gap_not_unexplained() -> None:
    # v1 DEBITED the posted return to account 1300 (as goods in); v2 credits it: the difference is twice its value
    rows = (
        (1, I1, "RECEIPT", 10, 0, 10, 1, 5, None, "J1"),
        (2, I1, "RETURN", 3, 10, 7, 2, 5, None, "J2"),
    )
    src, dst = _world(rows, ledger=(("J1", 50, 0), ("J2", 15, 0)))
    _land(src, dst)
    _mint(src, dst)
    result = reconcile(src, dst)
    assert result.findings == () and result.histories_needing_store_count == 1
    value = result.value
    assert value is not None and (value.gap, value.posted_returns, value.unexplained) == (D(-30), D(-30), D(0))


def test_the_v1_sum_is_read_again_by_sql_and_a_settled_history_must_equal_it() -> None:
    src, dst = _world()
    _land(src, dst)
    _mint(src, dst)
    assert stock_history._v1_sums(src)[(I1, WH)] == D(6)
    dst.execute(sa.text("UPDATE mod_inventory.stock_movements SET quantity_delta = 11 WHERE id = :i"), {"i": _id(1)})
    assert "history_quantity_differs" in {f.kind for f in reconcile(src, dst).findings}


def test_m1_the_cutover_is_dated_at_the_latest_creation_time_not_a_mistyped_movement_date() -> None:
    plan = plan_movements(
        [
            mv(1, "RECEIPT", 10, 0, 10, day=1),
            mv(2, "ISSUE", 4, 10, 8, when=datetime(2099, 1, 1, tzinfo=UTC), created=_t(3)),
        ],
        name_source="none",
        store_counts={(ITEM, WH): _t(5)},  # settled by a posted count, so the history has its cutover line
    )
    assert plan.cutover_at == _t(3) and _only(plan).cutover.occurred_at == _t(3)


def test_m2_an_adjustment_with_before_equal_after_and_a_quantity_is_not_a_count() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10), mv(2, "ADJUSTMENT", 2, 10, 10, day=2, unit=None))
    assert not stock_history.is_count(plan.movements[_id(2)])
    assert plan.rows[_id(2)].refusal == stock_history.REFUSE_NO_CHANGE  # listed, never set as a level


def test_r5_a_history_whose_last_recorded_quantity_is_not_the_figure_v1_shows_is_listed() -> None:
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 4, 10, 8, day=2))
    history = _only(plan)
    assert history.last_after_differs and history.affected and history.v1_last_after == D(8)
    detail = stock_history.histories_detail(plan)["affected"][0]
    assert (detail["v1_shown"], detail["v1_last_recorded_after"]) == ("6", "8")
    assert D(detail["movements_say"]) == 8 and detail["last_recorded_after_differs_from_shown"]


def test_m3_a_line_for_a_history_that_moves_lots_is_counted_because_it_carries_no_lot() -> None:
    src, dst = _world(((1, I1, "RECEIPT", 3, 5, 8, 1, 2, LOT, None),))
    _land(src, dst)
    result = _mint(src, dst)
    assert result.created == 1 and result.details[stock_history.DETAIL_LINE_WITHOUT_LOT] == 1
    assert census.MINT_ASSUMPTION_TABLES[stock_history.STEP][1] == MOVEMENTS


def test_the_receipt_section_holds_counts_only_the_side_file_is_private_and_a_write_failure_is_named(tmp_path) -> None:
    import hashlib
    import json
    import stat

    from erp_v2.importer import cli

    src, dst = _world()
    src.execute(sa.text("CREATE TABLE item (item_id TEXT, item_code TEXT)"))
    src.execute(sa.text("INSERT INTO item VALUES (:i, 'ITEM-FIVE')"), {"i": I5})
    maps = EnrolmentMaps(src, dst)
    maps.get("stock_movement_basis")
    receipt = tmp_path / "receipt.json"
    section = cli._stock_history_receipt(maps, src, receipt, lines_made=False)
    side = tmp_path / ("receipt.json" + cli.STOCK_HISTORY_FILE_SUFFIX)
    assert stat.S_IMODE(side.stat().st_mode) == 0o600
    assert section["side_file_sha256"] == hashlib.sha256(side.read_bytes()).hexdigest()
    assert "ITEM-FIVE" in side.read_text() and "ITEM-FIVE" not in json.dumps(section, default=str)
    assert I5 not in json.dumps(section, default=str) and _id(5) not in json.dumps(section, default=str)
    assert section["named_lines_not_made"] == 2  # planned lines nobody made (no --mint): the run is incomplete
    made = cli._stock_history_receipt(maps, src, receipt, lines_made=True)
    assert made["named_lines_not_made"] == 0
    failed = cli._stock_history_receipt(maps, src, tmp_path / "missing" / "receipt.json", lines_made=True)
    assert failed["side_file_error"] == "FileNotFoundError"  # named: the run cannot be accepted
    assert cli._stock_history_receipt(EnrolmentMaps(src, dst), src, receipt, lines_made=True) == {"ran": False}


# --- review round 2 (Addendum 1) ---------------------------------------------------------------------------------


def test_c1_a_count_after_the_extra_stock_absorbs_it_so_the_cancelling_line_is_not_made() -> None:
    # ERPNext order: issue 4 (10 -> 6), receipt 10 (0 -> 10), then a count of 8. The importer opens with 4: 4 - 4 + 10
    # = 10, the count takes it to 8. v1's ERPNext count moves the level, so the history needs a store count.
    plan = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-2"),
        mv(3, "ADJUSTMENT", 0, 8, 8, day=3, name="SLE-3", unit=5, total=40),
    )
    history = _only(plan)
    assert history.needs_store_count and history.opening is not None and history.opening.quantity_delta == D(4)
    assert history.cutover is None and history.v2_end == D(8) == landed_total(plan)  # not 4


def test_c1_the_cancelling_line_never_takes_the_level_below_zero() -> None:
    # receipt 2 (0 -> 2), then a supplier return of 3 (5 -> 2) that v1 adds back (it shows 5). Opening 1: 1 + 2 - 3 = 0.
    plan = plan_of(mv(1, "RECEIPT", 2, 0, 2, day=1), mv(2, "RETURN", 3, 5, 2, day=2))
    history = _only(plan)
    assert history.needs_store_count and history.opening is not None and history.opening.quantity_delta == D(1)
    assert history.cutover is None and history.v2_end == D(0) == landed_total(plan)  # the old rule gave -1
    assert stock_history.summary(plan)["cutover_lines_cancelling_an_opening"] == 0


def test_c1_without_a_count_the_cancelling_line_takes_back_the_opening_and_is_counted() -> None:
    # issue 4 (10 -> 6), receipt 10 (0 -> 10), supplier return 2 (6 -> 4): real stock 0 + 10 - 4 - 2 = 4, the movements
    # say 8 with the importer's opening 4 in place. The cancelling line takes the 4 back, and the receipt counts it.
    plan = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-2"),
        mv(3, "RETURN", 2, 6, 4, day=3, name="SLE-3"),
    )
    history = _only(plan)
    assert history.needs_store_count and history.cutover is not None and history.cutover.quantity_delta == D(-4)
    assert history.v2_end == D(4) == landed_total(plan) and history.cancels_opening
    assert history.movements_say == D(4)  # C4: the movements alone, without the importer's own 4
    assert stock_history.summary(plan)["cutover_lines_cancelling_an_opening"] == 1


def test_c2_what_settled_each_history_is_recorded_and_counted() -> None:
    by_movement = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "RETURN", 3, 10, 7, day=2),
        mv(3, "COUNT_ADJUSTMENT", -6, 13, 7, day=3, unit=None),
    )
    assert _only(by_movement).settled_by == "count_movement"
    movements = [mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2)]
    by_line = plan_movements(movements, name_source="none", store_counts={(ITEM, WH): _t(5)})
    assert _only(by_line).settled_by == "posted_count_line"
    unsettled = plan_movements(movements, name_source="none")
    assert _only(unsettled).settled_by is None
    summary = stock_history.summary(by_line)
    assert (summary["settled_by_count_movement"], summary["settled_by_posted_count_line"]) == (0, 1)
    assert stock_history.summary(by_movement)["settled_by_count_movement"] == 1
    assert stock_history.histories_detail(by_line)["affected"][0]["settled_by"] == "posted_count_line"


def test_c3_a_count_of_one_lot_does_not_settle_the_item() -> None:
    receipt, ret = mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2)
    whole = mv(3, "COUNT_ADJUSTMENT", -6, 13, 7, day=3, unit=None)
    one_lot = replace(whole, lot=LOT)
    assert not _only(plan_of(receipt, ret, whole)).needs_store_count
    assert _only(plan_of(receipt, ret, one_lot)).needs_store_count


def test_c3_a_posted_count_line_of_one_lot_is_not_a_count_of_the_item() -> None:
    src = sa.create_engine("sqlite://").connect()
    src.execute(sa.text("CREATE TABLE inventory_count (count_id TEXT, status TEXT, posted_at TEXT)"))
    src.execute(
        sa.text("CREATE TABLE inventory_count_line (count_id TEXT, item_id TEXT, warehouse_id TEXT, lot_id TEXT)")
    )
    src.execute(sa.text("INSERT INTO inventory_count VALUES ('c1', 'POSTED', '2026-01-09T00:00:00')"))
    src.execute(sa.text("INSERT INTO inventory_count_line VALUES ('c1', :i, :w, :l)"), {"i": ITEM, "w": WH, "l": LOT})
    assert stock_history.posted_counts(src) == {}
    src.execute(sa.text("INSERT INTO inventory_count_line VALUES ('c1', :i, :w, NULL)"), {"i": ITEM, "w": WH})
    assert list(stock_history.posted_counts(src)) == [(ITEM, WH)]
    # an extract without the lot column has no lot lines at all: the plain line still counts
    old = sa.create_engine("sqlite://").connect()
    old.execute(sa.text("CREATE TABLE inventory_count (count_id TEXT, status TEXT, posted_at TEXT)"))
    old.execute(sa.text("CREATE TABLE inventory_count_line (count_id TEXT, item_id TEXT, warehouse_id TEXT)"))
    old.execute(sa.text("INSERT INTO inventory_count VALUES ('c1', 'POSTED', '2026-01-09T00:00:00')"))
    old.execute(sa.text("INSERT INTO inventory_count_line VALUES ('c1', :i, :w)"), {"i": ITEM, "w": WH})
    assert list(stock_history.posted_counts(old)) == [(ITEM, WH)]


def test_c4_the_movements_say_figure_leaves_out_the_importers_own_opening_stock() -> None:
    # receipt 10 (0 -> 10) after an issue of 4 from stock the history never recorded (10 -> 6), with a supplier return
    # of 2: the movements alone say 10 - 4 - 2 = 4; with the importer's opening 4 in place the level reads 8.
    plan = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-2"),
        mv(3, "RETURN", 2, 6, 4, day=3, name="SLE-3"),
    )
    assert _only(plan).movements_say == D(4)
    # stock the history really started with (v1's before of the first movement) is not "extra": 5 + 3 = 8
    started = plan_of(mv(1, "RECEIPT", 3, 5, 8, day=1, unit=2))
    assert _only(started).movements_say == D(8)


def test_c6_the_named_lines_count_as_made_only_when_the_step_was_not_refused_or_blocked() -> None:
    from erp_v2.importer import cli
    from erp_v2.importer.minting import MintResult

    step = stock_history.STEP
    assert cli._stock_lines_made((MintResult(step, created=2),))
    assert not cli._stock_lines_made(())  # no --mint: the step never ran
    assert not cli._stock_lines_made((MintResult(step, refused="mint_refused"),))
    assert not cli._stock_lines_made((MintResult(step, blockers=["x"]),))
    assert not cli._stock_lines_made((MintResult("another_step", created=2),))


def test_a_production_or_any_other_non_rehearsal_run_is_held_by_unsettled_histories() -> None:
    from erp_v2.importer import cli

    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "RETURN", 3, 10, 7, day=2))
    assert plan.unsettled_histories == 1
    assert cli._stock_unsettled(plan, "rehearsal") == 0
    assert cli._stock_unsettled(plan, "production") == 1
    assert cli._stock_unsettled(plan, "anything-else") == 1  # not "== production": every non-rehearsal run is held
    assert cli._stock_unsettled(None, "production") == 0


# --- review round 3 (Addendum 2) ---------------------------------------------------------------------------------


def _erpnext_order(count: int | None, last_issue: bool = True, count_name: str = "SLE-3"):
    """Issue 4 (10 -> 6), receipt 10 (0 -> 10), an optional ERPNext count, an optional issue of 3: the opening is 4."""

    rows = [
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-2"),
    ]
    if count is not None:
        rows.append(mv(3, "ADJUSTMENT", 0, count, count, day=3, name=count_name, unit=5, total=5 * count))
    if last_issue:
        rows.append(mv(4, "ISSUE", 3, count if count is not None else 10, (count or 10) - 3, day=4, name="SLE-4"))
    return plan_of(*rows)


def test_d7_trace_d_a_count_of_8_then_an_issue_of_3_ends_at_5_and_is_held() -> None:
    # opening 4: 0, 10, count 8 (lands -2), issue 3 -> 5. v1 shows -4 + 10 + 0 - 3 = 3 (its sum ignores the count).
    plan = _erpnext_order(8)
    history = _only(plan)
    assert history.opening is not None and history.opening.quantity_delta == D(4)
    assert history.v1_on_hand == D(3) and history.needs_store_count and history.cutover is None
    assert history.v2_end == D(5) == landed_total(plan)


def test_d7_trace_e_a_count_of_10_that_looks_like_no_change_is_still_a_v1_error_and_ends_at_7() -> None:
    # opening 4: 0, 10, the count says 10 (the replay is already at 10, so it lands as "no change"), issue 3 -> 7.
    # v1's own level is 6 at the count (-4 + 10), so 10 disagrees with it: v1's sum ignores the count (shows 3).
    plan = _erpnext_order(10)
    history = _only(plan)
    assert plan.rows[_id(3)].refusal == stock_history.REFUSE_COUNT_NO_CHANGE
    assert history.v1_on_hand == D(3) and history.needs_store_count
    assert history.cutover is None and history.v2_end == D(7) == landed_total(plan)  # not 3
    assert plan.counts()[stock_history.COUNT_NEEDS_STORE_COUNT] == 1


def test_d7_a_count_with_names_out_of_time_order_is_held_even_when_it_agrees_with_v1s_level() -> None:
    # the count says 6 = -4 + 10, so v1 may be right, but the names put the issue before the receipt: the recorded steps
    # do not read as one path in name order, so nothing proves v1's figure (review E1: the safe side). v2 ends at 6.
    plan = _erpnext_order(6, last_issue=False)
    history = _only(plan)
    assert history.needs_store_count and history.hold_reason == stock_history.HOLD_ORDER_UNPROVEN
    assert history.cutover is None and history.v2_end == D(6) == landed_total(plan)
    assert plan.rows[_id(3)].quantity_delta == D(-4)


def test_d7_without_the_importers_extra_stock_the_count_is_judged_as_before() -> None:
    # no opening needed: receipt 10, issue 3, count 5 against v1's level 7 is a known error; a count of 7 is not
    base = [mv(1, "RECEIPT", 10, 0, 10, day=1), mv(2, "ISSUE", 3, 10, 7, day=2)]
    assert _only(plan_of(*base, mv(3, "ADJUSTMENT", 0, 5, 5, day=3, unit=5, total=25))).needs_store_count
    agreeing = _only(plan_of(*base, mv(3, "ADJUSTMENT", 0, 7, 7, day=3, unit=5, total=35)))
    assert not agreeing.needs_store_count and agreeing.v2_end == D(7)


def test_d7_opening_needed_a_count_then_movements_that_go_negative_again_is_refused_by_name() -> None:
    # opening 4: 0, 10, count 5 (lands -5), issue 6 (5 -> -1): the history is refused whole, never a silent line
    plan = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-2"),
        mv(3, "ADJUSTMENT", 0, 5, 5, day=3, name="SLE-3", unit=5, total=25),
        mv(4, "ISSUE", 6, 5, -1, day=4, name="SLE-4"),
    )
    history = _only(plan)
    assert history.refusal == stock_history.REFUSE_NEGATIVE_AFTER_COUNT and plan.blocking_histories == 1
    assert history.lines == () and all(r.refusal is not None for r in plan.rows.values())


def test_d6_a_count_of_one_lot_is_an_ordinary_change_and_never_resets_the_item() -> None:
    # receipt 10, supplier return 3: real stock 7, v1 shows 13. A one-lot count finds 1 missing (13 -> 12): v2 7 -> 6.
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "RETURN", 3, 10, 7, day=2),
        mv(3, "COUNT_ADJUSTMENT", -1, 13, 12, day=3, unit=None, lot=LOT),
    )
    history = _only(plan)
    assert not stock_history.is_count(plan.movements[_id(3)])
    assert history.counts == 0 and plan.rows[_id(3)].quantity_delta == D(-13 + 12)  # after minus before: -1
    assert history.needs_store_count and history.cutover is None  # still held: nothing settled it
    assert history.v1_on_hand == D(12) and history.v2_end == D(6) == landed_total(plan)  # not 12
    whole = replace(plan.movements[_id(3)], lot=None)
    assert stock_history.is_count(whole)


# --- review round 4 (Addendum 3): one hold rule --------------------------------------------------------------------


def test_e1_starting_stock_used_up_first_is_held_and_lands_at_the_figure_its_movements_support() -> None:
    # issue 10 (10 -> 0), receipt 5 (0 -> 5), receipt 8 (5 -> 13): the real stock is 13 (the shelf started with 10),
    # v1 shows -10 + 5 + 8 = 3. The old rule settled on 3; the recorded steps never join 0 -> 3, so it is held, and
    # the steps begin at 10 (review F1), so v2 lands at 13 and the store's list shows 13 next to v1's 3.
    plan = plan_of(
        mv(1, "ISSUE", 10, 10, 0, day=1, name="SLE-1"),
        mv(2, "RECEIPT", 5, 0, 5, day=2, name="SLE-2"),
        mv(3, "RECEIPT", 8, 5, 13, day=3, name="SLE-3"),
    )
    history = _only(plan)
    assert history.v1_on_hand == D(3) and history.needs_store_count and history.settled_by is None
    assert history.hold_reason == stock_history.HOLD_STEPS_BROKEN
    assert history.v2_end == D(13) == landed_total(plan) and history.cutover is None
    assert history.movements_say == D(13) and history.starts_above_zero
    detail = stock_history.histories_detail(plan)["affected"][0]
    assert (D(detail["v1_shown"]), D(detail["movements_say"])) == (3, 13)


def test_e1_an_erpnext_count_with_the_earlier_name_is_held_when_the_dates_disagree() -> None:
    # receipt 1 (0 -> 1, name SLE-2, day 1), then a count of 0 (name SLE-1, day 2): real stock 0, v1 shows 1
    plan = plan_of(
        mv(1, "RECEIPT", 1, 0, 1, day=1, name="SLE-2"),
        mv(2, "ADJUSTMENT", 0, 0, 0, day=2, name="SLE-1", unit=5, total=0),
    )
    history = _only(plan)
    assert history.needs_store_count and history.hold_reason == stock_history.HOLD_ORDER_UNPROVEN


def test_e1_a_swapped_pair_without_a_count_is_still_settled() -> None:
    plan = plan_of(
        mv(1, "ISSUE", 4, 10, 6, day=1, name="SLE-2"),
        mv(2, "RECEIPT", 10, 0, 10, day=2, name="SLE-1"),
    )
    assert not _only(plan).needs_store_count


def test_e2_a_history_with_a_one_lot_count_is_always_held_even_after_a_later_whole_count() -> None:
    lot_count = mv(2, "COUNT_ADJUSTMENT", -1, 10, 9, day=2, unit=None, lot=LOT)
    whole_count = mv(3, "COUNT_ADJUSTMENT", 0, 9, 9, day=3, unit=None)
    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1), lot_count, whole_count)
    history = _only(plan)
    assert history.needs_store_count and history.hold_reason == stock_history.HOLD_LOT_COUNT
    assert history.settled_by is None


def test_the_dry_run_shows_how_many_histories_are_held_and_why() -> None:
    plan = plan_of(
        mv(1, "RECEIPT", 10, 0, 10, day=1),
        mv(2, "RETURN", 3, 10, 7, day=2),  # steps do not join
        mv(3, "RECEIPT", 4, 0, 4, day=1, item=_id(0x12)),
        mv(4, "COUNT_ADJUSTMENT", -1, 4, 3, day=2, unit=None, lot=LOT, item=_id(0x12)),  # a one-lot count
        mv(5, "RECEIPT", 4, 0, 4, day=1, item=_id(0x13)),  # clean
    )
    held = stock_history.summary(plan)["held_by_reason"]
    assert held == {
        stock_history.HOLD_LOT_COUNT: 1,
        stock_history.HOLD_STEPS_BROKEN: 1,
        stock_history.HOLD_ORDER_UNPROVEN: 0,
        stock_history.HOLD_COUNT_NOT_FINAL: 0,
    }
    assert sum(held.values()) == plan.unsettled_histories == 2
    side = stock_history.histories_detail(plan)["affected"]
    assert {a["hold_reason"] for a in side if a["needs_store_count"]} == {
        stock_history.HOLD_LOT_COUNT,
        stock_history.HOLD_STEPS_BROKEN,
    }


def _history_rows(start: int, erpnext, own, names):
    """The rows ERPNext and then v1 would have written while the real stock moved (review F2).

    ERPNext records its own balance (the real stock, from ``start``). v1's figure ("shown") is the sum of v1's signed
    quantities: it starts at 0, adds every supplier return and ignores an ERPNext count. v1's own rows record that
    figure as their before and after, and v1 refuses an issue above it. Returns (rows, real stock, the time v1 posted
    a count line or None); None when the sequence cannot happen."""

    if start and not erpnext:
        return None  # no row would show this stock: nothing in the data can reveal it
    real, shown, rows, n, counted_at = start, 0, [], 0, None
    for kind, q in erpnext:
        n += 1
        name = names[n - 1]
        if kind == "R":
            rows.append(mv(n, "RECEIPT", q, real, real + q, day=n, name=name))
            real += q
            shown += q
        elif kind in ("I", "T"):
            if q > real:
                return None
            word = "ISSUE" if kind == "I" else "RETURN"
            rows.append(mv(n, word, q, real, real - q, day=n, name=name))
            real -= q
            shown += q if kind == "T" else -q
        else:
            rows.append(mv(n, "ADJUSTMENT", 0, q, q, day=n, name=name, unit=5, total=0))
            real = q
    for kind, q in own:
        n += 1
        if kind == "r":
            rows.append(mv(n, "RECEIPT", q, shown, shown + q, day=n))
            real += q
            shown += q
        elif kind == "i":
            if q > real or q > shown:
                return None  # v1 refuses an issue above the figure it shows
            rows.append(mv(n, "ISSUE", q, shown, shown - q, day=n))
            real -= q
            shown -= q
        else:
            if q != shown:
                rows.append(mv(n, "COUNT_ADJUSTMENT", q - shown, shown, q, day=n, unit=None))
            real = shown = q
            counted_at = _t(n)  # v1 posts the count line, also when it agrees and writes no movement
    return (rows, real, counted_at) if rows else None


def test_e1_enumeration_a_settled_history_always_ends_at_the_real_stock() -> None:
    """Every history of up to 3 movements (ERPNext rows first, then v1's own), from 0 or 2 units of starting stock and
    every order of the ERPNext names, judged against a simulator that follows the real stock. The invariant: when a
    history is NOT held, v1's figure and v2's end are both the real stock; a held history ends at or above zero."""

    from itertools import permutations, product

    erpnext_ops = [(k, q) for k in "RIT" for q in (1, 2)] + [("C", q) for q in range(4)]
    own_ops = [(k, q) for k in "ri" for q in (1, 2)] + [("c", q) for q in range(4)]
    checked = held = 0
    for total in range(1, 4):
        for erpnext_count in range(total + 1):
            for erpnext, own in product(
                product(erpnext_ops, repeat=erpnext_count), product(own_ops, repeat=total - erpnext_count)
            ):
                for start in (0, 2):
                    for names in permutations([f"SLE-{i}" for i in range(1, erpnext_count + 1)]):
                        built = _history_rows(start, erpnext, own, names)
                        if built is None:
                            continue
                        rows, real, counted_at = built
                        plan = plan_movements(
                            rows,
                            name_source="sync_entity",
                            store_counts=None if counted_at is None else {(ITEM, WH): counted_at},
                        )
                        history = _only(plan)
                        context = (start, erpnext, own, names)
                        if history.refusal is not None:
                            assert history.refusal in (
                                stock_history.REFUSE_NEGATIVE_ON_HAND,
                                stock_history.REFUSE_NEGATIVE_AFTER_COUNT,
                            ), context
                            continue
                        checked += 1
                        assert history.v2_end >= 0 and landed_total(plan) == history.v2_end, context
                        assert all(r.quantity_after >= 0 for r in plan.rows.values() if r.refusal is None), context
                        if history.needs_store_count:
                            held += 1
                            assert history.cutover is None or history.cancels_opening, context
                            assert history.hold_reason in stock_history.HOLD_REASONS, context
                        else:
                            assert history.v1_on_hand == D(real) == history.v2_end, context
    assert checked > 1000 and held > 0


def test_the_stock_section_alone_can_keep_a_run_incomplete_and_unaccepted() -> None:
    from erp_v2.importer import cli

    assert not cli._stock_section_blocks({"ran": True, "named_lines_not_made": 0})
    assert not cli._stock_section_blocks({"ran": False})
    assert cli._stock_section_blocks({"ran": True, "named_lines_not_made": 2})
    assert cli._stock_section_blocks({"ran": True, "named_lines_not_made": 0, "side_file_error": "OSError"})
    source = Path(cli.__file__).read_text()
    assert source.count("not _stock_section_blocks(stock_section)") == 2  # `complete` and `accepted`
    assert "and not asset_reconciliation_failed" in source  # the asset reconciliation keeps both of its own


def test_f3_the_balances_failure_is_for_every_run_that_is_not_a_rehearsal() -> None:
    from erp_v2.importer import cli

    plan = plan_of(mv(1, "RECEIPT", 10, 0, 10, day=1))
    assert cli._stock_balances_not_rebuilt(plan, "rehearsal") == 0
    assert cli._stock_balances_not_rebuilt(plan, "production") == 1
    assert cli._stock_balances_not_rebuilt(plan, "anything-else") == 1
    assert cli._stock_balances_not_rebuilt(None, "production") == 0
    assert cli._stock_balances_not_rebuilt(plan_of(), "production") == 0  # no stock movements in the run


def _one(*rows, counted: datetime | None = None):
    store = None if counted is None else {(ITEM, WH): counted}
    return _only(plan_movements(rows, name_source="sync_entity", store_counts=store))


def test_r5_the_names_must_prove_the_order_too_not_only_the_dates() -> None:
    # real: 2 -> 0 -> 2. The names are right and the dates are swapped, so by date alone it reads 0 -> 2 -> 0.
    history = _one(
        mv(1, "ISSUE", 2, 2, 0, day=2, name="SLE-1"),
        mv(2, "RECEIPT", 2, 0, 2, day=1, name="SLE-2"),
    )
    assert history.v1_on_hand == D(0) and history.hold_reason == stock_history.HOLD_ORDER_UNPROVEN


def test_r5_a_count_settles_nothing_that_was_imported_after_it() -> None:
    rows = (
        mv(1, "RECEIPT", 10, 0, 10, day=1, name="SLE-1"),
        mv(2, "RETURN", 3, 10, 7, day=4, name="SLE-2"),
    )
    assert _one(*rows, counted=_t(2)).needs_store_count  # counted before the return was imported
    assert _one(*rows, counted=_t(5)).settled_by == "posted_count_line"


def test_r5_v1s_own_backdated_rows_that_net_to_zero_stay_settled() -> None:
    # v1 wrote the receipt first; the issue carries an earlier date. Creation order decides, so nothing is in doubt.
    rows = (
        mv(1, "RECEIPT", 2, 0, 2, day=5, created=_t(5)),
        mv(2, "ISSUE", 2, 2, 0, day=3, created=_t(6)),
    )
    assert not _one(*rows).needs_store_count


def test_r5_where_the_recorded_steps_begin() -> None:
    def steps(*pairs, days=None):
        days = days or range(1, len(pairs) + 1)
        return [
            mv(n, "RECEIPT" if a > b else "ISSUE", abs(a - b), b, a, day=d, name=f"SLE-{n}")
            for n, ((b, a), d) in enumerate(zip(pairs, days, strict=True), start=1)
        ]

    start = stock_history._path_start
    assert start(steps((10, 0), (0, 5), (5, 13))) == D(10) == start(steps((0, 5), (5, 13), (10, 0)))  # any order
    assert start(steps((2, 0), (0, 2))) == D(2)  # a closed path: name and date order agree
    assert start(steps((2, 0), (0, 2), days=(2, 1))) is None  # they disagree: it could begin at 2 or at 0
    assert start(steps((0, 2), (5, 6), (6, 5))) is None  # two separate paths: nothing fixes the start
    assert start(steps((0, 2), (1, 0), (2, 1))) is None  # closed, but not in the order of the names
    assert start(steps((0, 2), (1, 0), (2, 1), days=(1, 3, 2))) is None  # the dates join, the names do not
    assert start([]) is None


def test_r5_rows_not_recognised_as_erpnexts_must_prove_where_they_begin() -> None:
    # 2 -> 0 -> 2 with no name and an unknown voucher type: v1 shows 0 and refuses such an issue, so it was imported
    strange = _one(
        mv(1, "ISSUE", 2, 2, 0, day=1, voucher="Job Card"), mv(2, "RECEIPT", 2, 0, 2, day=2, voucher="Job Card")
    )
    assert strange.hold_reason == stock_history.HOLD_ORDER_UNPROVEN and strange.v2_end == D(2)
    used_up = _one(
        mv(1, "ISSUE", 10, 10, 0, day=1), mv(2, "RECEIPT", 5, 0, 5, day=2), mv(3, "RECEIPT", 8, 5, 13, day=3)
    )
    assert used_up.needs_store_count and used_up.v2_end == D(13) == used_up.movements_say
    # v1's own rows that net to zero begin at v1's figure: settled
    assert not _one(mv(1, "RECEIPT", 2, 0, 2, day=1), mv(2, "ISSUE", 2, 2, 0, day=2)).needs_store_count
