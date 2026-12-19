# ruff: noqa: S608, F811
"""Review round on real PostgreSQL (c0-pr-claims-orders-review M1, M4): a claim with an amount v2 refuses is refused
whole, and an update the database skips without an error is named walk_incomplete."""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from test_importer_claims_pg import (  # noqa: F401  (the hosted-Postgres fixture and the seeding helpers)
    CLAIMS,
    EVENTS,
    LINES,
    _action,
    _bridge_engine,
    _claim,
    _line,
    _setup,
    _specs,
    engine,
)

from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.transitions import run_transitions


def _land(engine, schema, tenant, specs):
    dest = engine.connect()
    with engine.connect() as src:
        src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        maps = EnrolmentMaps(src, dest)
        reports = {
            name: execute_transform(
                src, dest, specs[name], id_maps=maps.for_spec(specs[name]), run_constants={"tenant_id": tenant}
            )
            for name in (CLAIMS, LINES, EVENTS)
        }
    return dest, reports


def _drop(engine, schema, dest):
    dest.rollback()
    dest.close()
    with engine.begin() as c:
        c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_a_claim_with_a_bad_line_is_refused_whole_and_never_lands_with_a_line_missing(engine) -> None:
    schema = f"claims_{uuid4().hex[:12]}"
    tenant, employee, category = _setup(engine, schema)
    good = _claim(engine, schema, tenant, employee, "G-1", "DRAFT")
    zero_line = _claim(engine, schema, tenant, employee, "B-1", "DRAFT")
    over_line = _claim(engine, schema, tenant, employee, "B-2", "DRAFT")
    zero_total = _claim(engine, schema, tenant, employee, "B-3", "DRAFT")
    with engine.begin() as c:
        c.exec_driver_sql(f"UPDATE {schema}.expense_claim SET total_claimed_amount = 0 WHERE claim_id = '{zero_total}'")
    _line(engine, schema, tenant, good, category, 0, 100)
    _line(engine, schema, tenant, zero_line, category, 0, 100)
    _line(engine, schema, tenant, zero_line, category, 1, 0)  # v2 refuses a line of 0
    _line(engine, schema, tenant, over_line, category, 0, 100, approved=150)  # approved above claimed
    _line(engine, schema, tenant, zero_total, category, 0, 100)
    action = _action(engine, schema, tenant, zero_line, "SUBMIT")
    specs = _specs(schema)
    dest, reports = _land(engine, schema, tenant, specs)
    try:
        names = {
            str(v): k for k, v in {"zero_line": zero_line, "over_line": over_line, "zero_total": zero_total}.items()
        }
        assert {names[e.source_key]: e.reason for e in reports[CLAIMS].exceptions} == {
            "zero_line": "transform_queue:claim_line_amount_outside_limits",
            "over_line": "transform_queue:claim_line_amount_outside_limits",
            "zero_total": "transform_queue:claim_amount_outside_limits",
        }
        assert reports[CLAIMS].written == 1
        # the good claim has its line; the refused claims' lines are named, not refused by the database
        assert reports[LINES].written == 1
        assert {e.reason for e in reports[LINES].exceptions} == {"transform_queue:claim_not_landed"}
        assert reports[LINES].refused == 4
        assert [e.reason for e in reports[EVENTS].exceptions] == ["transform_queue:claim_not_landed"]
        assert str(action)
        lines = dest.execute(sa.text(f"SELECT count(*) FROM {LINES} WHERE tenant_id = :t"), {"t": tenant}).scalar_one()
        claims_n = dest.execute(
            sa.text(f"SELECT count(*) FROM {CLAIMS} WHERE tenant_id = :t"), {"t": tenant}
        ).scalar_one()
        assert (claims_n, lines) == (1, 1)
    finally:
        _drop(engine, schema, dest)


def test_an_update_the_database_skips_without_an_error_is_named_walk_incomplete(engine) -> None:
    schema = f"claims_{uuid4().hex[:12]}"
    tenant, employee, category = _setup(engine, schema)
    cancelled = _claim(engine, schema, tenant, employee, "C-SKIP", "CANCELLED", chg="2026-06-07 12:00+00")
    fine = _claim(engine, schema, tenant, employee, "C-FINE", "CANCELLED", chg="2026-06-07 12:00+00")
    for claim in (cancelled, fine):
        _line(engine, schema, tenant, claim, category, 0, 100)
    specs = _specs(schema)
    dest, _reports = _land(engine, schema, tenant, specs)
    try:
        dest.exec_driver_sql(
            "CREATE FUNCTION pg_temp.skip_one() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "IF OLD.reference = 'C-SKIP' THEN RETURN NULL; END IF; RETURN NEW; END $$"
        )
        dest.exec_driver_sql(
            f"CREATE TRIGGER a_skip_one BEFORE UPDATE ON {CLAIMS} FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_one()"
        )
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            (outcome,) = run_transitions(src, dest, (specs[CLAIMS],))
        assert [(e.source_key, e.reason) for e in outcome.exceptions] == [(str(cancelled), "walk_incomplete")]
        assert outcome.walk_incomplete == 1
        words = dict(
            dest.execute(sa.text(f"SELECT reference, status FROM {CLAIMS} WHERE tenant_id = :t"), {"t": tenant}).all()
        )
        assert words == {"C-SKIP": "draft", "C-FINE": "cancelled"}
    finally:
        _drop(engine, schema, dest)
