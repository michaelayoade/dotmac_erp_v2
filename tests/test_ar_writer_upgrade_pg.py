"""Real Alembic opening-writer upgrades in the disposable hosted bridge database.

Billing bi_0022 and bi_0023 explicitly refuse downgrade, so these regressions start
at ERP e2_0038 with installed a17 Billing, rather than recreating Billing bi_0021.
The shared fixture supplies the same isolated hosted-only database as opening PG tests.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from alembic import command
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401

from erp_v2.importer import ar_opening_role as guard
from erp_v2.importer.ar_opening_models import WRITER_ROLE
from erp_v2.migrate import build_config

OLD_HEAD = "e2_0038_billing_carried_bases"
NEW_HEAD = "e2_0039_ar_opening_writer_a17"
PROJECTION = {
    ("table", "mod_billing.posting_consequences", "SELECT"),
    ("table", "mod_billing.posting_consequences", "INSERT"),
}


def _heads(engine):
    with engine.connect() as conn:
        return set(conn.scalars(sa.text("SELECT version_num FROM alembic_version")))


def _privileges(engine):
    with engine.connect() as conn:
        return guard.actual_privileges(conn)


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


@pytest.fixture
def old_erp(engine):
    config = build_config(engine.url.render_as_string(hide_password=False))
    command.downgrade(config, OLD_HEAD)
    try:
        assert OLD_HEAD in _heads(engine)
        assert NEW_HEAD not in _heads(engine)
        assert _privileges(engine) == guard.expected_privileges()
        yield config
    finally:
        # Restore only the fixture writer's original closed grants; each drift test
        # removes its own extra grant before reaching this cleanup.
        with engine.begin() as conn:
            for statement in guard.grant_lines():
                conn.exec_driver_sql(statement)
        command.upgrade(config, "heads")


def test_upgrade_old_erp_head_adds_exactly_projection_select_insert(engine, old_erp):
    before = _privileges(engine)
    assert ("table", "mod_billing.accounting_facts", "INSERT") in before
    assert not before & PROJECTION

    command.upgrade(old_erp, NEW_HEAD)  # e2_0039 itself; later heads (e2_0041) are a separate table-only step

    assert NEW_HEAD in _heads(engine)
    assert OLD_HEAD not in _heads(engine)
    assert _privileges(engine) == before | PROJECTION
    # A repeated upgrade, now through every later head, must not broaden anything further.
    command.upgrade(old_erp, "heads")
    assert _privileges(engine) == before | PROJECTION


@pytest.mark.parametrize("all_inserts", [False, True], ids=["sentinel-revoked", "f9-all-inserts-revoked"])
def test_upgrade_never_regrants_a_closed_writer(engine, old_erp, all_inserts):
    before = _privileges(engine)
    revoked = {
        privilege
        for privilege in before
        if privilege[0] == "table"
        and privilege[2] == "INSERT"
        and (all_inserts or privilege[1] == "mod_billing.accounting_facts")
    }
    with engine.begin() as conn:
        for _, table, _ in sorted(revoked):
            conn.exec_driver_sql(f"REVOKE INSERT ON {table} FROM {WRITER_ROLE}")
    closed = _privileges(engine)
    assert closed == before - revoked

    command.upgrade(old_erp, NEW_HEAD)

    assert NEW_HEAD in _heads(engine)
    assert _privileges(engine) == closed
    assert not closed & PROJECTION


@pytest.mark.parametrize(
    ("table", "privilege"),
    [("mod_billing.documents", "DELETE"), ("mod_billing.posting_consequences", "UPDATE")],
    ids=["unrelated-old-table", "projection-table"],
)
def test_upgrade_refuses_extra_acl_before_widening(engine, old_erp, table, privilege):
    before = _privileges(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"GRANT {privilege} ON {table} TO {WRITER_ROLE}")
    drifted = _privileges(engine)
    assert drifted == before | {("table", table, privilege)}
    try:
        with pytest.raises(guard.WriterRoleRefused, match="writer_privileges_not_exact"):
            command.upgrade(old_erp, "heads")
        assert OLD_HEAD in _heads(engine)
        assert NEW_HEAD not in _heads(engine)
        assert _privileges(engine) == drifted
        assert not drifted & PROJECTION
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f"REVOKE {privilege} ON {table} FROM {WRITER_ROLE}")
