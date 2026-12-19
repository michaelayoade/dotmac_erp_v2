"""Importer small fixes 7: deleted ticket comments on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL).

Lands v1 ticket comments through the REAL pairing against the migrated destination, so the values are judged by the
real constraints and the real composite foreign key to the ticket:

* a comment deleted in v1 (``is_active`` false) is a named refusal and never lands; a live comment lands with its
  visibility flag (public or internal) and its text;
* every NOT NULL column and every foreign key of ``mod_tkt.ticket_comments`` is accounted for by the pairing (walked
  against the real schema, not a copy of it).

Source setup follows test_importer_fix6_pg.py: a throwaway schema per run, the pairing's source rewritten to it, a
unique tenant per run, a source connection whose search_path carries the schema."""

from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from dotmac_ticketing.models import TenantTicket
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

COMMENTS = "mod_tkt.ticket_comments"
COLUMNS = (
    "comment_id",
    "ticket_id",
    "comment_type",
    "content",
    "action",
    "old_value",
    "new_value",
    "author_id",
    "is_internal",
    "is_active",
    "created_at",
    "updated_at",
)
SOURCE_DDL = (
    "comment_id uuid, ticket_id uuid, comment_type text, content text, action text, old_value text, new_value text, "
    "author_id uuid, is_internal boolean, is_active boolean, created_at timestamptz, updated_at timestamptz"
)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _specs(schema: str):
    pairings = [
        replace(p, source=f"{schema}.ticket_comment")
        for p in ALL_WAVE_PAIRINGS
        if (p.destination, p.source) == (COMMENTS, "public.ticket_comment")
    ]
    assert len(pairings) == 1
    specs, _generated = build_specs(pairings, {f"{schema}.ticket_comment": COLUMNS}, cli._destination_tables())
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return specs


def _seed(engine, tenant: UUID, ticket: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-small-fixes7"))
        db.commit()
        db.add(
            TenantTicket(id=ticket, tenant_id=tenant, number="TKT-1", title="Fault", status="open", priority="medium")
        )
        db.commit()


def test_every_not_null_column_and_foreign_key_of_the_comment_table_is_accounted_for(engine) -> None:
    """Walk the REAL schema: nothing NOT NULL, and no foreign key, is left to a value the importer does not write."""

    (spec,) = _specs("fix7_walk")
    with engine.connect() as c:
        inspector = sa.inspect(c)
        columns = {col["name"]: col for col in inspector.get_columns("ticket_comments", schema="mod_tkt")}
        not_null = {name for name, col in columns.items() if not col["nullable"]}
        assert {"id", "tenant_id", "ticket_id", "body", "is_internal"} <= not_null
        supplied = set(spec.column_map)
        for written in (spec.constants, spec.defaults, spec.run_supplied, spec.computed, spec.lookups):
            supplied |= set(written)
        assert spec.missing_required == ()
        assert not_null <= supplied, sorted(not_null - supplied)
        foreign_keys = inspector.get_foreign_keys("ticket_comments", schema="mod_tkt")
        assert foreign_keys
        for fk in foreign_keys:
            assert all(col in supplied or columns[col]["nullable"] for col in fk["constrained_columns"]), fk["name"]
    # the visibility flag comes from the map that also refuses the deleted comments, never from a second copy
    assert spec.lookups["is_internal"] == ("ticket_comment_basis", "id", "is_internal")
    assert "is_internal" not in spec.column_map


def test_a_comment_deleted_in_v1_is_refused_by_name_and_live_comments_land_on_the_real_schema(engine) -> None:
    tenant, ticket, schema = uuid4(), uuid4(), f"fix7_{uuid4().hex[:12]}"
    _seed(engine, tenant, ticket)
    comments = {"public": uuid4(), "internal": uuid4(), "deleted": uuid4(), "deleted_internal": uuid4()}
    rows = (
        ("public", False, True, "visible text"),
        ("internal", True, True, "staff-only text"),
        ("deleted", False, False, "deleted text"),
        ("deleted_internal", True, False, "deleted staff-only text"),
    )
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        c.exec_driver_sql(f"CREATE TABLE ticket_comment ({SOURCE_DDL})")
        for name, internal, active, text in rows:
            c.execute(
                sa.text(
                    "INSERT INTO ticket_comment VALUES (:i, :t, 'COMMENT', :x, NULL, NULL, NULL, NULL, :n, :a, "
                    "'2026-01-02 09:00+00', NULL)"
                ),
                {"i": comments[name], "t": ticket, "x": text, "n": internal, "a": active},
            )
    (spec,) = _specs(schema)
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            report = execute_transform(
                src, dest, spec, id_maps=maps.for_spec(spec), run_constants={"tenant_id": tenant}
            )
        by_name = {str(v): k for k, v in comments.items()}
        assert {by_name[e.source_key]: e.reason for e in report.exceptions} == {
            "deleted": "transform_queue:comment_deleted_in_v1",
            "deleted_internal": "transform_queue:comment_deleted_in_v1",
        }
        assert (report.source_total, report.written, report.refused) == (4, 2, 2)
        landed = {
            by_name[str(r["id"])]: (r["is_internal"], r["body"])
            for r in dest.execute(
                sa.text("SELECT id, is_internal, body FROM mod_tkt.ticket_comments WHERE tenant_id = :t"),
                {"t": tenant},
            ).mappings()
        }
        # a deleted comment, public or internal, never lands; a live one keeps its visibility flag
        assert landed == {"public": (False, "visible text"), "internal": (True, "staff-only text")}
        assert all("text" not in e.reason for e in report.exceptions)
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
