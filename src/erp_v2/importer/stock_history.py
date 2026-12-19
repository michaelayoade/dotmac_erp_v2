"""Stock history (importer-fix PR 7, design c0-asset-stock-design section 2, Michael's rulings of 2026-12-19).

v1 ``inv.inventory_transaction`` becomes ``mod_inventory.stock_movements``. Every movement lands or is listed by id
once; nothing is dropped to make a history add up. This module holds the pure rules, so the import map, the named
lines, the receipt and the reconciliation judge a history the same way.

The rule (design 2.2), checked against the v1 code (``wac_valuation.py``, ``balance.py``, ``count.py``):

1. **Land every movement.** The change is v1's quantity after minus before (never the stored quantity, whose sign
   depends on the type). A break between two neighbouring rows never refuses anything.
2. **Order** is v1's own valuation order: the ERPNext name of the movement (v1 ``sync_entity``, else the row's own
   ``erpnext_id``; movements without one last), then the movement date, then the creation time, then the id. Only the
   code-point order of the names is used (v1 follows the database collation): the order can only change whether a
   history goes below zero and the costs, never the final quantity of plain movements.
3. **A stock count sets the level.** A count is a COUNT_ADJUSTMENT, or an ADJUSTMENT whose before equals its after
   (v1's valuation treats exactly those as "set the level"). Its counted level is its quantity after; the change that
   lands is the counted level minus v2's running level. A count that changes nothing is listed, not landed, because
   v2 refuses a zero movement. Any other movement with before = after is listed the same way (v1 would infer a sign
   from the stored quantity; here that is never guessed).
4. **Starting stock.** If a history starts above zero (its first movement's quantity before, and no movement of it
   starts from an empty shelf: otherwise times are swapped) or would go below zero before its first count, ONE
   named opening line is added before its first movement, just large enough.
5. **End check.** v2's end must equal v1's on-hand (v1 ``get_on_hand``: the stored quantity, signed by type, plus the
   stock a history started with, which that sum cannot see). If not,
   ONE named line at the cutover covers the difference. The cutover is the latest movement date of the extract (the
   manifest holds no other date), so the line is deterministic.
6. **Refuse by name only where v1's on-hand is itself negative** (the whole history is listed, and the census cannot
   be proven while any such history exists: that cannot be ruled away).

**The invariant, and the one hold rule** (review E1; ``_figure_is_proven``). Two figures matter: v1's figure (what v1
shows) and what the movements say (the changes added up, each whole count setting the level, none of the importer's
own opening stock). A history is *settled* when v1's figure is PROVEN right, and then v2 ends at it; otherwise it is
*held* and v2 ends at what the movements say, never below zero. The running level never goes below zero and the landed
rows and lines add up to v2's end. v1's figure is proven only if the recorded before/after steps of the imported
(ERPNext) rows join into ONE path from 0 to the figure v1 took over, the steps of v1's own rows join from there to
v1's figure, and (where the steps alone do not fix the ends) the order by name and by date also joins; or a later whole
count exists after every imported row and v1's steps after it join. A supplier return, a count that disagrees, starting
stock used up first, a missing row, or a count of one lot all break the path, so no list of known mistakes is needed.
The limit: when ERPNext names are out of time order, the dates are equal AND the history holds a count or nets to zero,
the data holds no proof either way; such a history can still settle on a wrong figure.

Named lines are ``adjustment`` movements with the source reference ``legacy-stock-line:<reason>:<item>:<warehouse>``
(reason ``opening_line`` or ``cutover_line``); they are never a receipt, an issue or a sale. Their quantity is the
whole of what they carry: the history is the (item, warehouse) in the reference.

Value (design 2.4): goods in at the recorded cost; goods out at the recorded cost, or at the running average where v1
recorded none, never more than the value left; at zero quantity the value is zero. A named opening line takes the
history's first recorded cost, a cutover line the running average. Nothing is posted and no ledger line changes. The
reconciliation splits the gap to ledger account 1300 into named causes and an unexplained rest that is never plugged.

Counts, ids, codes and names only: no value reaches a refusal reason or a count."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

MAP_NAME: Final = "stock_movement_basis"
STEP: Final = "stock_history_lines"
LINE_SOURCE_PREFIX: Final = "legacy-stock-line:"
LINE_KIND: Final = "adjustment"  # a named line is never a receipt, an issue or a sale
LEDGER_ACCOUNT: Final = "1300"  # the v1 inventory control account (design 2.4)
ERPNEXT_SYSTEM: Final = "erpnext"
ERPNEXT_DOCTYPE: Final = "Stock Ledger Entry"
# The ERPNext voucher types the old stock import wrote into source_document_type (mappings/stock_ledger.py).
ERPNEXT_VOUCHERS: Final = frozenset(
    {
        "Purchase Receipt",
        "Purchase Invoice",
        "Delivery Note",
        "Sales Invoice",
        "Stock Entry",
        "Stock Reconciliation",
    }
)

REASON_OPENING: Final = "opening_line"
REASON_CUTOVER: Final = "cutover_line"

# Named refusals (stable codes; the census and the gate count them as ``transform_queue:<code>``).
REFUSE_NEGATIVE_ON_HAND: Final = "stock_history_v1_on_hand_negative"
REFUSE_NEGATIVE_AFTER_COUNT: Final = "stock_history_negative_after_count"
REFUSE_NO_CHANGE: Final = "stock_movement_no_change"
REFUSE_COUNT_NO_CHANGE: Final = "stock_count_no_change"
REFUSE_TYPE: Final = "stock_transaction_type_unmapped"
REFUSE_QUANTITY: Final = "stock_movement_quantity_unusable"
REFUSE_COST: Final = "stock_movement_cost_unusable"
REFUSE_DATE: Final = "stock_movement_date_unusable"
REFUSALS: Final = (
    REFUSE_NEGATIVE_ON_HAND,
    REFUSE_NEGATIVE_AFTER_COUNT,
    REFUSE_NO_CHANGE,
    REFUSE_COUNT_NO_CHANGE,
    REFUSE_TYPE,
    REFUSE_QUANTITY,
    REFUSE_COST,
    REFUSE_DATE,
)
# Reconciliation only: named by the destination's own foreign key guard (the item, warehouse or lot did not land).
REFUSE_PARENT_NOT_LANDED: Final = "stock_parent_not_landed"

# Counted conditions of the rows that WILL land (never refusals, never values): each reaches the census and becomes a
# gate family that needs a ruling.
COUNT_COUNT_LANDED: Final = "stock_count_landed_as_computed_change"
COUNT_RETURN_DECREASE: Final = "stock_return_landed_as_decrease"
COUNT_COST_ESTIMATED: Final = "stock_movement_cost_estimated"
COUNT_COST_CAPPED: Final = "stock_movement_cost_capped"
COUNT_VALUE_RELEASED: Final = "stock_movement_value_released_at_zero"
COUNT_RECEIPT_COST_MISSING: Final = "stock_movement_receipt_cost_missing"
COUNT_ORDER_WITHOUT_NAME: Final = "stock_order_without_erpnext_name"
# A history where v1's figure is a known error (a supplier return v1 adds back, an ERPNext count v1 ignores, stock it
# started with) and no store count in v1 came after it: no line is written for the error; the store must count.
COUNT_NEEDS_STORE_COUNT: Final = "stock_history_needs_store_count"
# Why a history is held (named for the store's list; the decision itself is ``_figure_is_proven``).
HOLD_LOT_COUNT: Final = "lot_count"  # a count entered for one lot: v1 adds the whole count to the item
HOLD_STEPS_BROKEN: Final = "steps_do_not_join"  # a missing or unexplained step (supplier return, starting stock)
HOLD_ORDER_UNPROVEN: Final = "order_unproven"  # the steps join but the names and dates do not prove the order
HOLD_COUNT_NOT_FINAL: Final = "count_not_final"  # a count exists, but v1's steps after it do not join
HOLD_REASONS: Final = (HOLD_LOT_COUNT, HOLD_STEPS_BROKEN, HOLD_ORDER_UNPROVEN, HOLD_COUNT_NOT_FINAL)
COUNTS: Final = (
    COUNT_COUNT_LANDED,
    COUNT_RETURN_DECREASE,
    COUNT_COST_ESTIMATED,
    COUNT_COST_CAPPED,
    COUNT_VALUE_RELEASED,
    COUNT_RECEIPT_COST_MISSING,
    COUNT_ORDER_WITHOUT_NAME,
    COUNT_NEEDS_STORE_COUNT,
)
# Mint step details (counts of lines made and what they could not be costed with).
DETAIL_OPENING: Final = "stock_opening_line_minted"
DETAIL_CUTOVER: Final = "stock_cutover_line_minted"
DETAIL_LINE_COST_MISSING: Final = "stock_named_line_cost_missing"
DETAIL_PARENT_NOT_LANDED: Final = "stock_line_history_parent_not_landed"
# A line for a history that moves lots: the line has no lot, so v2 cannot issue that stock.
DETAIL_LINE_WITHOUT_LOT: Final = "stock_named_line_without_lot"

ZERO: Final = Decimal(0)
_SCALE: Final = Decimal("0.000001")
_EPOCH: Final = datetime.min.replace(tzinfo=UTC)

# v1 get_on_hand sign of the stored quantity: in, out, and "everything else adds" (TRANSFER rows are signed already).
_SIGN: Final[Mapping[str, int]] = {
    "RECEIPT": 1,
    "RETURN": 1,
    "ASSEMBLY": 1,
    "ISSUE": -1,
    "SALE": -1,
    "SCRAP": -1,
    "DISASSEMBLY": -1,
    "TRANSFER": 1,
    "ADJUSTMENT": 1,
    "COUNT_ADJUSTMENT": 1,
}
# v1 type -> (kind when the landed change is above zero, kind when it is below zero). Closed: any other type is a named
# refusal. dotmac_inventory MovementKind has no return kind: a return in is a receipt, a return out is an issue.
KIND_BY_TYPE: Final[Mapping[str, tuple[str, str]]] = {
    "RECEIPT": ("receipt", "adjustment"),
    "RETURN": ("receipt", "issue"),
    "ASSEMBLY": ("receipt", "adjustment"),
    "ISSUE": ("adjustment", "issue"),
    "SALE": ("adjustment", "issue"),
    "SCRAP": ("adjustment", "issue"),
    "DISASSEMBLY": ("adjustment", "issue"),
    "TRANSFER": ("transfer_in", "transfer_out"),
    "ADJUSTMENT": ("adjustment", "adjustment"),
    "COUNT_ADJUSTMENT": ("adjustment", "adjustment"),
}
_COUNT_TYPES: Final = frozenset({"ADJUSTMENT", "COUNT_ADJUSTMENT"})


def q6(value: Decimal) -> Decimal:
    """The module's six-decimal quantity and money scale (Starter valuation.quantize)."""

    return value.quantize(_SCALE, rounding=ROUND_HALF_UP)


def canonical(value: object) -> str:
    """One spelling for an id: 32 lowercase hex characters (UUID objects, dashed and hex text meet)."""

    return str(value).replace("-", "").lower()


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _utc(value: object) -> datetime | None:
    """A v1 timestamp as an aware UTC instant (naive values are read as UTC); None when it cannot be read."""

    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        try:
            moment = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


@dataclass(frozen=True)
class SourceMovement:
    key: str  # canonical movement id
    item: str  # canonical item id
    warehouse: str  # canonical warehouse id
    lot: str | None  # canonical lot id
    type: object
    occurred_at: datetime | None
    created_at: datetime | None
    quantity: Decimal | None
    before: Decimal | None
    after: Decimal | None
    unit_cost: Decimal | None
    total_cost: Decimal | None
    currency: str | None = None
    journal: bool = False  # v1 posted a journal for this movement
    name: str | None = None  # the ERPNext name, when v1 knows it
    voucher: str | None = None  # v1 source_document_type (an ERPNext voucher type for imported rows)


@dataclass(frozen=True)
class RowPlan:
    """What one v1 movement becomes: a landed change (``refusal`` None) or a named refusal."""

    refusal: str | None
    kind: str | None = None
    quantity_delta: Decimal = ZERO
    unit_cost: Decimal = ZERO
    value_delta: Decimal = ZERO
    quantity_after: Decimal = ZERO
    value_after: Decimal = ZERO
    is_count: bool = False
    return_decrease: bool = False
    cost_estimated: bool = False
    cost_capped: bool = False
    value_released: bool = False
    receipt_cost_missing: bool = False
    recorded_value: Decimal = ZERO  # v1's own signed value of the change (the cost reasons below compare with it)
    capped_amount: Decimal = ZERO  # value v1 recorded as going out that the value left could not cover
    released_amount: Decimal = ZERO  # value left over when the quantity reached zero (released with the last unit)
    journal: bool = False

    def as_entry(self) -> dict[str, Any]:
        """The enrolment map entry (the executor's lookups read these fields)."""

        if self.refusal is not None:
            return {"_refusal": self.refusal}
        return {
            "kind": self.kind,
            "quantity_delta": self.quantity_delta,
            "unit_cost": self.unit_cost,
            "value_delta": self.value_delta,
            "quantity_after": self.quantity_after,
            "value_after": self.value_after,
        }


@dataclass(frozen=True)
class NamedLine:
    reason: str
    quantity_delta: Decimal
    unit_cost: Decimal
    value_delta: Decimal
    quantity_after: Decimal
    value_after: Decimal
    occurred_at: datetime
    cost_missing: bool = False

    def source_ref(self, item: str, warehouse: str) -> str:
        return f"{LINE_SOURCE_PREFIX}{self.reason}:{item}:{warehouse}"


@dataclass(frozen=True)
class HistoryPlan:
    item: str
    warehouse: str
    movements: int
    refusal: str | None  # the whole history is listed (v1's on-hand is negative, or a count leaves it below zero)
    v1_on_hand: Decimal  # the figure v1 SHOWS: get_on_hand, the stored quantities signed by type
    v2_end: Decimal  # v2's quantity after every landed movement and named line (zero when refused)
    starts_above_zero: bool = False
    goes_negative: bool = False
    counts: int = 0  # count rows that land
    no_change: int = 0  # movements listed because they change nothing
    returns_decreasing: int = 0
    currency: str | None = None
    opening: NamedLine | None = None
    cutover: NamedLine | None = None
    last_value: Decimal = ZERO  # value after the last landed movement or line
    needs_store_count: bool = False  # v1's figure is a known error and no store count in v1 came after it
    v1_last_after: Decimal | None = None  # v1's last recorded quantity after (in v1's order)
    movements_say: Decimal = ZERO  # what the replay of the movements alone ends at (before any named line)
    has_lots: bool = False
    # What settled the history: "count_movement" (a later whole-item COUNT_ADJUSTMENT) or "posted_count_line" (a count
    # line posted after the last known error, with no movement). None: nothing to settle, or unsettled.
    settled_by: str | None = None
    hold_reason: str | None = None  # why it needs a store count (``HOLD_*``)
    cancels_opening: bool = False  # the cutover line only takes back the importer's own opening stock

    @property
    def last_after_differs(self) -> bool:
        return self.v1_last_after is not None and q6(self.v1_last_after) != q6(self.v1_on_hand)

    @property
    def lines(self) -> tuple[NamedLine, ...]:
        return tuple(line for line in (self.opening, self.cutover) if line is not None)

    @property
    def affected(self) -> bool:
        """A history the store should look at: a named line, a refusal, a count, a movement that changed nothing, one
        that needs a store count, or one whose last recorded quantity is not the figure v1 shows."""

        return (
            bool(self.lines)
            or self.refusal is not None
            or bool(self.counts)
            or bool(self.no_change)
            or self.needs_store_count
            or self.last_after_differs
        )


@dataclass
class StockPlan:
    rows: dict[str, RowPlan] = field(default_factory=dict)
    histories: tuple[HistoryPlan, ...] = ()
    name_source: str = "none"  # sync_entity, erpnext_id, both, none
    cutover_at: datetime | None = None
    source_movements: int = 0
    movements: dict[str, SourceMovement] = field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        """Counted conditions of the movements that WILL land (a listed movement is a named refusal)."""

        landing = [r for r in self.rows.values() if r.refusal is None]
        return {
            COUNT_COUNT_LANDED: sum(r.is_count for r in landing),
            COUNT_RETURN_DECREASE: sum(r.return_decrease for r in landing),
            COUNT_COST_ESTIMATED: sum(r.cost_estimated for r in landing),
            COUNT_COST_CAPPED: sum(r.cost_capped for r in landing),
            COUNT_VALUE_RELEASED: sum(r.value_released for r in landing),
            COUNT_RECEIPT_COST_MISSING: sum(r.receipt_cost_missing for r in landing),
            COUNT_ORDER_WITHOUT_NAME: sum(
                m.name is None and m.voucher in ERPNEXT_VOUCHERS for m in self.movements.values()
            ),
            COUNT_NEEDS_STORE_COUNT: self.unsettled_histories,
        }

    @property
    def blocking_histories(self) -> int:
        """Histories whose v1 on-hand is negative, or that a count leaves below zero: no ruling can accept them."""

        return sum(h.refusal in (REFUSE_NEGATIVE_ON_HAND, REFUSE_NEGATIVE_AFTER_COUNT) for h in self.histories)

    @property
    def unsettled_histories(self) -> int:
        """Histories needing a store count in v1 (rulable in a rehearsal; a production run is held)."""

        return sum(h.needs_store_count and h.refusal is None for h in self.histories)

    def held_by_reason(self) -> dict[str, int]:
        """The held histories by named reason (every reason is shown, also at 0), so the store's list can be sized."""

        held = Counter(h.hold_reason for h in self.histories if h.needs_store_count and h.refusal is None)
        return {reason: held.get(reason, 0) for reason in HOLD_REASONS}

    def by_reason(self) -> dict[str, int]:
        return dict(sorted(Counter(r.refusal for r in self.rows.values() if r.refusal is not None).items()))


# --- reading v1 ---------------------------------------------------------------------------------------------------


def _probe(source: sa.Connection, sql: str, params: Mapping[str, Any] | None = None) -> list[Any] | None:
    """The rows of a read-only query, or None when the table or a column is not in the extract (a savepoint keeps the
    source transaction usable). The source search_path holds several legacy schemas, so a probe by SQL is used, never
    the inspector (which only looks in the first schema)."""

    try:
        with source.begin_nested():
            return list(source.execute(sa.text(sql), dict(params or {})))
    except sa.exc.SQLAlchemyError as exc:
        if _absent(exc):
            return None
        raise  # a permission error, a timeout or a lost connection is never read as "not in the extract"


def _absent(exc: sa.exc.SQLAlchemyError) -> bool:
    """True only for "undefined table" and "undefined column" (PostgreSQL 42P01, 42703; SQLite's own words)."""

    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if code is not None:
        return str(code) in ("42P01", "42703")
    text = str(orig or exc).lower()
    return "no such table" in text or "no such column" in text


def _erpnext_names(source: sa.Connection) -> tuple[dict[str, str], str]:
    """(movement id -> ERPNext name, where the names came from). v1's own valuation reads ``sync_entity`` (source
    system erpnext, document type Stock Ledger Entry); the row's own ``erpnext_id`` names any movement it does not."""

    names: dict[str, str] = {}
    synced = _probe(
        source,
        "SELECT target_id, MIN(source_name) FROM sync_entity WHERE source_system = :s AND source_doctype = :d "
        "AND target_id IS NOT NULL AND source_name IS NOT NULL GROUP BY target_id",
        {"s": ERPNEXT_SYSTEM, "d": ERPNEXT_DOCTYPE},
    )
    for r in synced or ():
        names[canonical(r[0])] = str(r[1])
    own = _probe(source, "SELECT transaction_id, erpnext_id FROM inventory_transaction WHERE erpnext_id IS NOT NULL")
    for r in own or ():
        names.setdefault(canonical(r[0]), str(r[1]))
    where = {(True, True): "both", (True, False): "sync_entity", (False, True): "erpnext_id"}.get(
        (synced is not None, own is not None), "none"
    )
    return names, where


def read_movements(source: sa.Connection) -> tuple[list[SourceMovement], str]:
    """Every v1 movement, in key order, with its ERPNext name; and where the names came from. Bare table names: the
    source search_path holds the legacy schemas."""

    names, name_source = _erpnext_names(source)
    rows = source.execute(
        sa.text(
            "SELECT transaction_id, item_id, warehouse_id, lot_id, transaction_type, transaction_date, created_at, "
            "quantity, quantity_before, quantity_after, unit_cost, total_cost, currency_code, journal_entry_id, "
            "source_document_type FROM inventory_transaction ORDER BY transaction_id"
        )
    ).mappings()
    out = [
        SourceMovement(
            key=canonical(r["transaction_id"]),
            item=canonical(r["item_id"]),
            warehouse=canonical(r["warehouse_id"]),
            lot=canonical(r["lot_id"]) if r["lot_id"] is not None else None,
            type=r["transaction_type"],
            occurred_at=_utc(r["transaction_date"]),
            created_at=_utc(r["created_at"]),
            quantity=_dec(r["quantity"]),
            before=_dec(r["quantity_before"]),
            after=_dec(r["quantity_after"]),
            unit_cost=_dec(r["unit_cost"]),
            total_cost=_dec(r["total_cost"]),
            currency=str(r["currency_code"]) if r["currency_code"] is not None else None,
            journal=r["journal_entry_id"] is not None,
            name=names.get(canonical(r["transaction_id"])),
            voucher=str(r["source_document_type"]) if r["source_document_type"] is not None else None,
        )
        for r in rows
    ]
    return out, name_source


def posted_counts(source: sa.Connection) -> dict[tuple[str, str], datetime]:
    """(item, warehouse) -> when v1 last POSTED a stock count line for it. v1 writes no movement when a count
    agrees with its screen (count.py), so the count is only visible here. Empty without the count tables."""

    base = (
        "SELECT l.item_id, l.warehouse_id, MAX(c.posted_at) FROM inventory_count_line l "
        "JOIN inventory_count c ON c.count_id = l.count_id WHERE c.status = 'POSTED' AND c.posted_at IS NOT NULL"
    )
    # A line that counts one lot does not count the item (C3). An extract without the lot column has no such lines.
    rows = _probe(source, base + " AND l.lot_id IS NULL GROUP BY l.item_id, l.warehouse_id")
    if rows is None:
        rows = _probe(source, base + " GROUP BY l.item_id, l.warehouse_id")
    out: dict[tuple[str, str], datetime] = {}
    for item, warehouse, at in rows or ():
        moment = _utc(at)
        if moment is not None:
            out[(canonical(item), canonical(warehouse))] = moment
    return out


# --- the rules ----------------------------------------------------------------------------------------------------


def _order_key(m: SourceMovement) -> tuple[Any, ...]:
    """The order a history is replayed in. Named rows (ERPNext) go by name, then date, creation, id (v1's valuation
    order). Rows without a name go by CREATION time first (design 2.2 rule 2): v1 dates a count at 00:00 of its day,
    so by date alone a count would be replayed before the same day's earlier issue. Named rows come first."""

    created, dated = m.created_at or _EPOCH, m.occurred_at or _EPOCH
    if m.name is not None:
        return (False, m.name, dated, created, m.key)
    return (True, "", created, dated, m.key)


def _word(m: SourceMovement) -> str | None:
    return m.type if isinstance(m.type, str) and m.type in KIND_BY_TYPE else None


def is_count(m: SourceMovement) -> bool:
    """A stock count: v1 sets the level (COUNT_ADJUSTMENT, or an ERPNext-style ADJUSTMENT whose before equals its after
    and whose stored quantity is 0; an ADJUSTMENT with before = after and a quantity is not a count: it is listed)."""

    word = _word(m)
    if word == "COUNT_ADJUSTMENT":
        # A count of one lot is an ordinary change of that lot, never the level of the whole item (review D6).
        return m.lot is None
    return word == "ADJUSTMENT" and m.before == m.after and m.quantity == 0


def v1_signed_quantity(m: SourceMovement) -> Decimal:
    """What v1's on-hand figure adds for this movement (the stored quantity, signed by type)."""

    word = _word(m)
    return ZERO if word is None or m.quantity is None else _SIGN[word] * m.quantity


def _row_refusal(m: SourceMovement) -> str | None:
    if _word(m) is None:
        return REFUSE_TYPE
    if m.quantity is None or m.before is None or m.after is None:
        return REFUSE_QUANTITY
    if any(c is not None and c < 0 for c in (m.unit_cost, m.total_cost)):
        return REFUSE_COST
    if m.occurred_at is None:
        return REFUSE_DATE
    return None


def _recorded_unit(m: SourceMovement) -> Decimal:
    unit = m.unit_cost or ZERO
    if unit > 0:
        return unit
    total = m.total_cost or ZERO
    if total > 0 and m.quantity:
        return q6(total / abs(m.quantity))
    return ZERO


def _recorded_value(m: SourceMovement, change: Decimal) -> Decimal:
    """v1's own value of this change: its total cost for the quantity it was costed on, else at its unit cost."""

    total = m.total_cost or ZERO
    if total > 0 and m.quantity is not None and abs(change) == abs(m.quantity):
        return q6(total)
    return q6(abs(change) * _recorded_unit(m))


@dataclass
class _State:
    quantity: Decimal = ZERO
    value: Decimal = ZERO

    @property
    def average(self) -> Decimal:
        return q6(self.value / self.quantity) if self.quantity > 0 else ZERO


def _take_out(state: _State, quantity: Decimal, unit: Decimal, raw_value: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """(value out, capped amount, released amount): never more than the value left; at zero quantity nothing is left."""

    value = raw_value
    capped = ZERO
    if value > state.value:
        capped = value - state.value
        value = state.value
    released = ZERO
    if state.quantity - quantity == 0 and value < state.value:
        released = state.value - value
        value = state.value
    return value, capped, released


def _unbroken(rows: Sequence[SourceMovement], begin: Decimal, end: Decimal) -> bool:
    """Read in this order, every row starts where the one before it ended, from ``begin`` to ``end``."""

    at = begin
    for m in rows:
        if m.before != at:
            return False
        at = m.after
    return at == end


def _joined(rows: Sequence[SourceMovement], begin: Decimal, end: Decimal) -> bool:
    """The recorded steps (before -> after) form ONE unbroken path from ``begin`` to ``end``, in whatever order."""

    if not rows:
        return begin == end
    balance: dict[Decimal, int] = defaultdict(int)
    next_to: dict[Decimal, set[Decimal]] = defaultdict(set)
    for m in rows:
        balance[m.before] += 1
        balance[m.after] -= 1
        next_to[m.before].add(m.after)
        next_to[m.after].add(m.before)
    balance[begin] -= 1
    balance[end] += 1
    reached, todo = {begin}, [begin]
    while todo:
        new = next_to.get(todo.pop(), set()) - reached
        reached |= new
        todo.extend(new)
    return not any(balance.values()) and reached == set(next_to)


def _path_start(rows: Sequence[SourceMovement]) -> Decimal | None:
    """Where the recorded steps begin, when they fix it; else None."""

    balance: dict[Decimal, int] = defaultdict(int)
    for m in rows:
        balance[m.before] += 1
        balance[m.after] -= 1
    begins = [level for level, n in balance.items() if n > 0]
    ends = [level for level, n in balance.items() if n < 0]
    if len(begins) == 1 and len(ends) == 1 and _joined(rows, begins[0], ends[0]):
        return begins[0]
    if rows and not begins:
        # a closed path can begin anywhere on it: name order and date order must agree on where
        dated = sorted(rows, key=lambda m: (m.occurred_at or _EPOCH, m.name or ""))
        at = rows[0].before
        if _unbroken(rows, at, at) and _unbroken(dated, at, at):
            return at
    return None


def _figure_is_proven(
    eligible: Sequence[SourceMovement], on_hand: Decimal, store_counted_at: datetime | None
) -> tuple[bool, str | None, str | None]:
    """(v1's on-hand is proven right, what settled it, why it is held). Anything not proven needs a store count.

    The reason is only a name for the store's list (``HOLD_*``); it plays no part in the decision."""

    if any(_word(m) == "COUNT_ADJUSTMENT" and m.lot is not None for m in eligible):
        # v1 adds the whole lot count to the item (count.py:443): never right, never settled
        return False, None, HOLD_LOT_COUNT
    imported = [m for m in eligible if m.name is not None or m.voucher in ERPNEXT_VOUCHERS]
    own = [m for m in eligible if m.name is None and m.voucher not in ERPNEXT_VOUCHERS]
    taken_over = sum((v1_signed_quantity(m) for m in imported), ZERO)  # v1's figure when ERPNext stopped
    joined = _joined(imported, ZERO, taken_over) and _joined(own, taken_over, on_hand)
    proven, why = joined, HOLD_STEPS_BROKEN
    if proven and imported and (taken_over == 0 or any(is_count(m) for m in imported)):
        # the steps alone do not fix where the path starts and ends: the order must prove it, by name and by date
        dated = sorted(imported, key=lambda m: (m.occurred_at or _EPOCH, m.name or ""))
        proven = _unbroken(imported, ZERO, taken_over) and _unbroken(dated, ZERO, taken_over)
        why = HOLD_ORDER_UNPROVEN
    if proven and own and (taken_over == on_hand or any(_word(m) == "ADJUSTMENT" and is_count(m) for m in own)):
        # the same for rows not recognised as ERPNext's: v1 writes its own one after the other, in creation order
        proven = _unbroken(own, taken_over, on_hand)
        why = HOLD_ORDER_UNPROVEN
    if proven:
        return True, None, None
    counted = [m.created_at for m in own if _word(m) == "COUNT_ADJUSTMENT" and m.created_at is not None]
    by_line = store_counted_at is not None and store_counted_at > max(counted, default=_EPOCH)
    last = max([*counted, *([store_counted_at] if store_counted_at else [])], default=None)
    if last is None or any((m.created_at or _EPOCH) >= last for m in imported):
        return False, None, why
    later = [m for m in own if (m.created_at or _EPOCH) > last]
    if not _joined(later, on_hand - sum((v1_signed_quantity(m) for m in later), ZERO), on_hand):
        return False, None, HOLD_COUNT_NOT_FINAL
    return True, "posted_count_line" if by_line else "count_movement", None


def _plan_history(
    item: str,
    warehouse: str,
    ordered: Sequence[SourceMovement],
    cutover_at: datetime | None,
    store_counted_at: datetime | None = None,
) -> tuple[HistoryPlan, dict[str, RowPlan]]:
    refusals = {m.key: _row_refusal(m) for m in ordered}
    eligible = [m for m in ordered if refusals[m.key] is None]
    on_hand = sum((v1_signed_quantity(m) for m in ordered if _word(m) is not None and m.quantity is not None), ZERO)
    currency = next((m.currency for m in ordered if m.currency), None)

    def refused(reason: str) -> tuple[HistoryPlan, dict[str, RowPlan]]:
        return (
            HistoryPlan(item, warehouse, len(ordered), reason, on_hand, ZERO, currency=currency),
            {m.key: RowPlan(reason) for m in ordered},
        )

    if on_hand < 0:
        return refused(REFUSE_NEGATIVE_ON_HAND)
    # --- the opening quantity: stock that existed before the first movement, or what the history needs to stay at or
    # above zero before its first count (a count sets the level, so an opening line cannot help after it).
    first = eligible[0] if eligible else None
    # A history starts above zero only when NO movement of it starts from an empty shelf: with swapped or equal times
    # the recorded first movement can be a later one, whose quantity before is not stock from before the history.
    from_empty = any(m.before == 0 for m in eligible if not is_count(m))
    started = first is not None and not is_count(first) and (first.before or ZERO) > 0 and not from_empty
    running = ZERO
    lowest = ZERO
    for m in eligible:
        if is_count(m):
            break
        running += (m.after or ZERO) - (m.before or ZERO)
        lowest = min(lowest, running)
    start = (first.before or ZERO) if started and first is not None else ZERO
    # When the recorded steps of the imported rows fix where they begin, that is the stock the history started with
    # (review F1); only otherwise is the guess above kept.
    path_start = _path_start([m for m in eligible if m.name is not None or m.voucher in ERPNEXT_VOUCHERS] or eligible)
    if path_start is not None:
        start, started = path_start, path_start > 0
    opening_quantity = max(start, -lowest)
    # --- quantity replay with the opening in place
    level = opening_quantity
    quantity: dict[str, Decimal] = {}
    listed: dict[str, str] = {}
    for m in eligible:
        if is_count(m):
            counted = m.after or ZERO
            if counted < 0:
                return refused(REFUSE_NEGATIVE_AFTER_COUNT)
            change = counted - level
            if change == 0:
                listed[m.key] = REFUSE_COUNT_NO_CHANGE
                continue
        else:
            change = (m.after or ZERO) - (m.before or ZERO)
            if change == 0:
                listed[m.key] = REFUSE_NO_CHANGE
                continue
        level += change
        if level < 0:
            return refused(REFUSE_NEGATIVE_AFTER_COUNT)
        quantity[m.key] = change
    end = level
    # --- is v1's figure proven right? If not, the history needs a store count and gets no cutover line (the invariant).
    proven, settled_by, hold_reason = _figure_is_proven(eligible, on_hand, store_counted_at)
    needs_store_count = not proven
    # --- value replay: opening line, the movements in order, the cutover line
    state = _State()
    rows: dict[str, RowPlan] = {}
    opening: NamedLine | None = None
    stamp_first = min((m.occurred_at for m in eligible if m.occurred_at is not None), default=None)
    if opening_quantity > 0 and stamp_first is not None:
        unit = next((u for u in (_recorded_unit(m) for m in eligible) if u > 0), ZERO)
        value = q6(opening_quantity * unit)
        state = _State(opening_quantity, value)
        opening = NamedLine(
            REASON_OPENING,
            opening_quantity,
            unit,
            value,
            opening_quantity,
            value,
            stamp_first - timedelta(microseconds=1),
            cost_missing=unit == 0,
        )
    counts = no_change = returns_decreasing = 0
    for m in ordered:
        reason = listed.get(m.key) or refusals[m.key]
        if reason is not None:
            rows[m.key] = RowPlan(reason)
            no_change += m.key in listed
            continue
        change = quantity[m.key]
        counted = is_count(m)
        word = str(_word(m))
        kind = KIND_BY_TYPE[word][0 if change > 0 else 1]
        recorded_unit = _recorded_unit(m)
        recorded = _recorded_value(m, change)
        estimated = capped_flag = released_flag = missing = False
        capped = released = ZERO
        if change > 0:
            unit, value = recorded_unit, recorded
            missing = recorded_unit == 0
            state = _State(q6(state.quantity + change), q6(state.value + value))
            signed = value
        else:
            amount = -change
            if recorded_unit > 0:
                unit, raw = recorded_unit, recorded
            else:
                estimated = True
                unit = state.average
                raw = q6(amount * unit)
            value, capped, released = _take_out(state, amount, unit, raw)
            capped_flag, released_flag = capped > 0, released > 0
            new_quantity = q6(state.quantity - amount)
            state = _State(new_quantity, ZERO if new_quantity == 0 else q6(state.value - value))
            signed = -value
        decreasing = word == "RETURN" and change < 0
        counts += counted
        returns_decreasing += decreasing
        rows[m.key] = RowPlan(
            None,
            kind=LINE_KIND if counted else kind,
            quantity_delta=q6(change),
            unit_cost=q6(unit),
            value_delta=signed,
            quantity_after=state.quantity,
            value_after=state.value,
            is_count=counted,
            return_decrease=decreasing,
            cost_estimated=estimated,
            cost_capped=capped_flag,
            value_released=released_flag,
            receipt_cost_missing=missing,
            recorded_value=(recorded if change > 0 else -recorded),
            capped_amount=capped,
            released_amount=released,
            journal=m.journal,
        )
    cutover: NamedLine | None = None
    # Settled (or no known error): v2 must end where v1's on-hand says. Needing a store count: no line for the error
    # (v1's figure is the wrong one); only the part of the opening line above the stock the history started with is
    # taken back, because that part is the importer's own, not v1's.
    # A count that follows has already taken the extra stock out of the level, so nothing is cancelled then; without a
    # count the cancelling line can never take the level below zero (C1).
    has_count = any(is_count(m) for m in eligible)
    excess = ZERO
    if needs_store_count and not has_count:
        excess = min(opening_quantity - start, end)
    gap = -excess if needs_store_count else on_hand - end
    if gap != 0 and cutover_at is not None:
        average = state.average
        if gap > 0:
            value = q6(gap * average)
            state = _State(q6(state.quantity + gap), q6(state.value + value))
            signed = value
        else:
            value, _capped, _released = _take_out(state, -gap, average, q6(-gap * average))
            new_quantity = q6(state.quantity + gap)
            state = _State(new_quantity, ZERO if new_quantity == 0 else q6(state.value - value))
            signed = -value
        cutover = NamedLine(
            REASON_CUTOVER, q6(gap), average, signed, state.quantity, state.value, cutover_at, cost_missing=average == 0
        )
    plan = HistoryPlan(
        item,
        warehouse,
        len(ordered),
        None,
        on_hand,
        q6(end + (gap if cutover is not None else ZERO)),
        starts_above_zero=started,
        goes_negative=-lowest > 0,
        counts=counts,
        no_change=no_change,
        returns_decreasing=returns_decreasing,
        currency=currency,
        opening=opening,
        cutover=cutover,
        last_value=state.value,
        needs_store_count=needs_store_count,
        v1_last_after=eligible[-1].after if eligible else None,
        movements_say=q6(end if has_count else end - (opening_quantity - start)),
        has_lots=any(m.lot is not None for m in ordered),
        settled_by=settled_by,
        hold_reason=hold_reason,
        cancels_opening=needs_store_count and cutover is not None,
    )
    return plan, rows


def plan_movements(
    movements: Iterable[SourceMovement],
    *,
    name_source: str = "sync_entity",
    cutover_at: datetime | None = None,
    store_counts: Mapping[tuple[str, str], datetime] | None = None,
) -> StockPlan:
    """The plan of every history (an item at a warehouse), over the WHOLE source. ``store_counts`` is when v1 last
    posted a count line for an (item, warehouse) (``posted_counts``). The cutover date is the latest CREATION time of
    the extract (the database sets it; a mistyped movement date cannot move every line)."""

    every = list(movements)
    if cutover_at is None:
        cutover_at = max((m.created_at for m in every if m.created_at is not None), default=None)
    grouped: dict[tuple[str, str], list[SourceMovement]] = defaultdict(list)
    for m in every:
        grouped[(m.item, m.warehouse)].append(m)
    plan = StockPlan(name_source=name_source, cutover_at=cutover_at, source_movements=len(every))
    plan.movements = {m.key: m for m in every}
    histories: list[HistoryPlan] = []
    for (item, warehouse), rows in sorted(grouped.items()):
        history, row_plans = _plan_history(
            item, warehouse, sorted(rows, key=_order_key), cutover_at, (store_counts or {}).get((item, warehouse))
        )
        histories.append(history)
        plan.rows.update(row_plans)
    plan.histories = tuple(histories)
    return plan


def build_plan(source: sa.Connection) -> StockPlan:
    movements, name_source = read_movements(source)
    return plan_movements(movements, name_source=name_source, store_counts=posted_counts(source))


def basis(source: sa.Connection) -> tuple[dict[Any, dict[str, Any]], dict[str, int], StockPlan]:
    """The ``stock_movement_basis`` enrolment map (key = movement id), its counted conditions and the whole plan.

    An entry is the landed fields (kind, change, unit cost, value, quantity and value after) or a named refusal."""

    plan = build_plan(source)
    return {key: row.as_entry() for key, row in plan.rows.items()}, plan.counts(), plan


# --- the named lines (mint step) ----------------------------------------------------------------------------------


def line_rows(plan: StockPlan, *, tenant: Any, mint_id: Any, actor: str | None) -> list[dict[str, Any]]:
    """Every named line of the plan as a destination row (``mint_id(natural key)`` gives the deterministic id)."""

    rows: list[dict[str, Any]] = []
    for history in plan.histories:
        for line in history.lines:
            ref = line.source_ref(history.item, history.warehouse)
            line_id = mint_id(ref)
            rows.append(
                {
                    "id": line_id,
                    "tenant_id": tenant,
                    "movement_group_id": line_id,
                    "kind": LINE_KIND,
                    "item_id": history.item,
                    "warehouse_id": history.warehouse,
                    "lot_id": None,
                    "quantity_delta": line.quantity_delta,
                    "unit_cost": line.unit_cost,
                    "value_delta": line.value_delta,
                    "cost_variance": ZERO,
                    "quantity_after": line.quantity_after,
                    "value_after": line.value_after,
                    "currency_code": history.currency,
                    "source_ref": ref,
                    "actor_ref": actor,
                    "occurred_at": line.occurred_at,
                    "created_at": line.occurred_at,
                    "updated_at": line.occurred_at,
                }
            )
    return rows


# --- receipt detail (root only: item and warehouse codes, never in a log) -----------------------------------------


def _codes(source: sa.Connection, table: str, key: str, code: str) -> dict[str, str]:
    try:
        with source.begin_nested():
            return {canonical(r[0]): str(r[1]) for r in source.execute(sa.text(f"SELECT {key}, {code} FROM {table}"))}  # noqa: S608
    except sa.exc.SQLAlchemyError:
        return {}


def histories_detail(plan: StockPlan, source: sa.Connection | None = None) -> dict[str, Any]:
    """The affected histories for the store to count (mode-600 side file): v1 item and warehouse codes (the ids when
    a code cannot be read), movement counts, what each history needs, and every listed movement id by reason."""

    items = _codes(source, "item", "item_id", "item_code") if source is not None else {}
    warehouses = _codes(source, "warehouse", "warehouse_id", "warehouse_code") if source is not None else {}
    affected = []
    for h in plan.histories:
        if not h.affected:
            continue
        affected.append(
            {
                "item": items.get(h.item, h.item),
                "warehouse": warehouses.get(h.warehouse, h.warehouse),
                "item_id": h.item,
                "warehouse_id": h.warehouse,
                "movements": h.movements,
                "refusal": h.refusal,
                "v1_on_hand": format(h.v1_on_hand, "f"),
                "v2_end": format(h.v2_end, "f"),
                "starts_above_zero": h.starts_above_zero,
                "goes_below_zero": h.goes_negative,
                "counts_landed": h.counts,
                "movements_listed_no_change": h.no_change,
                "returns_landed_as_decrease": h.returns_decreasing,
                "v1_shown": format(h.v1_on_hand, "f"),
                "movements_say": format(h.movements_say, "f"),
                "v1_last_recorded_after": None if h.v1_last_after is None else format(h.v1_last_after, "f"),
                "last_recorded_after_differs_from_shown": h.last_after_differs,
                "needs_store_count": h.needs_store_count,
                "settled_by": h.settled_by,
                "hold_reason": h.hold_reason,
                "opening_line": None if h.opening is None else format(h.opening.quantity_delta, "f"),
                "cutover_line": None if h.cutover is None else format(h.cutover.quantity_delta, "f"),
            }
        )
    listed: dict[str, list[str]] = defaultdict(list)
    for key, row in plan.rows.items():
        if row.refusal is not None:
            listed[row.refusal].append(key)
    return {
        "name_source": plan.name_source,
        "cutover_at": plan.cutover_at.isoformat() if plan.cutover_at is not None else None,
        "source_movements": plan.source_movements,
        "histories": len(plan.histories),
        "affected": affected,
        "listed_movement_ids": {reason: sorted(keys) for reason, keys in sorted(listed.items())},
    }


def summary(plan: StockPlan) -> dict[str, Any]:
    """Counts only, for the receipt body (no code, no id)."""

    return {
        "name_source": plan.name_source,
        "source_movements": plan.source_movements,
        "histories": len(plan.histories),
        "histories_affected": sum(h.affected for h in plan.histories),
        "landing_movements": sum(r.refusal is None for r in plan.rows.values()),
        "listed_by_reason": plan.by_reason(),
        "opening_lines": sum(h.opening is not None for h in plan.histories),
        "cutover_lines": sum(h.cutover is not None for h in plan.histories),
        "cutover_lines_cancelling_an_opening": sum(h.cancels_opening for h in plan.histories),
        "settled_by_count_movement": sum(h.settled_by == "count_movement" for h in plan.histories),
        "settled_by_posted_count_line": sum(h.settled_by == "posted_count_line" for h in plan.histories),
        "negative_on_hand_histories": plan.blocking_histories,
        "histories_needing_store_count": plan.unsettled_histories,
        "held_by_reason": plan.held_by_reason(),
        "movements_named_by_erpnext": sum(m.name is not None for m in plan.movements.values()),
        "movements_without_erpnext_name": sum(m.name is None for m in plan.movements.values()),
        "counted": plan.counts(),
    }


# --- reconciliation (SELECT only) ---------------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class Finding:
    kind: str
    scope: str = ""  # an item and warehouse id, or a movement id; never a code, a name or a value


@dataclass(frozen=True)
class ValueGap:
    """The gap between the landed movements and ledger account 1300, split into named causes (design 2.4). Nothing here
    is posted. ``unexplained`` is what the named causes leave; it is shown, never plugged. Causes are exclusive:
    each landed movement is in exactly one bucket, and the ledger side is only entries no landed movement cites."""

    movements_value: Decimal
    ledger_balance: Decimal
    gap: Decimal
    counts: Decimal  # landed count rows
    no_journal: Decimal  # landed v1 movements v1 never posted (and are not counts)
    named_lines: Decimal  # the opening and cutover lines (v2 only; never posted)
    cost_adjusted: Decimal  # landed posted movements: the landed value minus v1's own recorded value
    ledger_without_movement: Decimal  # 1300 entries no landed movement cites (negative: they lower the gap)
    unexplained: Decimal
    # A posted supplier return was DEBITED to stock in v1 (a receipt) while v2 credits it: twice its recorded value.
    posted_returns: Decimal = ZERO


@dataclass(frozen=True)
class Reconciliation:
    source_movements: int
    landed: int  # v1 movements present in the destination
    listed: int  # absent, each with a named reason
    by_reason: tuple[tuple[str, int], ...]
    histories: int
    named_lines: tuple[tuple[str, int], ...]  # reason -> lines in the destination
    quantity_histories_checked: int
    lots_differing: int  # (item, warehouse, lot) whose v2 quantity differs from v1's, explained or not
    value: ValueGap | None
    findings: tuple[Finding, ...] = ()
    histories_needing_store_count: int = 0  # compared with the replay, not v1's figure: v1's figure is the known error

    @property
    def balanced(self) -> bool:
        """Every v1 movement id is landed or listed with a reason, once, and nothing differs."""

        return not self.findings and self.source_movements == self.landed + self.listed


def _sum(values: Iterable[Decimal]) -> Decimal:
    return q6(sum(values, ZERO))


def _ledger(source: sa.Connection, landed_journals: set[str]) -> tuple[Decimal, Decimal] | None:
    """(balance of account 1300, of which entries no landed movement cites); None without v1's ledger."""

    rows = _probe(
        source,
        "SELECT journal_entry_id, debit_amount, credit_amount FROM posted_ledger_line WHERE account_code = :a",
        {"a": LEDGER_ACCOUNT},
    )
    if rows is None:
        return None
    balance = without = ZERO
    for journal, debit, credit in rows:
        net = (_dec(debit) or ZERO) - (_dec(credit) or ZERO)
        balance += net
        if journal is None or canonical(journal) not in landed_journals:
            without += net
    return q6(balance), q6(without)


def _journal_ids(source: sa.Connection) -> dict[str, str]:
    """Movement id -> its v1 journal id, for the movements v1 posted."""

    return {
        canonical(r[0]): canonical(r[1])
        for r in source.execute(
            sa.text(
                "SELECT transaction_id, journal_entry_id FROM inventory_transaction WHERE journal_entry_id IS NOT NULL"
            )
        )
    }


def _v1_sums(source: sa.Connection) -> dict[tuple[str, str], Decimal] | None:
    """v1's own on-hand per (item, warehouse), summed by SQL with v1's sign rule (balance.get_on_hand), independently of
    the plan. None when the table cannot be read."""

    rows = _probe(
        source,
        "SELECT item_id, warehouse_id, SUM(CASE "
        "WHEN transaction_type IN ('RECEIPT', 'RETURN', 'ASSEMBLY') THEN quantity "
        "WHEN transaction_type IN ('ISSUE', 'SALE', 'SCRAP', 'DISASSEMBLY') THEN -quantity "
        "WHEN transaction_type IN ('TRANSFER', 'ADJUSTMENT', 'COUNT_ADJUSTMENT') THEN quantity "
        "ELSE 0 END) FROM inventory_transaction GROUP BY item_id, warehouse_id",
    )
    if rows is None:
        return None
    return {(canonical(r[0]), canonical(r[1])): _dec(r[2]) or ZERO for r in rows}


def reconcile(
    source: sa.Connection,
    destination: sa.Connection,
    *,
    movement_table: str = "mod_inventory.stock_movements",
    item_table: str = "mod_inventory.items",
    warehouse_table: str = "mod_inventory.warehouses",
    lot_table: str = "mod_inventory.lots",
    tenant: Any = None,
) -> Reconciliation:
    """SELECT-only comparison of the v1 movements with what landed (design tests 2.5 numbers 7 and 8's inputs).

    Every v1 movement id is landed or has a named reason (the plan's refusals, or an item, warehouse or lot that did not
    land); any other absent movement is a finding. Per history the landed quantity (named lines included) must equal
    v1's on-hand. Ids and counts only. ``tenant`` limits every destination read to one tenant (a shared destination)."""

    scope, args = (" WHERE tenant_id = :tenant", {"tenant": tenant}) if tenant is not None else ("", {})
    plan = build_plan(source)
    v1_sums = _v1_sums(source)
    landed_rows: dict[str, tuple[str, str, str | None, Decimal, Decimal]] = {}
    line_totals: Counter[str] = Counter()
    by_history: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
    value_by_history: dict[tuple[str, str], Decimal] = defaultdict(lambda: ZERO)
    by_lot: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for row in destination.execute(
        sa.text(
            "SELECT id, item_id, warehouse_id, lot_id, quantity_delta, value_delta, source_ref "  # noqa: S608
            f"FROM {movement_table}{scope}"
        ),
        args,
    ):
        key, item, warehouse = canonical(row[0]), canonical(row[1]), canonical(row[2])
        lot = canonical(row[3]) if row[3] is not None else None
        delta, value = _dec(row[4]) or ZERO, _dec(row[5]) or ZERO
        ref = str(row[6] or "")
        if ref.startswith(LINE_SOURCE_PREFIX):
            line_totals[ref[len(LINE_SOURCE_PREFIX) :].partition(":")[0]] += 1
        elif key in plan.movements:
            landed_rows[key] = (item, warehouse, lot, delta, value)
        by_history[(item, warehouse)] += delta
        value_by_history[(item, warehouse)] += value
        if lot is not None and not ref.startswith(LINE_SOURCE_PREFIX):
            by_lot[(item, warehouse, lot)] += delta
    items = {canonical(r[0]) for r in destination.execute(sa.text(f"SELECT id FROM {item_table}{scope}"), args)}  # noqa: S608
    warehouses = {
        canonical(r[0])
        for r in destination.execute(sa.text(f"SELECT id FROM {warehouse_table}{scope}"), args)  # noqa: S608
    }
    lots = {canonical(r[0]) for r in destination.execute(sa.text(f"SELECT id FROM {lot_table}{scope}"), args)}  # noqa: S608
    findings: list[Finding] = []
    by_reason: Counter[str] = Counter()
    landed = listed = 0
    missing_parent: set[tuple[str, str]] = set()
    for key, movement in sorted(plan.movements.items()):
        row = plan.rows[key]
        present = key in landed_rows
        if present:
            landed += 1
            if row.refusal is not None:
                findings.append(Finding("landed_but_listed", key))
            continue
        if row.refusal is not None:
            reason = row.refusal
        elif (
            movement.item not in items
            or movement.warehouse not in warehouses
            or (movement.lot is not None and movement.lot not in lots)
        ):
            reason = REFUSE_PARENT_NOT_LANDED
            missing_parent.add((movement.item, movement.warehouse))
        else:
            findings.append(Finding("movement_missing_without_a_reason", key))
            continue
        listed += 1
        by_reason[reason] += 1
    # per history: the landed quantity (lines included) equals v1's on-hand (v1's own sum, read again here by SQL; a
    # history that needs a store count is compared with its replay instead), and the value ends where the plan says
    checked = 0
    unsettled = 0
    landed_pairs = {(i, w) for i, w, _lot, _d, _v in landed_rows.values()}
    explained_lot_histories: set[tuple[str, str]] = set()
    for history in plan.histories:
        pair = (history.item, history.warehouse)
        if history.refusal is not None:
            if by_history.get(pair, ZERO) != 0:
                findings.append(Finding("refused_history_has_landed_quantity", f"{history.item}:{history.warehouse}"))
            continue
        if history.affected:
            explained_lot_histories.add(pair)
        history_ref = f"{history.item}:{history.warehouse}"
        if pair in missing_parent:
            if pair in landed_pairs:  # some of it landed and some did not: the total is wrong, and said so
                findings.append(Finding("history_partly_landed", history_ref))
            continue
        checked += 1
        if history.needs_store_count:
            unsettled += 1
            expected = history.v2_end
        else:
            expected = v1_sums.get(pair, history.v1_on_hand) if v1_sums is not None else history.v1_on_hand
        if q6(by_history.get(pair, ZERO)) != q6(expected):
            findings.append(Finding("history_quantity_differs", history_ref))
        if q6(value_by_history.get(pair, ZERO)) != q6(history.last_value):
            findings.append(Finding("history_value_differs", history_ref))
    # per lot: v1's own sum of the stored quantities by lot against what landed; a difference is explained only when the
    # history has a count, a listed movement, a decreasing return or a named line
    v1_by_lot: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: ZERO)
    for m in plan.movements.values():
        if m.lot is not None:
            v1_by_lot[(m.item, m.warehouse, m.lot)] += v1_signed_quantity(m)
    differing = 0
    for lot_key in sorted(set(v1_by_lot) | set(by_lot)):
        if q6(v1_by_lot.get(lot_key, ZERO)) != q6(by_lot.get(lot_key, ZERO)):
            differing += 1
            if lot_key[:2] not in explained_lot_histories and lot_key[:2] not in missing_parent:
                findings.append(Finding("lot_quantity_differs", ":".join(lot_key)))
    value = _value_gap(source, plan, landed_rows, line_totals, destination, movement_table, scope, args)
    return Reconciliation(
        source_movements=len(plan.movements),
        landed=landed,
        listed=listed,
        by_reason=tuple(sorted(by_reason.items())),
        histories=len(plan.histories),
        named_lines=tuple(sorted(line_totals.items())),
        quantity_histories_checked=checked,
        lots_differing=differing,
        value=value,
        findings=tuple(sorted(findings)),
        histories_needing_store_count=unsettled,
    )


def _value_gap(
    source: sa.Connection,
    plan: StockPlan,
    landed_rows: Mapping[str, tuple[str, str, str | None, Decimal, Decimal]],
    line_totals: Mapping[str, int],
    destination: sa.Connection,
    movement_table: str,
    scope: str = "",
    args: Mapping[str, Any] | None = None,
) -> ValueGap | None:
    """The 1300 gap split into named causes. None when v1's ledger is not in the extract (it is then never guessed)."""

    journals = _journal_ids(source)
    cited = {journals[key] for key in landed_rows if key in journals}
    ledger = _ledger(source, cited)
    if ledger is None:
        return None
    balance, without = ledger
    total = _sum(
        _dec(r[0]) or ZERO
        for r in destination.execute(sa.text(f"SELECT value_delta FROM {movement_table}{scope}"), dict(args or {}))  # noqa: S608
    )
    counts = no_journal = cost_adjusted = posted_returns = ZERO
    movements_of_v1 = ZERO
    for key, (_item, _warehouse, _lot, _delta, value) in landed_rows.items():
        movements_of_v1 += value
        row = plan.rows[key]
        if row.is_count:
            counts += value
        elif not row.journal:
            no_journal += value
        else:
            cost_adjusted += value - row.recorded_value
            if row.return_decrease:
                posted_returns += 2 * row.recorded_value
    named = total - movements_of_v1
    gap = q6(total - balance)
    explained = counts + no_journal + named + cost_adjusted + posted_returns - without
    return ValueGap(
        movements_value=total,
        ledger_balance=balance,
        gap=gap,
        counts=q6(counts),
        no_journal=q6(no_journal),
        named_lines=q6(named),
        cost_adjusted=q6(cost_adjusted),
        ledger_without_movement=q6(-without),
        unexplained=q6(gap - explained),
        posted_returns=q6(posted_returns),
    )


__all__ = [
    "COUNTS",
    "COUNT_COST_CAPPED",
    "COUNT_COST_ESTIMATED",
    "COUNT_COUNT_LANDED",
    "COUNT_NEEDS_STORE_COUNT",
    "COUNT_ORDER_WITHOUT_NAME",
    "COUNT_RECEIPT_COST_MISSING",
    "COUNT_RETURN_DECREASE",
    "COUNT_VALUE_RELEASED",
    "DETAIL_CUTOVER",
    "DETAIL_LINE_COST_MISSING",
    "DETAIL_LINE_WITHOUT_LOT",
    "DETAIL_OPENING",
    "DETAIL_PARENT_NOT_LANDED",
    "KIND_BY_TYPE",
    "LEDGER_ACCOUNT",
    "LINE_KIND",
    "LINE_SOURCE_PREFIX",
    "MAP_NAME",
    "REASON_CUTOVER",
    "REASON_OPENING",
    "REFUSALS",
    "REFUSE_COST",
    "REFUSE_COUNT_NO_CHANGE",
    "REFUSE_DATE",
    "REFUSE_NEGATIVE_AFTER_COUNT",
    "REFUSE_NEGATIVE_ON_HAND",
    "REFUSE_NO_CHANGE",
    "REFUSE_PARENT_NOT_LANDED",
    "REFUSE_QUANTITY",
    "REFUSE_TYPE",
    "STEP",
    "Finding",
    "HistoryPlan",
    "NamedLine",
    "Reconciliation",
    "RowPlan",
    "SourceMovement",
    "StockPlan",
    "ValueGap",
    "basis",
    "build_plan",
    "canonical",
    "histories_detail",
    "is_count",
    "line_rows",
    "plan_movements",
    "q6",
    "read_movements",
    "reconcile",
    "summary",
    "v1_signed_quantity",
]
