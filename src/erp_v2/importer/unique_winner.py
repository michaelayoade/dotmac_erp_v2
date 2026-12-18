"""Source-side winners for destination unique keys.

Why not landing order: with ``source_order`` alone the best copy lands first, but if the database then refuses it for
another reason (an amount check, say) the next twin takes the key, and a draft or unpaid copy stands in for a bill
that was already paid. The winner is therefore decided here, in the source, before any row is rewritten or written:
every other row of a key group becomes the named refusal ``duplicate_key_superseded:<constraint>``. The winner keeps
the key even when it is refused later, so neither copy lands and the group stays visible.

Only identifiers from the validated spec reach the SQL; rank labels are bound parameters. Rows with a NULL in any key
column never conflict (as in the database) and are never superseded.
"""

from __future__ import annotations

import sqlalchemy as sa

from erp_v2.importer.spec import TransformSpec, UniqueWinner, parse_winner_order

SUPERSEDED_REASON_PREFIX = "duplicate_key_superseded:"


class UniqueWinnerRefused(RuntimeError):
    """The run must stop before any write: the declared winner rule cannot decide every row."""


def superseded_reason(constraint: str) -> str:
    return f"{SUPERSEDED_REASON_PREFIX}{constraint}"


def _non_null_keys(winner: UniqueWinner) -> str:
    return " AND ".join(f"{column} IS NOT NULL" for column in winner.keys)


def check_rank_labels(source_connection: sa.Connection, spec: TransformSpec) -> None:
    """Fail closed: a rank column value outside the declared order (or NULL) refuses the run, with a count only."""

    winner = spec.unique_winner
    if winner is None or winner.rank is None:
        return
    column, labels = winner.rank
    params = {f"_wl{i}": label for i, label in enumerate(labels)}
    placeholders = ", ".join(f":{name}" for name in params)
    outside = source_connection.execute(
        sa.text(
            f"SELECT count(*) FROM {spec.source_table} "  # noqa: S608
            f"WHERE {_non_null_keys(winner)} AND ({column} IS NULL OR CAST({column} AS TEXT) NOT IN ({placeholders}))"
        ),
        params,
    ).scalar_one()
    if outside:
        raise UniqueWinnerRefused(
            f"unique winner {winner.constraint}: {outside} source row(s) carry a {column} value outside the declared "
            "rank; refusing the run before any write"
        )


def superseded_keys(source_connection: sa.Connection, spec: TransformSpec, key_source: str) -> frozenset[str]:
    """Source keys (``str``) of every loser, computed once per spec with a window function over the source table."""

    winner = spec.unique_winner
    if winner is None:
        return frozenset()
    check_rank_labels(source_connection, spec)
    params: dict[str, str] = {}
    order_terms: list[str] = []
    if winner.rank is not None:
        column, labels = winner.rank
        whens = []
        for i, label in enumerate(labels):
            params[f"_wl{i}"] = label
            whens.append(f"WHEN CAST({column} AS TEXT) = :_wl{i} THEN {i}")
        order_terms.append(f"CASE {' '.join(whens)} ELSE {len(labels)} END")
    parsed = parse_winner_order(winner.order)
    order_terms.extend(f"{column} {'DESC' if desc else 'ASC'} NULLS LAST" for column, desc in parsed)
    if key_source not in {column for column, _desc in parsed}:
        order_terms.append(f"{key_source} ASC NULLS LAST")
    partition = ", ".join(winner.keys)
    rows = source_connection.execute(
        sa.text(
            f"SELECT {key_source} FROM ("  # noqa: S608
            f"SELECT {key_source}, ROW_NUMBER() OVER (PARTITION BY {partition} ORDER BY {', '.join(order_terms)}) "
            f"AS _winner_rank FROM {spec.source_table} WHERE {_non_null_keys(winner)}"
            ") _winners WHERE _winner_rank > 1"
        ),
        params,
    )
    return frozenset(str(row[0]) for row in rows)


__all__ = [
    "SUPERSEDED_REASON_PREFIX",
    "UniqueWinnerRefused",
    "check_rank_labels",
    "superseded_keys",
    "superseded_reason",
]
