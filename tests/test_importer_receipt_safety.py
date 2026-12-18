"""Receipt safety (importer-fix design 1.5): no database message line in the receipt; landed rows not refused."""

from __future__ import annotations

import re

import sqlalchemy as sa

from erp_v2.importer.executor import RowException, TransformReport, execute_transform
from erp_v2.importer.receipt_detail import safe_detail
from erp_v2.importer.spec import DestinationColumn, build_spec

SECRET = "ROW-VALUE-4711"  # noqa: S105  (a marker for a row value, not a credential)


class _Diag:
    def __init__(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self, name, value)


class _PgError(Exception):
    """Stands in for a psycopg error: sqlstate, diag fields, and a message line that carries a row value."""

    def __init__(self, sqlstate, message, **diag) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = _Diag(sqlstate=sqlstate, **diag)


def _wrapped(orig, cls=sa.exc.DataError):
    return cls("INSERT ...", {"round": SECRET}, orig)


def test_class_22_records_the_class_only() -> None:
    exc = _wrapped(_PgError("22P02", f'invalid input syntax for type integer: "{SECRET}"'))
    detail = safe_detail(exc)
    assert SECRET not in detail
    assert detail == "data exception (SQLSTATE class 22)"


def test_class_22_names_the_column_when_the_server_does() -> None:
    exc = _wrapped(_PgError("22003", f"value {SECRET} out of range", column_name="round"))
    assert safe_detail(exc) == 'data exception (SQLSTATE class 22) column "round"'


def test_class_23_records_the_constraint_never_the_detail() -> None:
    exc = _wrapped(
        _PgError(
            "23514",
            'new row for relation "x" violates check constraint "ck_supplier_invoices_total"',
            constraint_name="ck_supplier_invoices_total",
        ),
        sa.exc.IntegrityError,
    )
    detail = safe_detail(exc)
    assert detail == 'violates constraint "ck_supplier_invoices_total"'
    # the packet parsers that read the reason keep matching
    reason = f"destination rejected row (CheckViolation): {detail}"
    assert re.match(r'^destination rejected row \(CheckViolation\): .*"(ck_supplier_invoices_total)"', reason)


def test_class_23_falls_back_to_the_column_then_the_class() -> None:
    not_null = _wrapped(_PgError("23502", f"null value {SECRET}", column_name="status"), sa.exc.IntegrityError)
    assert safe_detail(not_null) == 'violates column "status"'
    bare = _wrapped(_PgError("23505", f"duplicate key {SECRET}"), sa.exc.IntegrityError)
    assert safe_detail(bare) == "integrity violation (SQLSTATE class 23)"


def test_an_unsafe_diag_identifier_is_never_echoed() -> None:
    exc = _wrapped(_PgError("23505", "x", constraint_name=f'uq "{SECRET}"; --'), sa.exc.IntegrityError)
    assert SECRET not in safe_detail(exc)


def test_other_states_and_messages_without_a_state_are_withheld() -> None:
    assert safe_detail(_wrapped(_PgError("42P01", f"relation {SECRET} missing"), sa.exc.ProgrammingError)) == (
        "SQLSTATE class 42"
    )
    plain = RuntimeError(f"owner refused {SECRET}")
    assert SECRET not in safe_detail(plain)
    assert safe_detail(plain) == "no SQLSTATE; message withheld"


def test_a_machine_code_on_an_owner_refusal_is_kept() -> None:
    class Refusal(Exception):
        code = "period_closed"

    assert safe_detail(Refusal(f"closed for {SECRET}")) == "code period_closed"
    Refusal.code = f"has spaces {SECRET}"
    assert SECRET not in safe_detail(Refusal("x"))


def test_the_psycopg_pgcode_spelling_is_understood() -> None:
    class Old(Exception):
        pgcode = "22P02"

    assert safe_detail(_wrapped(Old(f'"{SECRET}"'))) == "data exception (SQLSTATE class 22)"


def test_sqlite_messages_carry_no_values_and_keep_their_first_line() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE t (n INTEGER CHECK (n > 0)) "))
    try:
        with engine.begin() as c:
            c.execute(sa.text("INSERT INTO t VALUES (-5)"))
    except sa.exc.IntegrityError as exc:
        assert safe_detail(exc).startswith("CHECK constraint failed")


# --- landed rows are not refused rows ----------------------------------------------------------------------------


def test_refused_excludes_landed_with_defect() -> None:
    report = TransformReport(source_table="s", destination_table="d", read=3, written=3)
    report.exceptions.extend(
        [
            RowException("s", "k1", "*", "deferred update rejected", landed=True),
            RowException("s", "k1", "x", "second note on the same landed row", landed=True),
            RowException("s", "k2", "*", "refused"),
        ]
    )
    assert report.landed_with_defect == 1
    assert report.refused == 1


def test_a_lost_deferred_link_is_counted_landed_not_refused() -> None:
    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")

    @sa.event.listens_for(dst, "connect")
    def _fk_on(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    with src.begin() as c:
        c.execute(sa.text("CREATE TABLE node (node_id TEXT, parent_id TEXT)"))
        c.execute(sa.text("INSERT INTO node VALUES ('root', NULL), ('child', 'root'), ('orphan', 'ghost')"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE node_out (id TEXT PRIMARY KEY, parent_id TEXT REFERENCES node_out(id))"))
    spec = build_spec(
        source_table="node",
        destination_table="node_out",
        source_columns=("node_id", "parent_id"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("parent_id", nullable=True, has_default=False),
        ),
        renames={"id": "node_id"},
        deferred=("parent_id",),
    )
    with src.connect() as s_, dst.begin() as d_:
        report = execute_transform(s_, d_, spec)
        landed = sorted(r[0] for r in d_.execute(sa.text("SELECT id FROM node_out")))
    assert landed == ["child", "orphan", "root"]  # the orphan landed, without its parent link
    assert report.written == 3 and report.read == 3
    assert report.landed_with_defect == 1 and report.refused == 0
    (exc,) = report.exceptions
    assert exc.source_key == "orphan" and exc.landed and exc.reason.startswith("deferred update rejected")
    assert not report.complete  # the defect is still an exception: the run is not clean
