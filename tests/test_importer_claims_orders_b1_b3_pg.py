# ruff: noqa: S608
"""Claims/orders batch, part 1 on real PostgreSQL (hosted fixture; ERP_TEST_POSTGRES_URL): B-3.

A destination trigger's refusal (RAISE EXCEPTION, SQLSTATE P0001) reaches the importer as a ProgrammingError. It is a
named refusal of that row only (good rows of the same batch land); any other ProgrammingError still stops the run."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer.executor import TransformReport, _flush_batch
from erp_v2.importer.receipt_detail import TRIGGER_REFUSAL_REASON
from erp_v2.importer.spec import TransformSpec
from erp_v2.importer.transitions import TransitionOutcome, _update_batch


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _schema(engine) -> str:
    schema = f"b3_{uuid4().hex[:12]}"
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"CREATE TABLE {schema}.docs (id text PRIMARY KEY, status text NOT NULL)")
        c.exec_driver_sql(
            f"""CREATE FUNCTION {schema}.refuse() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF left(NEW.id, 3) = 'bad' THEN RAISE EXCEPTION 'refused by the destination'; END IF;
                RETURN NEW;
            END $$"""
        )
        c.exec_driver_sql(
            f"CREATE TRIGGER t_ins BEFORE INSERT ON {schema}.docs FOR EACH ROW EXECUTE FUNCTION {schema}.refuse()"
        )
        c.exec_driver_sql(
            f"CREATE TRIGGER t_upd BEFORE UPDATE ON {schema}.docs FOR EACH ROW EXECUTE FUNCTION {schema}.refuse()"
        )
    return schema


def _spec(schema: str) -> TransformSpec:
    return TransformSpec("public.docs", f"{schema}.docs", {"id": "id"}, (), ())


def test_trigger_refusal_on_insert_is_a_named_refusal_and_good_rows_land(engine) -> None:
    schema = _schema(engine)
    report = TransformReport("public.docs", f"{schema}.docs")
    batch = [(k, {"id": k, "status": "draft"}) for k in ("ok1", "bad1", "ok2", "bad2", "ok3")]
    sql = sa.text(f"INSERT INTO {schema}.docs (id, status) VALUES (:id, :status)")
    with engine.connect() as c:
        _flush_batch(c, sql, batch, _spec(schema), report)
        landed = set(c.execute(sa.text(f"SELECT id FROM {schema}.docs")).scalars())
        c.rollback()
    assert landed == {"ok1", "ok2", "ok3"}
    assert report.written == 3
    assert {(e.source_key, e.reason) for e in report.exceptions} == {
        ("bad1", TRIGGER_REFUSAL_REASON),
        ("bad2", TRIGGER_REFUSAL_REASON),
    }
    assert report.refused == 2


def test_another_programming_error_still_stops_the_run(engine) -> None:
    schema = _schema(engine)
    report = TransformReport("public.docs", f"{schema}.docs")
    sql = sa.text(f"INSERT INTO {schema}.docs (id, no_such_column) VALUES (:id, :status)")  # 42703
    with engine.connect() as c, pytest.raises(sa.exc.ProgrammingError):
        _flush_batch(c, sql, [("k", {"id": "k", "status": "draft"})], _spec(schema), report)
    assert not report.exceptions


def test_trigger_refusal_on_a_status_step_is_a_named_refusal(engine) -> None:
    schema = _schema(engine)
    with engine.connect() as c:
        c.execute(sa.text(f"INSERT INTO {schema}.docs VALUES ('ok1','draft'), ('ok2','draft')"))
        # the trigger refuses by id on insert only for 'bad%'; make the update path refuse too by renaming a row
        c.execute(sa.text(f"ALTER TABLE {schema}.docs DISABLE TRIGGER t_ins"))
        c.execute(sa.text(f"INSERT INTO {schema}.docs VALUES ('bad1','draft')"))
        c.execute(sa.text(f"ALTER TABLE {schema}.docs ENABLE TRIGGER t_ins"))
        outcome = TransitionOutcome(f"{schema}.docs")
        sql = sa.text(f"UPDATE {schema}.docs SET status = :target_status WHERE id = :row_id AND status = :from_status")
        rows = [{"row_id": k, "from_status": "draft", "target_status": "submitted"} for k in ("ok1", "bad1", "ok2")]
        moved = _update_batch(c, sql, rows, _spec(schema), outcome, "submitted")
        states = dict(c.execute(sa.text(f"SELECT id, status FROM {schema}.docs")).all())
        c.rollback()
    assert moved == 2
    assert states == {"ok1": "submitted", "ok2": "submitted", "bad1": "draft"}
    assert [(e.source_key, e.column) for e in outcome.exceptions] == [("bad1", "status")]
    assert TRIGGER_REFUSAL_REASON in outcome.exceptions[0].reason


def test_a_status_step_that_is_a_different_programming_error_stops_the_run(engine) -> None:
    schema = _schema(engine)
    sql = sa.text(f"UPDATE {schema}.docs SET nope = :target_status WHERE id = :row_id AND status = :from_status")
    with engine.connect() as c, pytest.raises(sa.exc.ProgrammingError):
        _update_batch(
            c,
            sql,
            [{"row_id": "k", "from_status": "draft", "target_status": "x"}],
            _spec(schema),
            TransitionOutcome(f"{schema}.docs"),
            "x",
        )
