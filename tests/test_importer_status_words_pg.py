# ruff: noqa: S608
"""Plain lower-case maps on real PostgreSQL (hosted fixture; ERP_TEST_POSTGRES_URL): the word v1 wrote lands as the
lower-case word, and a word the map does not know is refused by name, never copied."""

from __future__ import annotations

from dataclasses import replace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.waves36 import build_specs

SOURCES = {
    "training_program": "id uuid, program_code text, program_name text, status text",
    "fund": "id uuid, fund_code text, fund_name text, fund_type text, status text",
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def test_training_programme_and_fund_words_land_lower_case_and_unknown_words_are_refused(engine) -> None:
    schema = f"words_{uuid4().hex[:12]}"
    tenant = uuid4()
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-words"))
        db.commit()
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        for table, ddl in SOURCES.items():
            c.exec_driver_sql(f"CREATE TABLE {schema}.{table} ({ddl})")
    programmes = {w: uuid4() for w in ("DRAFT", "ARCHIVED", "retired")}
    funds = {w: uuid4() for w in ("ACTIVE", "FROZEN", "SUSPENDED")}
    with engine.begin() as c:
        for word, key in programmes.items():
            c.execute(
                sa.text(f"INSERT INTO {schema}.training_program VALUES (:i, :c, 'Safety', :s)"),
                {"i": key, "c": f"P-{word}", "s": word},
            )
        for word, key in funds.items():
            c.execute(
                sa.text(f"INSERT INTO {schema}.fund VALUES (:i, :c, 'General', 'GENERAL', :s)"),
                {"i": key, "c": f"F-{word}", "s": word},
            )
    pairings = [
        replace(p, source=f"{schema}.{p.source.split('.')[1]}")
        for p in cli._ALL_PAIRINGS
        if p.destination in {"hr_training_programs", "ps_funds"}
    ]
    legacy = {f"{schema}.{t}": tuple(part.split()[0] for part in ddl.split(", ")) for t, ddl in SOURCES.items()}
    specs, _ = build_specs(pairings, legacy, cli._destination_tables())
    dest = engine.connect()
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            reports = {
                s.destination_table: execute_transform(
                    src, dest, s, id_maps=maps.for_spec(s), run_constants={"tenant_id": tenant}
                )
                for s in specs
            }
        assert {e.reason for e in reports["hr_training_programs"].exceptions} == {
            "transform_queue:training_program_status_unmapped"
        }
        assert {e.reason for e in reports["ps_funds"].exceptions} == {"transform_queue:fund_status_unmapped"}
        got = dict(
            dest.execute(
                sa.text("SELECT code, status FROM hr_training_programs WHERE tenant_id = :t"), {"t": tenant}
            ).all()
        )
        assert got == {"P-DRAFT": "draft", "P-ARCHIVED": "archived"}
        got = dict(dest.execute(sa.text("SELECT code, status FROM ps_funds WHERE tenant_id = :t"), {"t": tenant}).all())
        assert got == {"F-ACTIVE": "active", "F-FROZEN": "frozen"}
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
