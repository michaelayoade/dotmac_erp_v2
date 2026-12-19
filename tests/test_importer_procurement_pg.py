# ruff: noqa: S608
"""Procurement documents and disposals on real PostgreSQL (hosted fixture; ERP_TEST_POSTGRES_URL).

Design c0-status-words B-2, 4, 5, 6: requisitions and RFQs land draft with their lines and invitations (v2's own
triggers refuse them once the parent has left draft), then move to the word v1's status maps to; every purchase order
is refused by name until Starter lets an order name an outside source, and its lines say order_not_landed; a disposal
lands completed only when v1 approved it."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from uuid import uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import cli, draft_first
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

REQ, REQ_LINES = "mod_procurement.purchase_requisitions", "mod_procurement.purchase_requisition_lines"
RFQ, INVITES = "mod_procurement.sourcing_events", "mod_procurement.sourcing_invitations"
ORDERS, ORDER_LINES = "mod_procurement.purchase_orders", "mod_procurement.purchase_order_lines"
DISPOSALS = "mod_assets.asset_disposals"

SOURCES = {
    "purchase_requisition": (
        "requisition_id uuid, requisition_number text, requisition_date date, requester_id uuid, status text, "
        "urgency text, justification text, total_estimated_amount numeric, currency_code text, "
        "created_by_user_id uuid"
    ),
    "purchase_requisition_line": (
        "line_id uuid, requisition_id uuid, line_number int, description text, quantity numeric, uom text, "
        "estimated_unit_price numeric, estimated_amount numeric"
    ),
    "request_for_quotation": (
        "rfq_id uuid, rfq_number text, title text, rfq_date date, closing_date date, status text, "
        "procurement_method text, evaluation_criteria text, estimated_value numeric, currency_code text, "
        "created_by_user_id uuid"
    ),
    "rfq_invitation": "invitation_id uuid, rfq_id uuid, supplier_id uuid, invited_at timestamptz",
    "purchase_order": (
        "po_id uuid, organization_id uuid, supplier_id uuid, po_number text, po_date date, currency_code text, "
        "subtotal numeric, tax_amount numeric, total_amount numeric, status text, terms_and_conditions text, "
        "created_by_user_id uuid"
    ),
    "purchase_order_line": (
        "line_id uuid, po_id uuid, line_number int, item_id uuid, description text, quantity_ordered numeric, "
        "quantity_received numeric, unit_price numeric, line_amount numeric, tax_amount numeric"
    ),
    "asset_disposal": (
        "disposal_id uuid, asset_id uuid, disposal_date date, disposal_type text, disposal_reason text, "
        "buyer_reference text, authorization_reference text, journal_entry_id uuid, "
        "created_by_user_id uuid, approved_by_user_id uuid, approved_at timestamptz, created_at timestamptz"
    ),
}
RUN = {"created_by_ref": "importer", "invited_by_ref": "importer"}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _setup(engine, schema: str):
    tenant = uuid4()
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-procurement"))
        db.commit()
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        for table, ddl in SOURCES.items():
            c.exec_driver_sql(f"CREATE TABLE {schema}.{table} ({ddl})")
    return tenant


def _specs(schema: str, destinations):
    pairings = [
        replace(p, source=f"{schema}.{p.source.split('.')[1]}")
        for p in ALL_WAVE_PAIRINGS
        if p.destination in destinations and p.source and p.source.split(".")[1] in SOURCES
    ]
    legacy = {f"{schema}.{table}": tuple(part.split()[0] for part in ddl.split(", ")) for table, ddl in SOURCES.items()}
    specs, _generated = build_specs(pairings, legacy, cli._destination_tables())
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return {s.destination_table: s for s in specs}


def _run(engine, schema, tenant, specs, order, walk):
    dest = engine.connect()
    reports = {}
    try:
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = EnrolmentMaps(src, dest)
            for name in order:
                reports[name] = execute_transform(
                    src,
                    dest,
                    specs[name],
                    id_maps=maps.for_spec(specs[name]),
                    run_constants={"tenant_id": tenant, **RUN},
                )
            outcomes = run_transitions(src, dest, tuple(specs[n] for n in walk)) if walk else ()
        return dest, reports, outcomes
    except BaseException:
        dest.rollback()
        dest.close()
        raise


def _drop(engine, schema, dest):
    dest.rollback()
    dest.close()
    with engine.begin() as c:
        c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def test_requisitions_land_draft_with_their_lines_then_move_to_their_words(engine) -> None:
    schema = f"proc_{uuid4().hex[:12]}"
    tenant = _setup(engine, schema)
    ids = {n: uuid4() for n in ("draft", "approved", "cancelled", "converted", "odd", "submitted", "budget")}
    creator = uuid4()
    status = {
        "submitted": "SUBMITTED",
        "budget": "BUDGET_VERIFIED",
        "draft": "DRAFT",
        "approved": "APPROVED",
        "cancelled": "CANCELLED",
        "converted": "CONVERTED",
        "odd": "odd",
    }
    with engine.begin() as c:
        for n, key in ids.items():
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.purchase_requisition VALUES (:i, :n, '2026-02-03', :r, :s, 'NORMAL', NULL, "
                    "100, 'NGN', :r)"
                ),
                {"i": key, "n": f"REQ-{n}", "r": creator, "s": status[n]},
            )
            for line in (1, 2):
                c.execute(
                    sa.text(
                        f"INSERT INTO {schema}.purchase_requisition_line VALUES (:l, :i, :n, 'Pipe', 1, 'ea', 50, 50)"
                    ),
                    {"l": uuid4(), "i": key, "n": line},
                )
    specs = _specs(schema, {REQ, REQ_LINES})
    dest, reports, (outcome,) = _run(engine, schema, tenant, specs, (REQ, REQ_LINES), (REQ,))
    try:
        by_key = {str(v): k for k, v in ids.items()}
        assert {by_key[e.source_key]: e.reason for e in reports[REQ].exceptions} == {
            "converted": "transform_queue:purchase_requisition_status_unmapped",
            "odd": "transform_queue:purchase_requisition_status_unmapped",
            # waiting for approval needs Starter's submit step (review M5)
            "submitted": "transform_queue:requisition_submit_step_unavailable",
            "budget": "transform_queue:requisition_submit_step_unavailable",
        }
        assert reports[REQ_LINES].written == 6  # the lines of the three requisitions that landed
        assert {e.reason for e in reports[REQ_LINES].exceptions} == {"transform_queue:requisition_not_landed"}
        assert reports[REQ_LINES].refused == 8
        # the creator is v1's creator, not the import account (review M8)
        creators = set(
            dest.execute(sa.text(f"SELECT created_by_ref FROM {REQ} WHERE tenant_id = :t"), {"t": tenant}).scalars()
        )
        assert creators == {str(creator)}
        assert outcome.exceptions == []
        states = dict(
            dest.execute(
                sa.text(f"SELECT requisition_number, status FROM {REQ} WHERE tenant_id = :t"), {"t": tenant}
            ).all()
        )
        assert states == {"REQ-draft": "draft", "REQ-approved": "approved", "REQ-cancelled": "cancelled"}
        # a run stopped half way and started again: the status steps are guarded, nothing moves twice
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            (again,) = run_transitions(src, dest, (specs[REQ],))
        assert again.transitioned == {"approved": 0, "cancelled": 0}
        assert again.exceptions == []
    finally:
        _drop(engine, schema, dest)


def test_an_rfq_lands_draft_with_its_invitations_then_publishes(engine) -> None:
    schema = f"proc_{uuid4().hex[:12]}"
    tenant = _setup(engine, schema)
    ids = {n: uuid4() for n in ("pub", "awarded", "odd")}
    rows = {"pub": ("PUBLISHED", "SELECTIVE"), "awarded": ("AWARDED", "OPEN_COMPETITIVE"), "odd": ("PENDING", "DIRECT")}
    with engine.begin() as c:
        for n, key in ids.items():
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.request_for_quotation VALUES (:i, :n, 'Pipes', '2026-02-03', '2026-03-03', "
                    ":s, :m, '[]', 500, 'NGN', :u)"
                ),
                {"i": key, "n": f"RFQ-{n}", "s": rows[n][0], "m": rows[n][1], "u": uuid4()},
            )
            c.execute(
                sa.text(f"INSERT INTO {schema}.rfq_invitation VALUES (:l, :i, :s, '2026-02-04 09:00+00')"),
                {"l": uuid4(), "i": key, "s": uuid4()},
            )
    specs = _specs(schema, {RFQ, INVITES})
    dest, reports, (outcome,) = _run(engine, schema, tenant, specs, (RFQ, INVITES), (RFQ,))
    try:
        by_key = {str(v): k for k, v in ids.items()}
        assert {by_key[e.source_key]: e.reason for e in reports[RFQ].exceptions} == {
            "odd": "transform_queue:sourcing_event_status_unmapped"
        }
        assert reports[INVITES].written == 2
        assert [e.reason for e in reports[INVITES].exceptions] == ["transform_queue:rfq_not_landed"]
        assert outcome.exceptions == []
        landed = {
            r[0]: (r[1], r[2])
            for r in dest.execute(
                sa.text(f"SELECT event_number, status, method FROM {RFQ} WHERE tenant_id = :t"), {"t": tenant}
            )
        }
        assert landed == {"RFQ-pub": ("published", "selective"), "RFQ-awarded": ("awarded", "open_competitive")}
    finally:
        _drop(engine, schema, dest)


def test_every_order_is_refused_by_name_and_its_lines_say_so(engine) -> None:
    schema = f"proc_{uuid4().hex[:12]}"
    tenant = _setup(engine, schema)
    statuses = ("DRAFT", "APPROVED", "CLOSED", "SUPERSEDED", "BIZARRE", "RECEIVED")
    expected = {
        "DRAFT": "order_outside_source_unavailable",
        "APPROVED": "order_outside_source_unavailable",
        "CLOSED": "order_outside_source_unavailable",
        "SUPERSEDED": "order_superseded_no_v2_state",
        "BIZARRE": "order_status_unknown",
        "RECEIVED": "order_receipt_mismatch",  # no goods receipt: the line shows nothing received
    }
    ids = {}
    with engine.begin() as c:
        for n, word in enumerate(statuses):
            key = ids[word] = uuid4()
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.purchase_order "
                    "VALUES (:i, :t, :s, :n, '2026-02-03', 'NGN', 10, 0, 10, :w, NULL, :u)"
                ),
                {"i": key, "t": tenant, "s": uuid4(), "n": f"PO-{n}", "w": word, "u": uuid4()},
            )
            c.execute(
                sa.text(f"INSERT INTO {schema}.purchase_order_line VALUES (:l, :i, 1, NULL, 'Pipe', 5, 0, 2, 10, 0)"),
                {"l": uuid4(), "i": key},
            )
    specs = _specs(schema, {ORDERS, ORDER_LINES})
    dest, reports, _ = _run(engine, schema, tenant, specs, (ORDERS, ORDER_LINES), ())
    try:
        by_key = {str(v): k for k, v in ids.items()}
        assert {by_key[e.source_key]: e.reason for e in reports[ORDERS].exceptions} == {
            word: f"transform_queue:{reason}" for word, reason in expected.items()
        }
        assert (reports[ORDERS].source_total, reports[ORDERS].written, reports[ORDERS].refused) == (6, 0, 6)
        assert reports[ORDER_LINES].written == 0 and reports[ORDER_LINES].refused == 6
        assert "transform_queue:order_not_landed" in {e.reason for e in reports[ORDER_LINES].exceptions}
        assert dest.execute(sa.text(f"SELECT count(*) FROM {ORDERS} WHERE tenant_id = :t"), {"t": tenant}).scalar() == 0
        assert draft_first.ORDERS.landed_map == "order_landed"
    finally:
        _drop(engine, schema, dest)


def test_a_disposal_is_completed_only_when_v1_approved_it(engine) -> None:
    schema = f"proc_{uuid4().hex[:12]}"
    tenant = _setup(engine, schema)
    assets = {n: uuid4() for n in ("a1", "a2", "a3", "a4")}
    with engine.begin() as c:
        for n, key in assets.items():
            c.execute(
                sa.text(
                    "INSERT INTO mod_assets.assets (id, tenant_id, code, name, kind, state, condition) "
                    "VALUES (:i, :t, :c, 'Asset', 'laptop', 'in_service', 'good')"
                ),
                {"i": key, "t": tenant, "c": n},
            )
    disposals = {}

    def add(name, asset, kind, reason, approved):
        key = disposals[name] = uuid4()
        with engine.begin() as c:
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.asset_disposal "
                    "VALUES (:i, :a, '2026-03-04', :k, :r, NULL, NULL, NULL, :u, :b, :m, '2026-02-27 10:00+00')"
                ),
                {
                    "i": key,
                    "a": assets[asset],
                    "k": kind,
                    "r": reason,
                    "u": uuid4(),
                    "b": uuid4() if approved else None,
                    "m": "2026-03-03 10:00+00" if approved else None,
                },
            )

    add("done", "a1", "SCRAPPING", "worn out", True)
    add("requested", "a2", "INSURANCE_CLAIM", "stolen", False)
    add("no_reason", "a3", "SALE", "", False)
    add("dup1", "a4", "SALE", "x", False)
    add("dup2", "a4", "DONATION", "y", False)
    specs = _specs(schema, {DISPOSALS})
    dest, reports, _ = _run(engine, schema, tenant, specs, (DISPOSALS,), ())
    try:
        by_key = {str(v): k for k, v in disposals.items()}
        assert {by_key[e.source_key]: e.reason for e in reports[DISPOSALS].exceptions} == {
            "no_reason": "transform_queue:disposal_reason_missing",
            "dup1": "transform_queue:disposal_open_request_duplicate",
            "dup2": "transform_queue:disposal_open_request_duplicate",
        }
        rows = {
            r[0]: r[1:]
            for r in dest.execute(
                sa.text(
                    f"SELECT d.reason, d.status, d.method, d.disposed_on, d.requested_on FROM {DISPOSALS} d "
                    "WHERE d.tenant_id = :t"
                ),
                {"t": tenant},
            )
        }
        assert rows == {
            "worn out": ("completed", "scrap", date(2026, 3, 4), date(2026, 2, 27)),
            "stolen": ("requested", "insurance", None, date(2026, 2, 27)),
        }
    finally:
        _drop(engine, schema, dest)


def test_a_requisition_update_the_database_skips_is_named_walk_incomplete(engine) -> None:
    schema = f"proc_{uuid4().hex[:12]}"
    tenant = _setup(engine, schema)
    ids = {n: uuid4() for n in ("skip", "fine")}
    with engine.begin() as c:
        for n, key in ids.items():
            c.execute(
                sa.text(
                    f"INSERT INTO {schema}.purchase_requisition VALUES (:i, :n, '2026-02-03', :r, 'APPROVED', "
                    "'NORMAL', NULL, 100, 'NGN', :r)"
                ),
                {"i": key, "n": f"REQ-{n}", "r": uuid4()},
            )
    specs = _specs(schema, {REQ})
    dest, _reports, _ = _run(engine, schema, tenant, specs, (REQ,), ())
    try:
        dest.exec_driver_sql(
            "CREATE FUNCTION pg_temp.skip_one() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            "IF OLD.requisition_number = 'REQ-skip' THEN RETURN NULL; END IF; RETURN NEW; END $$"
        )
        dest.exec_driver_sql(
            f"CREATE TRIGGER a_skip_one BEFORE UPDATE ON {REQ} FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_one()"
        )
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            (outcome,) = run_transitions(src, dest, (specs[REQ],))
        assert [(e.source_key, e.reason) for e in outcome.exceptions] == [(str(ids["skip"]), "walk_incomplete")]
        assert outcome.walk_incomplete == 1
        words = dict(
            dest.execute(
                sa.text(f"SELECT requisition_number, status FROM {REQ} WHERE tenant_id = :t"), {"t": tenant}
            ).all()
        )
        assert words == {"REQ-skip": "draft", "REQ-fine": "approved"}
    finally:
        _drop(engine, schema, dest)
