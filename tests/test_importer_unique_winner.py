"""Source-side unique-key winners (importer-fix design 1.4), on synthetic legacy-shaped sqlite tables.

The point of the feature: with landing order alone, a paid copy that the database then refuses for another reason
lets an unpaid twin take the document number. The winner is decided in the source, so neither copy lands."""

from __future__ import annotations

from unittest.mock import patch

import pytest
import sqlalchemy as sa

from erp_v2.importer.executor import execute_transform
from erp_v2.importer.pipeline import run_import
from erp_v2.importer.spec import DestinationColumn, UniqueWinner, build_spec
from erp_v2.importer.sub_origin import SubOriginPolicy
from erp_v2.importer.unique_winner import UniqueWinnerRefused, superseded_reason

CONSTRAINT = "uq_supplier_invoices_supplier_document"
RANK = (
    "status",
    ("PAID", "POSTED", "APPROVED", "SUBMITTED", "DRAFT", "REJECTED", "VOID"),
)
SOURCE_COLUMNS = (
    "invoice_id",
    "organization_id",
    "supplier_id",
    "supplier_invoice_number",
    "status",
    "created_at",
    "total",
)


def _winner(**overrides) -> UniqueWinner:
    kwargs = {
        "constraint": CONSTRAINT,
        "keys": ("organization_id", "supplier_id", "supplier_invoice_number"),
        "rank": RANK,
        "order": ("created_at:asc", "invoice_id:asc"),
    }
    kwargs.update(overrides)
    return UniqueWinner(**kwargs)


def _spec(winner: UniqueWinner | None = None, **overrides):
    kwargs = {
        "source_table": "inv",
        "destination_table": "inv_out",
        "source_columns": SOURCE_COLUMNS,
        "destination_columns": (
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("tenant_id", nullable=False, has_default=False),
            DestinationColumn("supplier_ref", nullable=False, has_default=False),
            DestinationColumn("supplier_document_number", nullable=True, has_default=False),
            DestinationColumn("total_amount", nullable=False, has_default=False),
        ),
        "renames": {
            "id": "invoice_id",
            "supplier_ref": "supplier_id",
            "supplier_document_number": "supplier_invoice_number",
            "total_amount": "total",
        },
        "unique_winner": winner if winner is not None else _winner(),
    }
    kwargs.update(overrides)
    return build_spec(**kwargs)


def _engines(rows):
    """``rows``: (invoice_id, number, status, created_at, total); one organization and supplier unless a 6th item."""

    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE inv (invoice_id TEXT, organization_id TEXT, supplier_id TEXT, "
                "supplier_invoice_number TEXT, status TEXT, created_at TEXT, total INTEGER)"
            )
        )
        for row in rows:
            invoice_id, number, status, created_at, total, *rest = row
            supplier = rest[0] if rest else "s1"
            c.execute(
                sa.text("INSERT INTO inv VALUES (:i, 'o1', :s, :n, :st, :c, :t)"),
                {"i": invoice_id, "s": supplier, "n": number, "st": status, "c": created_at, "t": total},
            )
    with dst.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE inv_out (id TEXT PRIMARY KEY, tenant_id TEXT, supplier_ref TEXT, "
                "supplier_document_number TEXT, total_amount INTEGER CHECK (total_amount > 0), "
                "UNIQUE (tenant_id, supplier_ref, supplier_document_number))"
            )
        )
    return src, dst


def _run(rows, *, dry_run=False, spec=None):
    src, dst = _engines(rows)
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec or _spec(), dry_run=dry_run)
        landed = sorted(r[0] for r in d_.execute(sa.text("SELECT id FROM inv_out")))
    return report, landed


def _superseded(report):
    return {e.source_key for e in report.exceptions if e.reason == superseded_reason(CONSTRAINT)}


def test_paid_beats_an_older_draft_and_the_loser_is_named() -> None:
    report, landed = _run(
        [
            ("draft", "N1", "DRAFT", "2026-01-01", 10),
            ("paid", "N1", "PAID", "2026-02-01", 10),
            ("other", "N2", "DRAFT", "2026-01-01", 10),
        ]
    )
    assert landed == ["other", "paid"]
    assert _superseded(report) == {"draft"}
    assert report.read == 3 and report.written == 2 and report.refused == 1
    (exc,) = report.exceptions
    assert exc.reason == "duplicate_key_superseded:uq_supplier_invoices_supplier_document"


def test_a_paid_winner_the_database_refuses_does_not_hand_the_key_to_the_draft() -> None:
    report, landed = _run(
        [
            ("draft", "N1", "DRAFT", "2026-01-01", 10),
            ("paid", "N1", "PAID", "2026-02-01", 0),  # fails total_amount > 0
        ]
    )
    assert landed == []  # neither copy lands: the group stays visible
    assert _superseded(report) == {"draft"}
    rejected = [e for e in report.exceptions if e.source_key == "paid"]
    assert len(rejected) == 1 and rejected[0].reason.startswith("destination rejected row")
    assert report.written == 0 and report.refused == 2


def test_null_document_numbers_never_conflict() -> None:
    report, landed = _run(
        [
            ("a", None, "DRAFT", "2026-01-01", 10),
            ("b", None, "DRAFT", "2026-01-02", 10),
            ("c", "N1", "DRAFT", "2026-01-01", 10),
        ]
    )
    assert landed == ["a", "b", "c"]
    assert not report.exceptions


def test_same_number_for_different_suppliers_is_not_a_duplicate() -> None:
    report, landed = _run(
        [
            ("a", "N1", "DRAFT", "2026-01-01", 10, "s1"),
            ("b", "N1", "DRAFT", "2026-01-01", 10, "s2"),
        ]
    )
    assert landed == ["a", "b"] and not report.exceptions


def test_ties_break_by_date_then_id() -> None:
    # same status: the older created_at wins
    report, landed = _run(
        [
            ("z-old", "N1", "DRAFT", "2026-01-01", 10),
            ("a-new", "N1", "DRAFT", "2026-03-01", 10),
        ]
    )
    assert landed == ["z-old"] and _superseded(report) == {"a-new"}
    # same status and date: the lower invoice id wins
    report, landed = _run(
        [
            ("b", "N1", "DRAFT", "2026-01-01", 10),
            ("a", "N1", "DRAFT", "2026-01-01", 10),
            ("c", "N1", "DRAFT", "2026-01-01", 10),
        ]
    )
    assert landed == ["a"] and _superseded(report) == {"b", "c"}


def test_rank_orders_the_statuses() -> None:
    report, landed = _run(
        [
            ("v", "N1", "VOID", "2026-01-01", 10),
            ("r", "N1", "REJECTED", "2026-01-01", 10),
            ("s", "N1", "SUBMITTED", "2026-01-01", 10),
            ("p", "N1", "POSTED", "2026-01-01", 10),
        ]
    )
    assert landed == ["p"] and _superseded(report) == {"v", "r", "s"}


def test_dry_run_and_apply_name_the_same_keys() -> None:
    rows = [
        ("draft", "N1", "DRAFT", "2026-01-01", 10),
        ("paid", "N1", "PAID", "2026-02-01", 10),
        ("void", "N1", "VOID", "2026-01-01", 10),
        ("lone", "N2", "DRAFT", "2026-01-01", 10),
    ]
    dry, dry_landed = _run(rows, dry_run=True)
    applied, _ = _run(rows)
    assert dry_landed == []  # a dry run writes nothing
    assert _superseded(dry) == _superseded(applied) == {"draft", "void"}
    assert dry.written == 2  # the expectation: read minus the named losers


def test_unknown_status_refuses_before_any_write() -> None:
    src, dst = _engines(
        [
            ("a", "N1", "DRAFT", "2026-01-01", 10),
            ("b", "N1", "SOMETHING_NEW", "2026-01-01", 10),
        ]
    )
    with src.connect() as s_, dst.begin() as d_:
        with pytest.raises(UniqueWinnerRefused) as err:
            execute_transform(s_, d_, _spec())
        assert "SOMETHING_NEW" not in str(err.value)  # count only, never a value
        assert d_.execute(sa.text("SELECT count(*) FROM inv_out")).scalar_one() == 0
    # NULL status counts as outside the rank too
    src, dst = _engines([("a", "N1", None, "2026-01-01", 10)])
    with src.connect() as s_, dst.begin() as d_, pytest.raises(UniqueWinnerRefused):
        execute_transform(s_, d_, _spec())


def test_a_row_with_a_null_key_may_carry_any_status() -> None:
    # Only rows that can conflict need a rank.
    report, landed = _run([("a", None, "SOMETHING_NEW", "2026-01-01", 10)])
    assert landed == ["a"] and not report.exceptions


def test_run_import_refuses_before_an_earlier_spec_is_written() -> None:
    src, dst = _engines([("a", "N1", "SOMETHING_NEW", "2026-01-01", 10)])
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE first_out (id TEXT)"))
    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE first_src (first_id TEXT)"))
        c.execute(sa.text("INSERT INTO first_src VALUES ('x')"))
    first = build_spec(
        source_table="first_src",
        destination_table="first_out",
        source_columns=("first_id",),
        destination_columns=(DestinationColumn("id", nullable=False, has_default=False),),
        renames={"id": "first_id"},
    )
    with src.connect() as s_, dst.begin() as d_:
        with pytest.raises(UniqueWinnerRefused):
            run_import(s_, d_, [first, _spec()])
        assert d_.execute(sa.text("SELECT count(*) FROM first_out")).scalar_one() == 0


def test_losers_are_refused_before_rewrites_and_lookups() -> None:
    # The loser's own lookup problem is not what the receipt names: it is superseded first.
    spec = _spec(
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("tenant_id", nullable=False, has_default=False),
            DestinationColumn("supplier_ref", nullable=False, has_default=False),
            DestinationColumn("supplier_document_number", nullable=True, has_default=False),
            DestinationColumn("total_amount", nullable=False, has_default=False),
            DestinationColumn("snapshot", nullable=False, has_default=False),
        ),
        lookups={"snapshot": ("supplier", "supplier_ref", "name")},
    )
    src, dst = _engines([("a", "N1", "PAID", "2026-01-01", 10), ("b", "N1", "DRAFT", "2026-01-01", 10)])
    with dst.begin() as c:
        c.execute(sa.text("ALTER TABLE inv_out ADD COLUMN snapshot TEXT"))
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec, id_maps={"supplier": {"s1": {"name": "Acme"}}})
    reasons = {e.source_key: e.reason for e in report.exceptions}
    assert reasons == {"b": superseded_reason(CONSTRAINT)}
    assert report.written == 1


def test_a_key_column_order_entry_that_is_the_row_key_is_not_duplicated() -> None:
    # order already ends in invoice_id: no second tie-break term is appended (the SQL would still be valid).
    report, landed = _run(
        [("b", "N1", "DRAFT", "2026-01-01", 10), ("a", "N1", "DRAFT", "2026-01-01", 10)],
        spec=_spec(_winner(order=("invoice_id:desc",))),
    )
    assert landed == ["b"] and _superseded(report) == {"a"}


def test_winner_without_rank_uses_only_order() -> None:
    report, landed = _run(
        [("a", "N1", "SOMETHING_NEW", "2026-02-01", 10), ("b", "N1", "PAID", "2026-01-01", 10)],
        spec=_spec(_winner(rank=None)),
    )
    assert landed == ["b"] and _superseded(report) == {"a"}


# --- declaration validation ------------------------------------------------------------------------------------


def test_build_spec_validates_the_winner() -> None:
    with pytest.raises(ValueError, match="absent from the source"):
        _spec(_winner(keys=("organization_id", "no_such_column")))
    with pytest.raises(ValueError, match="absent from the source"):
        _spec(_winner(rank=("no_such_status", ("A",))))
    with pytest.raises(ValueError, match="absent from the source"):
        _spec(_winner(order=("no_such_date:asc",)))
    with pytest.raises(ValueError):
        _winner(order=("created_at:sideways",))
    with pytest.raises(ValueError):
        _winner(keys=())
    with pytest.raises(ValueError):
        _winner(rank=("status", ("A", "A")))
    with pytest.raises(ValueError):
        _winner(constraint="bad name; drop")


def test_winner_cannot_combine_with_sub_origin_exclusion_or_history_cutoff() -> None:
    with pytest.raises(ValueError, match="cannot be combined"):
        _spec(
            source_columns=(*SOURCE_COLUMNS, "dotmac_sub_id"),
            sub_origin=SubOriginPolicy.EXCLUDE,
        )
    with pytest.raises(ValueError, match="cannot be combined"):
        _spec(history_cutoff="journal_line")


# --- both spec builders forward the new fields (the trap source_order fell into) ------------------------------------


def _dest_table() -> sa.Table:
    return sa.Table(
        "fixture_out",
        sa.MetaData(),
        sa.Column("id", sa.String, nullable=False),
        sa.Column("tenant_id", sa.String, nullable=False),
        sa.Column("code", sa.String, nullable=False),
        sa.Column("employee_ref", sa.String, nullable=True),
        schema="mod_people",
    )


def test_both_spec_builders_forward_unique_winner_and_soft_parents() -> None:
    import erp_v2.importer.wave2 as wave2
    from erp_v2.importer.waves36 import build_specs

    winner = UniqueWinner(constraint="uq_fixture_code", keys=("organization_id", "code"), order=("created_at:asc",))
    pairing = wave2.Pairing(
        "mod_people.fixture_out",
        "public.fixture",
        unique_winner=winner,
        soft_parents={"employee_ref": "mod_people.employees"},
    )
    columns = {"public.fixture": ("fixture_id", "organization_id", "code", "created_at", "employee_id")}
    dest = {"mod_people.fixture_out": _dest_table()}
    # the CLI executes through waves36.build_specs; wave2.build_wave2_specs is the other builder
    generic, _ = build_specs((pairing,), columns, dest)
    with patch.object(wave2, "WAVE2_PAIRINGS", (pairing,)):
        wave2_specs, _ = wave2.build_wave2_specs(columns, dest)
    for specs in (generic, wave2_specs):
        assert specs[0].unique_winner == winner
        assert dict(specs[0].soft_parents) == {"employee_ref": "mod_people.employees"}


def test_the_declared_winners_are_on_the_ruled_pairings() -> None:
    from erp_v2.importer.wave2 import WAVE2_PAIRINGS
    from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS

    invoices = next(p for p in ALL_WAVE_PAIRINGS if p.destination == "mod_payables.supplier_invoices")
    assert invoices.unique_winner is not None
    assert invoices.unique_winner.constraint == CONSTRAINT
    assert invoices.unique_winner.keys == ("organization_id", "supplier_id", "supplier_invoice_number")
    assert invoices.unique_winner.rank is not None
    column, labels = invoices.unique_winner.rank
    assert column == "status" and labels[:3] == ("PAID", "PARTIALLY_PAID", "POSTED")
    assert set(labels) == {
        "DRAFT",
        "SUBMITTED",
        "PENDING_APPROVAL",
        "APPROVED",
        "POSTED",
        "PARTIALLY_PAID",
        "PAID",
        "ON_HOLD",
        "REJECTED",
        "VOID",
        "DISPUTED",
    }
    departments = next(p for p in WAVE2_PAIRINGS if p.destination == "mod_people.departments")
    assert departments.unique_winner is not None
    assert departments.unique_winner.keys == ("organization_id", "department_code")
    assert departments.unique_winner.order == tuple(
        f"{c}:{'desc' if d else 'asc'}" for c, d in _parse(departments.source_order)
    )
    designations = next(p for p in WAVE2_PAIRINGS if p.destination == "mod_people.designations")
    assert designations.unique_winner is not None
    assert designations.unique_winner.keys == ("organization_id", "designation_code")
    assert designations.unique_winner.rank is None
    assert designations.unique_winner.order == ("is_active:desc", "created_at:asc", "designation_id:asc")


def _parse(entries):
    for entry in entries:
        column, _sep, direction = entry.partition(":")
        yield column, direction == "desc"


def test_transitions_skip_losers_so_they_get_no_second_exception() -> None:
    from erp_v2.importer.transitions import run_transitions

    src, dst = _engines(
        [
            ("paid", "N1", "PAID", "2026-02-01", 10),
            ("lost", "N1", "REJECTED", "2026-01-01", 10),  # superseded: never imported
            ("alone", "N2", "REJECTED", "2026-01-01", 10),  # a genuine unmapped-status row
        ]
    )
    spec = _spec(destination_table="mod_payables.supplier_invoices")
    with src.connect() as s_, dst.connect() as d_:
        (outcome,) = run_transitions(s_, d_, (spec,), dry_run=True)
    assert {e.source_key for e in outcome.exceptions} == {"alone"}
    assert sum(outcome.transitioned.values()) >= 1  # the paid winner is still walked
