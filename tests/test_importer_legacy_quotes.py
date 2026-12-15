"""v1 quote status: closed total map, named refusals for closed quotes and their lines, reconciliation (ruling
2026-12-15). SQLite-shaped, no hosted services; the PostgreSQL landing test is test_importer_legacy_quotes_pg.py."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from erp_v2.importer import legacy_quotes as lq
from erp_v2.importer.enrolment import _quote_line_parent, _quote_status_by_legacy
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.spec import DestinationColumn, build_spec

STATUSES = ("DRAFT", "SENT", "VIEWED", "ACCEPTED", "REJECTED", "EXPIRED", "CONVERTED", "VOID")
OPEN = {"DRAFT": "draft", "SENT": "sent", "VIEWED": "sent", "REJECTED": "rejected", "EXPIRED": "expired"}
CLOSED_REASON = {
    "ACCEPTED": lq.R_ACCEPTED_UNCONVERTED,
    "CONVERTED": lq.R_CONVERTED,
    "VOID": lq.R_VOID,
}


def _col(name: str, nullable: bool = False) -> DestinationColumn:
    return DestinationColumn(name, nullable=nullable, has_default=False)


def _quote_spec():
    return build_spec(
        source_table="quote",
        destination_table="quotes",
        source_columns=("quote_id", "organization_id", "status", "accepted_at", "converted_to_invoice_id"),
        destination_columns=(
            _col("id"),
            _col("tenant_id"),
            _col("status"),
            _col("accepted_at", True),
            _col("accepted_by_kind", True),
            _col("accepted_event_id", True),
            _col("accepted_snapshot_sha256", True),
            _col("accepted_handoff", True),
        ),
        constants={"accepted_at": None},
        lookups={"status": ("quote_status_by_legacy", "id", "status")},
    )


def _line_spec():
    return build_spec(
        source_table="quote_line",
        destination_table="quote_lines",
        source_columns=("line_id", "quote_id", "line_number"),
        destination_columns=(_col("id"), _col("quote_id"), _col("position")),
        renames={"id": "line_id", "position": "line_number"},
        fk_rewrites={"quote_id": "quote_line_parent"},
    )


def _src(statuses: dict[str, str | None], *, invoice: dict[str, str] | None = None, with_lines: bool = True):
    src = sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE quote (quote_id TEXT, organization_id TEXT, status TEXT, accepted_at TEXT, "
                "converted_to_invoice_id TEXT, converted_to_so_id TEXT)"
            )
        )
        c.execute(sa.text("CREATE TABLE quote_line (line_id TEXT, quote_id TEXT, line_number INTEGER)"))
        for qid, status in statuses.items():
            c.execute(
                sa.text("INSERT INTO quote VALUES (:q,'t1',:s,'2026-01-01',:i,NULL)"),
                {"q": qid, "s": status, "i": (invoice or {}).get(qid)},
            )
            if with_lines:
                c.execute(sa.text("INSERT INTO quote_line VALUES (:l,:q,1)"), {"l": "l-" + qid, "q": qid})
    return src


def _dst():
    dst = sa.create_engine("sqlite://")
    with dst.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE quotes (id TEXT, tenant_id TEXT, status TEXT, accepted_at TEXT, accepted_by_kind TEXT, "
                "accepted_event_id TEXT, accepted_snapshot_sha256 TEXT, accepted_handoff TEXT)"
            )
        )
        c.execute(sa.text("CREATE TABLE quote_lines (id TEXT, quote_id TEXT, position INTEGER)"))
    return dst


def _run(statuses, **kw):
    src, dst = _src(statuses, **kw), _dst()
    with src.connect() as s, dst.begin() as d:
        maps = {
            "quote_status_by_legacy": _quote_status_by_legacy(s, d),
            "quote_line_parent": _quote_line_parent(s, d),
        }
        q = execute_transform(s, d, _quote_spec(), id_maps=maps)
        ln = execute_transform(s, d, _line_spec(), id_maps=maps)
        quotes = [tuple(r) for r in d.execute(sa.text("SELECT id, status FROM quotes ORDER BY id"))]
        lines = [tuple(r) for r in d.execute(sa.text("SELECT quote_id FROM quote_lines ORDER BY id"))]
    return q, ln, quotes, lines


def test_map_is_total_over_the_eight_v1_values() -> None:
    assert set(STATUSES) == set(lq.ALL_LEGACY_STATUSES) and len(lq.ALL_LEGACY_STATUSES) == 8
    for status in STATUSES:
        verdict = lq.classify(status)
        assert (status in OPEN) == ("status" in verdict) and (status in OPEN) != (lq.REFUSAL_KEY in verdict)


@pytest.mark.parametrize("status", STATUSES)
def test_each_status(status: str) -> None:
    q, ln, quotes, lines = _run({"q1": status})
    if status in OPEN:
        assert quotes == [("q1", OPEN[status])] and q.written == 1 and not q.exceptions
        assert lines == [("q1",)] and ln.written == 1
    else:
        assert quotes == [] and lines == []
        assert [e.reason for e in q.exceptions] == [f"transform_queue:{CLOSED_REASON[status]}"]
        assert [e.reason for e in ln.exceptions] == [f"transform_queue:{lq.line_reason(CLOSED_REASON[status])}"]


def test_accepted_with_conversion_is_split_from_unconverted() -> None:
    q, _, quotes, _ = _run({"a": "ACCEPTED", "b": "ACCEPTED"}, invoice={"b": "inv1"})
    assert quotes == []
    reasons = {e.source_key: e.reason for e in q.exceptions}
    assert reasons == {
        "a": f"transform_queue:{lq.R_ACCEPTED_UNCONVERTED}",
        "b": f"transform_queue:{lq.R_ACCEPTED_CONVERTED}",
    }
    # the census of live accepted-but-unconverted quotes is the itemised reason
    assert lq.reconcile(q)["keys_by_reason"][lq.R_ACCEPTED_UNCONVERTED] == ["a"]


@pytest.mark.parametrize("status", ["Draft", "sent", "ARCHIVED", "", None])
def test_unknown_status_refused_by_name_never_passed_through(status) -> None:
    q, ln, quotes, lines = _run({"q1": status})
    assert quotes == [] and lines == []
    assert [e.reason for e in q.exceptions] == [f"transform_queue:{lq.R_UNKNOWN}"]
    assert [e.reason for e in ln.exceptions] == [f"transform_queue:{lq.line_reason(lq.R_UNKNOWN)}"]


def test_lines_of_refused_quotes_are_named_not_foreign_key_failures() -> None:
    statuses = {"o1": "DRAFT", "o2": "VIEWED", "c1": "ACCEPTED", "c2": "CONVERTED", "c3": "VOID", "u1": "WEIRD"}
    _, ln, _, lines = _run(statuses)
    assert lines == [("o1",), ("o2",)]
    assert ln.written == 2 and len(ln.exceptions) == 4
    assert all(e.reason.startswith("transform_queue:legacy_quote_line_of_") for e in ln.exceptions)
    assert not any("ForeignKey" in e.reason or "id-map" in e.reason for e in ln.exceptions)


def test_reconciliation_equation_read_equals_written_plus_named_refusals() -> None:
    statuses = {f"q{i}": s for i, s in enumerate(STATUSES)} | {"qx": "WEIRD"}
    q, ln, _, _ = _run(statuses)
    for report, written in ((q, 5), (ln, 5)):
        rec = lq.reconcile(report)
        assert rec["read"] == 9 and rec["written"] == written
        assert rec["named_refusals"] == 4 and rec["other_exception_rows"] == 0
        assert rec["read"] == rec["written"] + rec["named_refusals"]
        assert rec["balanced"] and rec["fully_named"]
        assert sum(rec["by_reason"].values()) == 4
    assert not q.complete  # refusals keep complete false, like the other by-design families


def test_no_accepted_field_is_ever_written() -> None:
    src, dst = _src({"o1": "SENT", "o2": "REJECTED", "c1": "ACCEPTED"}), _dst()
    with src.connect() as s, dst.begin() as d:
        maps = {"quote_status_by_legacy": _quote_status_by_legacy(s, d)}
        execute_transform(s, d, _quote_spec(), id_maps=maps)
        rows = d.execute(
            sa.text(
                "SELECT accepted_at, accepted_by_kind, accepted_event_id, accepted_snapshot_sha256, accepted_handoff "
                "FROM quotes"
            )
        ).all()
    assert len(rows) == 2 and all(tuple(r) == (None,) * 5 for r in rows)  # source accepted_at was non-null
    spec = _quote_spec()
    assert not [c for c in spec.column_map if c.startswith("accepted") and c != "accepted_at"]
    assert "accepted_at" not in spec.column_map and spec.constants["accepted_at"] is None


def test_real_pairing_declares_closed_map_and_no_accepted_mapping() -> None:
    from test_importer_waves36 import _dest_tables  # same destination models as the other wave36 specs

    from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

    quotes = next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_sales.quotes")
    lines = next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_sales.quote_lines")
    assert next(iter(quotes.lookups)) == "status"  # first: a refused status is the named refusal
    assert quotes.lookups["status"] == ("quote_status_by_legacy", "id", "status")
    assert quotes.constants["accepted_at"] is None
    assert lines.fk_rewrites == {"quote_id": "quote_line_parent"}
    assert "mod_sales.quotes" in _dest_tables()


def test_refusal_key_matches_the_executor() -> None:
    from erp_v2.importer import executor, transforms

    assert lq.REFUSAL_KEY == executor.TRANSFORM_REFUSAL_KEY == transforms.REFUSAL_KEY


def test_receipt_section_reports_counts_digests_and_the_accepted_unconverted_census() -> None:
    statuses = {f"q{i}": s for i, s in enumerate(STATUSES)} | {"qa2": "ACCEPTED"}
    q, ln, _, _ = _run(statuses)
    q.destination_table, ln.destination_table = "mod_sales.quotes", "mod_sales.quote_lines"
    apply = lq.receipt_section([q, ln], dry_run=False)
    assert apply["equation_proven"] is True
    quotes = apply["specs"]["mod_sales.quotes"]
    assert quotes["read"] == 9 and quotes["written"] == 5 and quotes["named_refusals"] == 4
    assert quotes["balanced"] and quotes["fully_named"]
    assert quotes["by_reason"][lq.R_ACCEPTED_UNCONVERTED] == 2
    assert quotes["accepted_unconverted_census"]["count"] == 2
    assert len(quotes["accepted_unconverted_census"]["keys_sha256"]) == 64
    assert "keys_by_reason" not in quotes  # digests only; the keys are in the receipt exceptions
    assert "accepted_unconverted_census" not in apply["specs"]["mod_sales.quote_lines"]
    assert lq.receipt_section([q], dry_run=True)["equation_proven"] is False


def _report(table: str, read: int, written: int, refused: int = 0, other: int = 0):
    from erp_v2.importer.executor import RowException, TransformReport

    exceptions = [RowException(table, f"r{i}", "status", f"transform_queue:{lq.R_VOID}") for i in range(refused)] + [
        RowException(table, f"o{i}", "*", "destination rejected row (CheckViolation)") for i in range(other)
    ]
    return TransformReport(
        source_table="quote", destination_table=table, read=read, written=written, exceptions=exceptions
    )


_QUOTES, _LINES = "mod_sales.quotes", "mod_sales.quote_lines"


def test_equation_not_proven_without_reports() -> None:
    section = lq.receipt_section([], dry_run=False)
    assert section["equation_proven"] is False and section["applied"] is True
    assert section["in_scope"] is False and section["specs"] == {}
    assert section["missing_specs"] == [_LINES, _QUOTES]


def test_equation_not_proven_when_a_spec_is_missing() -> None:
    section = lq.receipt_section([_report(_QUOTES, 5, 5)], dry_run=False)
    assert section["equation_proven"] is False and section["in_scope"] is True
    assert section["missing_specs"] == [_LINES]


def test_equation_not_proven_when_imbalanced() -> None:
    # 5 read, 3 written, 1 exception row: one row unaccounted for
    section = lq.receipt_section([_report(_QUOTES, 5, 5), _report(_LINES, 5, 3, refused=1)], dry_run=False)
    assert section["specs"][_LINES]["balanced"] is False
    assert section["equation_proven"] is False and section["missing_specs"] == []


def test_equation_not_proven_on_a_dry_run() -> None:
    section = lq.receipt_section([_report(_QUOTES, 5, 5), _report(_LINES, 5, 5)], dry_run=True)
    assert section["applied"] is False and section["dry_run"] is True
    assert all(s["balanced"] for s in section["specs"].values())
    assert section["equation_proven"] is False


def test_duplicate_destination_is_flagged_not_overwritten() -> None:
    first, repeat = _report(_QUOTES, 5, 5), _report(_QUOTES, 9, 0, refused=9)
    section = lq.receipt_section([first, repeat, _report(_LINES, 5, 5)], dry_run=False)
    assert section["duplicate_specs"] == [_QUOTES]
    assert section["specs"][_QUOTES]["read"] == 5  # the first report is kept
    assert section["equation_proven"] is False


def test_equation_proven_on_apply_with_both_specs_balanced_even_if_not_fully_named() -> None:
    section = lq.receipt_section(
        [_report(_QUOTES, 5, 3, refused=1, other=1), _report(_LINES, 5, 3, refused=1, other=1)], dry_run=False
    )
    assert all(not s["fully_named"] for s in section["specs"].values())
    assert section["missing_specs"] == [] and section["duplicate_specs"] == []
    assert section["equation_proven"] is True and section["in_scope"] is True
