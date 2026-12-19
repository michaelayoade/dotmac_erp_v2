"""Documents that land as a draft, get their lines, and only then move to their status (design c0-status-words B-2).

v2's own triggers refuse a new line, invitation, bid line or receipt once the parent has left ``draft``
(procurement ``pc_0001``; the same fault as claims, see ``claims.py``). So requisitions, RFQs, supplier quotations and
purchase orders land as ``draft`` through a per-row basis map, their lines land, and ``transitions`` then moves each
row to the word v1's status maps to. The procurement module has no transition trigger (only the snapshot guard, which
allows the status column to change), so the walk is one step: draft -> the final word.

The same closed map decides both places, so what lands and what is walked can never disagree: the refusals of the
status map (an unknown word, a word v2 has no state for) are the refusals of the row, by name, and the rows hanging on
a refused document say ``<noun>_not_landed`` instead of a raw database error.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer import status_maps

INITIAL: Final = "draft"
REFUSAL_KEY: Final = status_maps.REFUSAL_KEY
UNMAPPED_KEY: Final = status_maps.UNMAPPED_KEY


@dataclass(frozen=True)
class Family:
    destination: str  # schema-qualified v2 table
    source_table: str  # bare v1 table the basis reads (the importer's search path resolves the schema)
    key: str  # v1 primary key column
    status_column: str
    status_map: str | None  # closed map of status_maps; None when ``decide`` is given
    basis_map: str  # enrolment map: per document, what it lands with
    landed_map: str  # enrolment map: per document, its own id or ``<noun>_not_landed``
    noun: str


REQUISITIONS: Final = Family(
    "mod_procurement.purchase_requisitions",
    "purchase_requisition",
    "requisition_id",
    "status",
    "requisition_status_by_legacy",
    "requisition_basis",
    "requisition_landed",
    "requisition",
)
RFQS: Final = Family(
    "mod_procurement.sourcing_events",
    "request_for_quotation",
    "rfq_id",
    "status",
    "rfq_status_by_legacy",
    "rfq_basis",
    "rfq_landed",
    "rfq",
)
QUOTATIONS: Final = Family(
    "mod_procurement.bid_submissions",
    "quotation_response",
    "response_id",
    "status",
    "quotation_status_by_legacy",
    "quotation_basis",
    "quotation_landed",
    "quotation",
)
ORDERS: Final = Family(
    "mod_procurement.purchase_orders",
    "purchase_order",
    "po_id",
    "status",
    None,  # orders have their own decision (orders.py): the word, the lines and the source
    "order_basis",
    "order_landed",
    "order",
)
FAMILIES: Final[Mapping[str, Family]] = {f.destination: f for f in (REQUISITIONS, RFQS, QUOTATIONS, ORDERS)}


def not_landed(family: Family) -> str:
    return f"{family.noun}_not_landed"


def _key(value: Any) -> Any:
    return value.hex if hasattr(value, "hex") and not isinstance(value, bytes | str) else value


def decide_by_map(label: Any, closed_map: Mapping[Any, Any]) -> tuple[str | None, str | None]:
    """(final word, None) or (None, refusal reason), exactly as the executor reads a closed map: an exact label, the
    NULL entry for NULL, ``_unmapped`` for any other label."""

    entry = closed_map.get(label, closed_map.get(UNMAPPED_KEY)) if label is not None else closed_map.get(None)
    if entry is None:
        return None, "status_unknown"
    if isinstance(entry, dict) and REFUSAL_KEY in entry:
        return None, str(entry[REFUSAL_KEY])
    return str(entry), None


Decider = Callable[[sa.Connection], Mapping[Any, tuple[str | None, str | None]]]


def decisions(source: sa.Connection, family: Family) -> dict[Any, tuple[str | None, str | None]]:
    """Every v1 document: (final word, None) or (None, refusal), by id (UUID objects as 32-character hex)."""

    if family.status_map is None:
        from erp_v2.importer import orders  # orders decide on more than the word

        return dict(orders.decisions(source))
    closed = status_maps.status_map(family.status_map)
    rows = source.execute(sa.text(f"SELECT {family.key}, {family.status_column} FROM {family.source_table}"))  # noqa: S608
    return {_key(key): decide_by_map(label, closed) for key, label in rows}


def basis(source: sa.Connection, family: Family) -> dict[Any, dict[str, Any]]:
    """Per document: it lands ``draft`` (carrying ``final``, the word the walk takes it to) or is a named refusal."""

    out: dict[Any, dict[str, Any]] = {}
    for key, (final, refusal) in decisions(source, family).items():
        out[key] = {REFUSAL_KEY: refusal} if refusal is not None else {"status": INITIAL, "final": final}
    return out


def landed(source: sa.Connection, family: Family) -> dict[Any, Any]:
    """Rewrite map for the rows that hang on a document: its own id when it lands, else ``<noun>_not_landed``."""

    return {
        key: {REFUSAL_KEY: not_landed(family)} if refusal is not None else key
        for key, (_final, refusal) in decisions(source, family).items()
    }


def final_statuses(source: sa.Connection, family: Family) -> dict[Any, str]:
    """Document id -> the word the walk takes it to, for the documents that land."""

    return {key: final for key, (final, refusal) in decisions(source, family).items() if refusal is None and final}


class DirectPaths(dict):
    """The walk of a procurement document: one step from draft to any word of its (closed) map, none for draft."""

    def __contains__(self, word: object) -> bool:
        return isinstance(word, str)

    def __getitem__(self, word: str) -> tuple[str, ...]:
        return () if word == INITIAL else (word,)


__all__ = [
    "FAMILIES",
    "ORDERS",
    "QUOTATIONS",
    "REQUISITIONS",
    "RFQS",
    "DirectPaths",
    "Family",
    "basis",
    "decide_by_map",
    "decisions",
    "final_statuses",
    "landed",
    "not_landed",
]
