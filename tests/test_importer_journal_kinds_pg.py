# ruff: noqa: F811
"""Review M10 on real PostgreSQL: a journal of each of v1's seven types goes through landing and posting.

RECURRING lands STANDARD and REVALUATION lands ADJUSTMENT (both counted by name); INTERCOMPANY and CONSOLIDATION are
refused by name, and so are their lines and ledger lines. Hosted CI only (ERP_TEST_POSTGRES_URL)."""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session
from test_importer_history_cutoff_pg import (  # noqa: F401  (fixtures and the real journal pairings)
    CUTOFF,
    OWNER,
    _bridge_engine,
    _registries,
    engine,
    journal_specs,
    legacy,
    post_legacy,
    run_importer,
)
from test_migration_ledger_pg import world

from erp_v2.importer import journal_kinds

WORDS = ("STANDARD", "ADJUSTMENT", "RECURRING", "REVALUATION", "INTERCOMPANY", "CONSOLIDATION")
EXPECTED_KIND = {
    "STANDARD": "STANDARD",
    "ADJUSTMENT": "ADJUSTMENT",
    "RECURRING": "STANDARD",
    "REVALUATION": "ADJUSTMENT",
}


def test_all_the_v1_journal_words_land_as_ruled_or_are_refused_by_name(engine, legacy) -> None:
    env = world(engine)
    day = CUTOFF + timedelta(days=1)
    ids = {}
    for word in WORDS:
        ids[word] = uuid4()
        post_legacy(engine, env, ids[word], day, [("1000", "10", "0"), ("4000", "0", "10")], number=f"JE-{word}")
        with engine.begin() as c:
            c.execute(
                sa.text("UPDATE gl.journal_entry SET journal_type = :k WHERE journal_entry_id = :j"),
                {"k": word, "j": ids[word]},
            )
    specs = journal_specs(engine)
    receipt, transitions = run_importer(engine, env, specs, CUTOFF)
    by_table = {r.destination_table: r for r in receipt.reports}
    headers = by_table["mod_accounting.journal_entries"]
    names = {str(v): k for k, v in ids.items()}
    refused = {names[e.source_key]: e.reason for e in headers.exceptions}
    seen = {t: (r.read, r.written, sorted({e.reason for e in r.exceptions})) for t, r in by_table.items()}
    # the lines and the ledger lines of a refused journal are refused too (each by its own named reason), never landed
    assert seen["mod_accounting.journal_lines"] == (
        12,
        8,
        ["foreign key parent absent in destination mod_accounting.journal_entries (fk_journal_lines_tenant_journal)"],
    )
    assert seen["mod_accounting.posted_ledger_lines"] == (
        12,
        8,
        ["no journal_number_by_entry lookup entry field 'journal_number' for journal_id value"],
    )
    assert refused == {
        "INTERCOMPANY": "transform_queue:journal_entry_kind_unmapped",
        "CONSOLIDATION": "transform_queue:journal_entry_kind_unmapped",
    }
    assert headers.written == 4
    with Session(engine) as db:
        kinds = dict(
            db.execute(
                sa.text("SELECT number, kind FROM mod_accounting.journal_entries WHERE tenant_id = :t"),
                {"t": env.tenant_id},
            ).all()
        )
    assert kinds == {f"JE-{word}": kind for word, kind in EXPECTED_KIND.items()}
    # posted through the module's own trigger: the four that landed are POSTED, with their lines
    with Session(engine) as db:
        posted = db.execute(
            sa.text("SELECT status, count(*) FROM mod_accounting.journal_entries WHERE tenant_id = :t GROUP BY status"),
            {"t": env.tenant_id},
        ).all()
    assert [tuple(r) for r in posted] == [("POSTED", 4)]
    assert all(not outcome.exceptions for outcome in transitions)
    with engine.connect() as source:
        source.exec_driver_sql("SET search_path TO gl, public")
        _mapping, counts = journal_kinds.basis(source)
    assert counts == {"journal_recurring_as_standard": 1, "journal_revaluation_as_adjustment": 1}
