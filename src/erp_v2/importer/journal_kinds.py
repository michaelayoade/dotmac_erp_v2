"""Journal types (design c0-status-words 7.2): v1 has nine journal types; v2 holds the first five as they are
(STANDARD, ADJUSTMENT, CLOSING, OPENING, REVERSAL).

RECURRING lands as STANDARD and REVALUATION as ADJUSTMENT: the amounts do not change, and each is counted by name so
the receipt and the gate show how many journals were re-typed. INTERCOMPANY and CONSOLIDATION have no v2 kind and are
refused by name (``journal_entry_kind_unmapped``): one landed as something else would state what v1 did not."""

from __future__ import annotations

from typing import Any, Final

import sqlalchemy as sa

from erp_v2.importer import status_maps

MAP_NAME: Final = "journal_kind_by_legacy"
RECURRING_AS_STANDARD: Final = "journal_recurring_as_standard"
REVALUATION_AS_ADJUSTMENT: Final = "journal_revaluation_as_adjustment"
_COUNTED: Final = {"RECURRING": RECURRING_AS_STANDARD, "REVALUATION": REVALUATION_AS_ADJUSTMENT}


def basis(source: sa.Connection) -> tuple[dict[Any, Any], dict[str, int]]:
    """The closed kind map and, per re-typed word, how many v1 journals carry it (a count, never a value)."""

    counts = {name: 0 for name in _COUNTED.values()}
    for word, n in source.execute(
        sa.text("SELECT journal_type, count(*) FROM journal_entry GROUP BY journal_type")
    ).all():
        if word in _COUNTED:
            counts[_COUNTED[word]] += int(n)
    return status_maps.status_map(MAP_NAME), counts
