"""v1 quotes on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Runs the real mod_sales.quotes / quote_lines specs against the migrated destination: open quotes land and pass
ck_sales_quotes_status, ACCEPTED / CONVERTED / VOID quotes and their lines appear only as named refusals, and no
accepted_* column is ever written."""

from dataclasses import replace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_importer_waves36 import _dest_tables
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import legacy_quotes as lq
from erp_v2.importer.enrolment import _quote_lead, _quote_line_parent, _quote_status_by_legacy
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

CUSTOMER = UUID(int=9)
STATUS_BY_QUOTE = {
    UUID(int=101): "DRAFT",
    UUID(int=102): "SENT",
    UUID(int=103): "VIEWED",
    UUID(int=104): "REJECTED",
    UUID(int=105): "EXPIRED",
    UUID(int=106): "ACCEPTED",
    UUID(int=107): "CONVERTED",
    UUID(int=108): "VOID",
}
LANDED = {
    UUID(int=101): "draft",
    UUID(int=102): "sent",
    UUID(int=103): "sent",
    UUID(int=104): "rejected",
    UUID(int=105): "expired",
}
LEGACY_COLUMNS = {
    "public.quote": (
        "quote_id",
        "organization_id",
        "customer_id",
        "status",
        "currency_code",
        "subtotal",
        "discount_amount",
        "tax_amount",
        "total_amount",
        "valid_until",
        "customer_notes",
        "created_by",
        "sent_at",
        "rejected_at",
        "accepted_at",
        "converted_to_invoice_id",
        "converted_to_so_id",
    ),
    "public.quote_line": (
        "line_id",
        "quote_id",
        "line_number",
        "description",
        "quantity",
        "unit_price",
        "discount_amount",
        "tax_amount",
        "line_total",
    ),
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _land(engine, rows: dict[UUID, tuple[str, UUID]]) -> dict:
    """Land ``rows`` ({quote id: (v1 status, customer id)}) through the real specs; only CUSTOMER has a lead."""

    # Unique tenant per run; the tenant is never deleted. Tenant creation seeds append-only migration-holding rows, so
    # the module database is disposable (as in the other importer PG tests) and cleanup is not a tenant DELETE.
    tenant = uuid4()
    schema = f"legacy_{uuid4().hex[:12]}"
    # The executor reads spec.source_table literally. The pairings declare `public.<name>` (the census convention) and
    # the real CLI (_resolve_sources) rewrites each to the snapshot's actual `<schema>.<name>`; mirror that here.
    pairings = tuple(
        replace(p, source=f"{schema}.{p.source.rpartition('.')[2]}")
        for p in ALL_WAVE_PAIRINGS
        if p.destination in {"mod_sales.quotes", "mod_sales.quote_lines"}
    )
    columns = {f"{schema}.{name.rpartition('.')[2]}": cols for name, cols in LEGACY_COLUMNS.items()}
    specs, _ = build_specs(pairings, columns, _dest_tables())
    by_dest = {s.destination_table: s for s in specs}
    assert all(s.executable for s in specs)
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="legacy-quotes"))
        db.commit()
    with engine.begin() as c:
        pipeline, stage, lead = uuid4(), uuid4(), uuid4()
        c.execute(
            sa.text("INSERT INTO mod_sales.pipelines (id, tenant_id, name) VALUES (:p, :t, 'p')"),
            dict(p=pipeline, t=tenant),
        )
        c.execute(
            sa.text(
                "INSERT INTO mod_sales.pipeline_stages (id, tenant_id, pipeline_id, name, order_index, "
                "default_probability) VALUES (:s, :t, :p, 's', 0, 10)"
            ),
            dict(s=stage, t=tenant, p=pipeline),
        )
        c.execute(
            sa.text(
                "INSERT INTO mod_sales.leads (id, tenant_id, subject_kind, subject_opaque_id, subject_label, "
                "title, pipeline_id, stage_id, status, probability, currency) "
                "VALUES (:l, :t, 'customer', :c, 'Cust', 'Cust', :p, :s, 'new', 10, 'NGN')"
            ),
            dict(l=lead, t=tenant, c=CUSTOMER.hex, p=pipeline, s=stage),
        )
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        # the source customer table the sub-origin check reads; no row is Sub-tagged (dotmac_sub_id NULL)
        c.exec_driver_sql("CREATE TABLE customer (customer_id uuid, dotmac_sub_id text)")
        c.execute(sa.text("INSERT INTO customer VALUES (:c, NULL)"), dict(c=CUSTOMER))
        c.exec_driver_sql(
            "CREATE TABLE quote (quote_id uuid, organization_id uuid, customer_id uuid, status text, "
            "currency_code text, subtotal numeric, discount_amount numeric, tax_amount numeric, "
            "total_amount numeric, valid_until timestamptz, customer_notes text, created_by text, "
            "sent_at timestamptz, rejected_at timestamptz, accepted_at timestamptz, "
            "converted_to_invoice_id uuid, converted_to_so_id uuid)"
        )
        c.exec_driver_sql(
            "CREATE TABLE quote_line (line_id uuid, quote_id uuid, line_number integer, description text, "
            "quantity numeric, unit_price numeric, discount_amount numeric, tax_amount numeric, "
            "line_total numeric)"
        )
        for qid, (status, customer) in rows.items():
            c.execute(
                sa.text(
                    "INSERT INTO quote VALUES (:q,:t,:cu,:s,'NGN',100,0,0,100,NULL,NULL,'user-1',NULL,NULL,"
                    "now(),NULL,NULL)"
                ),
                dict(q=qid, t=tenant, cu=customer, s=status),
            )
            c.execute(
                sa.text("INSERT INTO quote_line VALUES (:l,:q,1,'x',1,100,0,0,100)"),
                dict(l=uuid4(), q=qid),
            )
    # Source and destination are separate connections, as in the real CLI. The source connection reads the snapshot
    # through its search_path (enrolment SQL and the sub-origin customer check use bare names).
    try:
        with engine.connect() as src, engine.begin() as c:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            maps = {
                "quote_status_by_legacy": _quote_status_by_legacy(src, c),
                "quote_line_parent": _quote_line_parent(src, c),
                "quote_lead": _quote_lead(src, c),
                "user_label": {"user-1": {"label": "Legacy User"}},
                "quote_tax_rate": {q.hex: {"tax_rate": 0} for q in rows},
            }
            q_report = execute_transform(src, c, by_dest["mod_sales.quotes"], id_maps=maps)
            l_report = execute_transform(
                src, c, by_dest["mod_sales.quote_lines"], id_maps=maps, run_constants={"tenant_id": tenant}
            )
            landed = {
                r[0]: r[1]
                for r in c.execute(
                    sa.text("SELECT id, status FROM mod_sales.quotes WHERE tenant_id = :t"), dict(t=tenant)
                )
            }
            accepted_written = c.scalar(
                sa.text(
                    "SELECT count(*) FROM mod_sales.quotes WHERE tenant_id = :t AND (accepted_at IS NOT NULL OR "
                    "accepted_by_kind IS NOT NULL OR accepted_event_id IS NOT NULL OR "
                    "accepted_snapshot_sha256 IS NOT NULL OR accepted_handoff IS NOT NULL)"
                ),
                dict(t=tenant),
            )
            line_parents = {
                r[0]
                for r in c.execute(
                    sa.text("SELECT quote_id FROM mod_sales.quote_lines WHERE tenant_id = :t"), dict(t=tenant)
                )
            }
            has_check = c.scalar(sa.text("SELECT count(*) FROM pg_constraint WHERE conname = 'ck_sales_quotes_status'"))
    finally:
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    return dict(
        q_report=q_report,
        l_report=l_report,
        landed=landed,
        accepted_written=accepted_written,
        line_parents=line_parents,
        has_check=has_check,
    )


def test_open_quotes_land_and_closed_are_named_refusals(engine) -> None:
    out = _land(engine, {q: (s, CUSTOMER) for q, s in STATUS_BY_QUOTE.items()})
    q_report, l_report = out["q_report"], out["l_report"]
    landed, accepted_written, line_parents, has_check = (
        out["landed"],
        out["accepted_written"],
        out["line_parents"],
        out["has_check"],
    )
    assert has_check == 1
    assert landed == LANDED  # open quotes landed, lowercase, through ck_sales_quotes_status
    assert accepted_written == 0
    assert line_parents == set(LANDED)
    refused = {q for q in STATUS_BY_QUOTE if q not in LANDED}
    for report in (q_report, l_report):
        rec = lq.reconcile(report)
        assert rec["read"] == 8 and rec["written"] == 5 and rec["named_refusals"] == 3
        assert rec["balanced"] and rec["fully_named"]
    assert {UUID(k) for ks in lq.reconcile(q_report)["keys_by_reason"].values() for k in ks} == refused
    assert not [e for e in q_report.exceptions if not e.reason.startswith("transform_queue:legacy_quote_")]
    assert not [e for e in l_report.exceptions if not e.reason.startswith("transform_queue:legacy_quote_line_of_")]


def test_open_quote_without_lead_fails_and_its_line_ends_as_unnamed_fk_exception(engine) -> None:
    """F1: an open quote that fails on its own row (no lead) is itemised, and so is its line. The line is no longer
    guarded by the preloaded FK check (quote_id is an fk_rewrite column), so it reaches the database and ends as a
    destination ForeignKeyViolation, not a named parent-absent reason. The reconciliation still balances but is
    not fully named."""

    ok, no_lead = UUID(int=201), UUID(int=202)
    out = _land(engine, {ok: ("SENT", CUSTOMER), no_lead: ("SENT", UUID(int=10))})
    assert out["landed"] == {ok: "sent"}
    assert out["line_parents"] == {ok}
    q_rec, l_rec = lq.reconcile(out["q_report"]), lq.reconcile(out["l_report"])
    assert [e.reason for e in out["q_report"].exceptions if e.source_key == str(no_lead)] == [
        "no quote_lead lookup entry field 'lead_id' for id value"
    ]
    line_reasons = [e.reason for e in out["l_report"].exceptions]
    assert len(line_reasons) == 1 and "ForeignKeyViolation" in line_reasons[0]
    for rec in (q_rec, l_rec):
        assert rec["read"] == 2 and rec["written"] == 1 and rec["named_refusals"] == 0
        assert rec["other_exception_rows"] == 1 and rec["balanced"] and not rec["fully_named"]
