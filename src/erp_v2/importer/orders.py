"""Purchase orders: the v1 word, the lines that must agree with it, and the source a v2 order must have (design 4).

v2 words: draft, pending_approval, approved, partially_received, received, cancelled, closed. v1's status is mapped
by word (4.1); a PARTIALLY_RECEIVED or RECEIVED order is only believed when its own line quantities agree (v1 works
the word out from goods receipts, and there are none). Nothing here guesses a word, and an unknown one is refused.

Until Starter procurement 0.1.0a2 lets an order name an outside source (design B-4: ck_purchase_orders_source_required
needs a requisition or an evaluation, which no v1 order has), EVERY order is refused by name,
``order_outside_source_unavailable``, after the word and the lines have been judged. ``OUTSIDE_SOURCE_AVAILABLE`` is
the switch that release turns (importer PR 5); it is False here, and no unreleased Starter code is used.

The switch alone is NOT enough to land every word (review M6). An order that has passed submission (pending approval,
approved, partly or fully received, closed) would be landed by one direct update, with no submit step, no fingerprint
and no approval time, and procurement then refuses to approve or receive it. Those words stay refused by name,
``order_submit_step_unavailable``, until the importer runs Starter's submit step (a second switch,
``SUBMIT_STEP_AVAILABLE``, turned with that step). Only draft and cancelled orders can land with the source alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import sqlalchemy as sa

OUTSIDE_SOURCE_AVAILABLE: Final = False
SUBMIT_STEP_AVAILABLE: Final = False

REASON_SUPERSEDED: Final = "order_superseded_no_v2_state"
REASON_UNKNOWN: Final = "order_status_unknown"
REASON_RECEIPT_MISMATCH: Final = "order_receipt_mismatch"
REASON_SOURCE: Final = "order_outside_source_unavailable"
REASON_LINES_UNREADABLE: Final = "order_line_quantity_invalid"
REASON_SUBMIT_STEP: Final = "order_submit_step_unavailable"
# v2 words that need the submit step behind them (fingerprint, approval time)
_NEEDS_SUBMIT_STEP: Final = frozenset({"pending_approval", "approved", "partially_received", "received", "closed"})

_SAME_WORD: Final[Mapping[str, str]] = {
    "DRAFT": "draft",
    "PENDING_APPROVAL": "pending_approval",
    "APPROVED": "approved",
    "CANCELLED": "cancelled",
    "CLOSED": "closed",
}
_RECEIVED_WORDS: Final[Mapping[str, str]] = {"PARTIALLY_RECEIVED": "partially_received", "RECEIVED": "received"}


def _quantity(value: Any) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("not a number") from exc
    if not number.is_finite():
        raise ValueError("not finite")
    return number


def decide(
    status: Any,
    lines: list[tuple[Any, Any]],
    *,
    outside_source: bool | None = None,
    submit_step: bool | None = None,
) -> tuple[str | None, str | None]:
    """(v2 word, None) or (None, named refusal) for one order; ``lines`` is (quantity ordered, quantity received)."""

    available = OUTSIDE_SOURCE_AVAILABLE if outside_source is None else outside_source
    stepped = SUBMIT_STEP_AVAILABLE if submit_step is None else submit_step
    if status in _SAME_WORD:
        final: str | None = _SAME_WORD[status]
    elif status == "SUPERSEDED":
        return None, REASON_SUPERSEDED  # no v1 code writes it; no v2 state exists for it
    elif status in _RECEIVED_WORDS:
        try:
            quantities = [(_quantity(o), _quantity(r)) for o, r in lines]
        except ValueError:
            return None, REASON_LINES_UNREADABLE
        if not quantities:
            return None, REASON_RECEIPT_MISMATCH
        all_in = all(received == ordered for ordered, received in quantities)
        some_in = any(received > 0 for _ordered, received in quantities)
        agrees = all_in if status == "RECEIVED" else (some_in and not all_in)
        if not agrees:
            return None, REASON_RECEIPT_MISMATCH
        final = _RECEIVED_WORDS[status]
    else:
        return None, REASON_UNKNOWN
    if not available:
        return None, REASON_SOURCE
    if final in _NEEDS_SUBMIT_STEP and not stepped:
        return None, REASON_SUBMIT_STEP
    return final, None


def decisions(source: sa.Connection) -> dict[Any, tuple[str | None, str | None]]:
    lines: dict[Any, list[tuple[Any, Any]]] = {}
    for key, ordered, received in source.execute(
        sa.text("SELECT po_id, quantity_ordered, quantity_received FROM purchase_order_line")
    ):
        lines.setdefault(_key(key), []).append((ordered, received))
    return {
        _key(key): decide(status, lines.get(_key(key), []))
        for key, status in source.execute(sa.text("SELECT po_id, status FROM purchase_order"))
    }


def _key(value: Any) -> Any:
    return value.hex if hasattr(value, "hex") and not isinstance(value, bytes | str) else value


__all__ = ["OUTSIDE_SOURCE_AVAILABLE", "SUBMIT_STEP_AVAILABLE", "decide", "decisions"]
