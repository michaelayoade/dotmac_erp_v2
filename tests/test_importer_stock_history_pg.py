"""Importer fix 7 (stock history) on real PostgreSQL (hosted CI only: ERP_TEST_POSTGRES_URL via the shared fixture).

Lands v1 inventory movements through the REAL pairing against the migrated destination, so every value is judged by the
real constraints (quantity not zero, cost and quantity after not negative, value after not negative) and the real
foreign keys (item, warehouse, lot):

* every NOT NULL column and every foreign key of ``mod_inventory.stock_movements`` is accounted for by the pairing AND
  by the named lines of the mint step (walked against the real schema, not a copy of it);
* a mixed set of histories lands: a clean one (with a lot), a count, a start above zero (one opening line), a history
  that ends wrong (one cutover line) and a history whose v1 on-hand is negative (refused by name, nothing landed);
* every v1 movement id is landed or listed once, the landed quantity per history equals v1's figure, the lot quantity
  agrees, and the value gap to ledger account 1300 is split into named causes with nothing unexplained;
* the stock import posts nothing: the row count of every other table is the same before and after;
* running the mint twice gives the same rows; a second fresh landing gives the same rows.

Source setup follows test_importer_fix6_pg.py: a throwaway schema per run, the pairing's source rewritten to it, a
unique tenant per run, a source connection whose search_path carries the schema. Every id and amount is invented."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from dotmac_inventory.models import Item, Lot, Warehouse
from dotmac_kernel.models import Tenant
from sqlalchemy.orm import Session
from test_posting_bridge_pg import engine as _bridge_engine  # noqa: F401  (hosted-Postgres fixture)

from erp_v2.importer import census, cli, minting, stock_history
from erp_v2.importer.enrolment import EnrolmentMaps
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.landed_vocabulary import check_landed_values
from erp_v2.importer.minting import MintContext
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

MOVEMENTS = "mod_inventory.stock_movements"
D = Decimal

SOURCE_COLUMNS = (
    "transaction_id",
    "organization_id",
    "item_id",
    "warehouse_id",
    "lot_id",
    "transaction_type",
    "transaction_date",
    "created_at",
    "quantity",
    "quantity_before",
    "quantity_after",
    "unit_cost",
    "total_cost",
    "currency_code",
    "journal_entry_id",
    "created_by_user_id",
    "erpnext_id",
    "source_document_type",
)
SOURCE_DDL = {
    "inventory_transaction": (
        "transaction_id uuid, organization_id uuid, item_id uuid, warehouse_id uuid, lot_id uuid, "
        "transaction_type text, transaction_date timestamptz, created_at timestamptz, quantity numeric(20,6), "
        "quantity_before numeric(20,6), quantity_after numeric(20,6), unit_cost numeric(20,6), "
        "total_cost numeric(20,6), currency_code text, journal_entry_id uuid, created_by_user_id uuid, "
        "erpnext_id text, source_document_type text"
    ),
    "sync_entity": "source_system text, source_doctype text, source_name text, target_id uuid",
    "posted_ledger_line": (
        "journal_entry_id uuid, account_code text, debit_amount numeric(20,2), credit_amount numeric(20,2)"
    ),
}


@pytest.fixture(scope="module")
def engine(_bridge_engine):  # noqa: F811
    return _bridge_engine


def _rebuild_command(url: str, tenant: UUID, receipt) -> subprocess.CompletedProcess:
    """The rebuild command in a fresh interpreter (the runtime binding is process-wide), one DSN variable, no other."""

    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "PLATFORM_DATABASE_URL")}
    env["ERP_STOCK_REBUILD_DATABASE_URL"] = url
    return subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "erp_v2.importer.stock_balances_cli",
            "--tenant-id",
            str(tenant),
            "--receipt",
            str(receipt),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _specs(schema: str):
    pairings = [
        replace(p, source=f"{schema}.inventory_transaction")
        for p in ALL_WAVE_PAIRINGS
        if p.destination == MOVEMENTS and p.source == "public.inventory_transaction"
    ]
    assert len(pairings) == 1
    specs, _generated = build_specs(
        pairings, {f"{schema}.inventory_transaction": SOURCE_COLUMNS}, cli._destination_tables()
    )
    assert all(s.executable for s in specs), {s.destination_table: s.missing_required for s in specs}
    return specs


def test_every_not_null_column_and_foreign_key_of_the_movements_is_accounted_for(engine) -> None:
    """Walk the REAL schema: nothing NOT NULL (without a database default), and no foreign key, is left unwritten,
    by the pairing or by the named lines of the mint step."""

    (spec,) = _specs("stock7_walk")
    with engine.connect() as c:
        inspector = sa.inspect(c)
        columns = {col["name"]: col for col in inspector.get_columns("stock_movements", schema="mod_inventory")}
        needed = {name for name, col in columns.items() if not col["nullable"] and col["default"] is None}
        assert {"tenant_id", "item_id", "warehouse_id", "kind", "quantity_delta", "value_after", "source_ref"} <= needed
        supplied = set(spec.column_map)
        for written in (spec.constants, spec.defaults, spec.run_supplied, spec.computed, spec.lookups):
            supplied |= set(written)
        assert spec.missing_required == () and needed <= supplied, sorted(needed - supplied)
        # the named lines write the same table: they must cover every NOT NULL column too
        plan = stock_history.plan_movements(
            [
                stock_history.SourceMovement(
                    "a" * 32,
                    "b" * 32,
                    "c" * 32,
                    None,
                    "RECEIPT",
                    datetime(2026, 1, 1, tzinfo=UTC),
                    datetime(2026, 1, 1, tzinfo=UTC),
                    D(1),
                    D(4),
                    D(5),
                    D(1),
                    D(1),
                    "NGN",
                )
            ]
        )
        (line,) = stock_history.line_rows(plan, tenant="t" * 32, mint_id=lambda ref: "d" * 32, actor=None)
        assert needed <= set(line) | {"cost_variance"} | {"created_at", "updated_at"}, sorted(needed - set(line))
        for fk in inspector.get_foreign_keys("stock_movements", schema="mod_inventory"):
            local = fk["constrained_columns"]
            assert all(col in supplied or columns[col]["nullable"] for col in local), (fk["name"], local)
            assert all(col in line for col in local)
        referred = {
            fk["referred_table"] for fk in inspector.get_foreign_keys("stock_movements", schema="mod_inventory")
        }
        assert {"items", "warehouses", "lots"} <= referred


def _seed_parents(engine, tenant: UUID, items, warehouse: UUID, lot: UUID, lot_item: UUID) -> None:
    with Session(engine) as db:
        db.add(Tenant(id=tenant, slug=f"t{tenant.hex[:24]}", name="importer-fix7"))
        db.flush()
        for n, item in enumerate(items):
            db.add(
                Item(
                    id=item,
                    tenant_id=tenant,
                    sku=f"SKU-{n}",
                    name=f"Item {n}",
                    base_uom="ea",
                    costing_method="weighted_average",
                    currency_code="NGN",
                )
            )
        db.add(Warehouse(id=warehouse, tenant_id=tenant, code="WH-1", name="Main"))
        db.flush()
        db.add(
            Lot(
                id=lot,
                tenant_id=tenant,
                item_id=lot_item,
                code="LOT-1",
                received_at=datetime(2026, 1, 1, tzinfo=UTC),
                unit_cost=D(5),
                status="available",
            )
        )
        db.commit()


def test_mixed_histories_land_with_named_lines_and_reconcile_on_the_real_schema(engine, tmp_path) -> None:
    tenant, schema = uuid4(), f"stock7_{uuid4().hex[:12]}"
    warehouse, lot, journal1, journal2 = (uuid4() for _ in range(4))
    i1, i2, i3, i5, i6, i7, i8 = (uuid4() for _ in range(7))
    _seed_parents(engine, tenant, (i1, i2, i3, i5, i6, i7, i8), warehouse, lot, i1)
    # (name, item, type, quantity, before, after, day, unit, lot, journal, erpnext name)
    rows = {
        "m1": (i1, "RECEIPT", 10, 0, 10, 1, 5, lot, journal1, "SLE-0001"),
        "m2": (i1, "ISSUE", 4, 10, 6, 2, 5, lot, journal2, "SLE-0002"),
        "m3": (i2, "ISSUE", 3, 5, 2, 1, 5, None, None, None),  # v1's own on-hand is -3: refused by name
        "m4": (i3, "RECEIPT", 6, 0, 6, 1, 5, None, None, None),
        "m5": (i3, "ADJUSTMENT", 0, 6, 6, 2, None, None, None, None),  # a count that changes nothing
        "m8": (i5, "RECEIPT", 3, 5, 8, 1, 2, None, None, None),  # starts above zero
        "m9": (i6, "RECEIPT", 10, 0, 10, 1, 5, None, None, None),
        "m10": (i6, "ISSUE", 4, 10, 8, 3, 5, None, None, None),  # ends wrong
        "m11": (i7, "RECEIPT", 10, 0, 10, 1, 5, None, None, None),
        "m12": (i7, "RETURN", 3, 10, 7, 2, 5, None, None, None),  # a supplier return v1 adds back: shows 13, moved to 7
        "m13": (i8, "RECEIPT", 10, 0, 10, 1, 5, None, None, None),
        "m14": (i8, "ISSUE", 3, 10, 7, 2, 5, None, None, None),
        "m15": (i8, "COUNT_ADJUSTMENT", -2, 7, 5, 3, None, None, None, None),  # a v1 count that lands as a change
    }
    ids = {name: uuid4() for name in rows}
    actor = uuid4()
    with engine.begin() as c:
        c.exec_driver_sql(f"CREATE SCHEMA {schema}")
        c.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
        for name, ddl in SOURCE_DDL.items():
            c.exec_driver_sql(f"CREATE TABLE {name} ({ddl})")
        for name, (item, word, qty, before, after, day, unit, lot_id, journal, sle) in rows.items():
            c.execute(
                sa.text(
                    "INSERT INTO inventory_transaction VALUES (:id, :org, :item, :wh, :lot, :word, :at, :at, :q, :b, "
                    ":a, :u, :total, 'NGN', :j, :actor, NULL, 'Stock Entry')"
                ),
                {
                    "id": ids[name],
                    "org": tenant,
                    "item": item,
                    "wh": warehouse,
                    "lot": lot_id,
                    "word": word,
                    "at": datetime(2026, 1, day, tzinfo=UTC),
                    "q": qty,
                    "b": before,
                    "a": after,
                    "u": unit,
                    "total": None if unit is None else unit * qty,
                    "j": journal,
                    "actor": actor if name == "m1" else None,  # a v1 user id lands as text in actor_ref
                },
            )
            if sle is not None:
                c.execute(
                    sa.text("INSERT INTO sync_entity VALUES ('erpnext', 'Stock Ledger Entry', :n, :t)"),
                    {"n": sle, "t": ids[name]},
                )
        c.execute(
            sa.text("INSERT INTO posted_ledger_line VALUES (:j1, '1300', 50, 0), (:j2, '1300', 0, 20)"),
            {"j1": journal1, "j2": journal2},
        )
    specs = _specs(schema)
    dest = engine.connect()
    try:
        cli._set_destination_utc(dest)
        with engine.connect() as src:
            src.exec_driver_sql(f"SET LOCAL search_path TO {schema}, public")
            ctx = MintContext(tenant_id=tenant, actor_id="importer")

            def run() -> tuple[object, object, EnrolmentMaps]:
                maps = EnrolmentMaps(src, dest)
                report = execute_transform(
                    src, dest, specs[0], id_maps=maps.for_spec(specs[0]), run_constants={"tenant_id": tenant}
                )
                return report, minting.mint_stock_history_lines(src, dest, ctx), maps

            before_counts = census.snapshot_counts(dest)
            report, mint, maps = run()
            # --- every movement lands or is listed by id once
            landed = {
                str(r[0])
                for r in dest.execute(
                    sa.text("SELECT id FROM mod_inventory.stock_movements WHERE tenant_id = :t"), {"t": tenant}
                )
            }
            listed = {e.source_key for e in report.exceptions}
            movement_ids = {str(v) for v in ids.values()}
            lines = {
                str(r[0])
                for r in dest.execute(
                    sa.text(
                        "SELECT id FROM mod_inventory.stock_movements "
                        "WHERE tenant_id = :t AND source_ref LIKE 'legacy-stock-line:%'"
                    ),
                    {"t": tenant},
                )
            }
            assert (landed - lines) | listed == movement_ids and not (landed - lines) & listed
            assert {e.source_key: e.reason for e in report.exceptions} == {
                str(ids["m3"]): f"transform_queue:{stock_history.REFUSE_NEGATIVE_ON_HAND}",
                str(ids["m5"]): f"transform_queue:{stock_history.REFUSE_COUNT_NO_CHANGE}",
            }
            assert (mint.created, mint.existing, mint.blockers) == (2, 0, [])
            assert mint.details[stock_history.DETAIL_OPENING] == 1 and mint.details[stock_history.DETAIL_CUTOVER] == 1
            # --- the real constraints held (the inserts above would have failed otherwise); spot-check the words
            landed_rows = {
                str(r["id"]): r
                for r in dest.execute(
                    sa.text(
                        "SELECT id, kind, quantity_delta, value_delta, quantity_after, value_after, source_ref, "
                        "actor_ref, occurred_at AT TIME ZONE 'UTC' AS occurred_at "
                        "FROM mod_inventory.stock_movements WHERE tenant_id = :t"
                    ),
                    {"t": tenant},
                ).mappings()
            }
            assert (
                landed_rows[str(ids["m2"])]["kind"] == "issue" and landed_rows[str(ids["m2"])]["quantity_delta"] == -4
            )
            assert landed_rows[str(ids["m2"])]["value_after"] == 30 and landed_rows[str(ids["m1"])]["actor_ref"] == str(
                actor
            )
            by_ref = {r["source_ref"]: r for r in landed_rows.values()}
            opening = by_ref[f"legacy-stock-line:opening_line:{i5.hex}:{warehouse.hex}"]
            cutover = by_ref[f"legacy-stock-line:cutover_line:{i6.hex}:{warehouse.hex}"]
            assert (opening["kind"], opening["quantity_delta"], opening["value_after"]) == ("adjustment", 5, 10)
            assert (cutover["kind"], cutover["quantity_delta"], cutover["occurred_at"]) == (
                "adjustment",
                -2,
                datetime(2026, 1, 3),
            )
            # --- every landed word is readable by the owning module
            checked = check_landed_values(dest, cli._destination_tables(), tenant.hex)
            assert checked["unavailable"] == [] and checked["unreadable"] == [], checked
            # --- quantity per history and lot equals v1, every id landed or listed once, nothing unexplained
            result = stock_history.reconcile(src, dest, tenant=tenant)
            assert result.findings == () and result.balanced, result.findings
            assert (result.source_movements, result.landed, result.listed) == (13, 11, 2)
            assert dict(result.named_lines) == {"opening_line": 1, "cutover_line": 1}
            assert result.lots_differing == 0 and result.quantity_histories_checked == 6
            assert result.histories_needing_store_count == 2  # i5 (started with 5) and i7 (the supplier return)
            value = result.value
            # movements 106 + 35 (i7) + 25 (i8) = 166 against ledger 30; the count row is its own named cause
            assert value is not None and value.unexplained == 0 and value.gap == 136
            assert (value.counts, value.no_journal) == (-10, 146)
            # --- the ordering names came from v1's sync_entity, so nothing is counted as unnamed
            # (11 of the 13 ERPNext vouchers have no name in sync_entity: counted, never silent)
            assert maps.assumptions()["stock_movement_basis"][stock_history.COUNT_ORDER_WITHOUT_NAME] == 11
            plan = maps.stock_plan()
            assert plan is not None and plan.name_source == "both" and plan.blocking_histories == 1
            assert plan.unsettled_histories == 2
            # --- a count that lands, and a supplier return that lowers stock, on the real constraints
            count_row, return_row = landed_rows[str(ids["m15"])], landed_rows[str(ids["m12"])]
            assert (count_row["kind"], count_row["quantity_delta"], count_row["quantity_after"]) == (
                "adjustment",
                -2,
                5,
            )
            assert (return_row["kind"], return_row["quantity_delta"], return_row["quantity_after"]) == ("issue", -3, 7)
            # --- nothing posted: no ledger line and no journal changed (any other table that changed is in the message)
            after_counts = census.snapshot_counts(dest)
            changed = {k for k in set(before_counts) | set(after_counts) if before_counts.get(k) != after_counts.get(k)}
            assert MOVEMENTS in changed, changed
            assert not {k for k in changed if k.startswith("mod_accounting.") or "ledger" in k or "journal" in k}, (
                changed
            )
            # --- running the mint again changes nothing; a second fresh landing gives the same rows
            again = minting.mint_stock_history_lines(src, dest, ctx)
            assert (again.created, again.existing) == (0, 2)

            def snapshot() -> list[tuple]:
                return [
                    tuple(r)
                    for r in dest.execute(
                        sa.text(
                            "SELECT id, kind, item_id, warehouse_id, lot_id, quantity_delta, unit_cost, value_delta, "
                            "quantity_after, value_after, source_ref, occurred_at, created_at "
                            "FROM mod_inventory.stock_movements WHERE tenant_id = :t ORDER BY id"
                        ),
                        {"t": tenant},
                    )
                ]

            first = snapshot()
            dest.rollback()
            cli._set_destination_utc(dest)
            run()
            assert snapshot() == first and len(first) == 13

            # --- the balances projection is rebuilt by its own command, in its OWN process (review C7): the module
            # imports dotmac_kernel.db, so the command seals the runtime first and the seal is process-wide.
            dest.execute(
                sa.text("UPDATE mod_inventory.items SET is_active = false WHERE id = :i"), {"i": i8}
            )  # an inactive item with stock cannot be rebuilt by the module: it is named, not hidden
            dest.commit()  # a separate process sees only committed rows
            login = f"stockrb_{uuid4().hex[:12]}"
            with engine.begin() as c:
                c.exec_driver_sql(f'CREATE ROLE "{login}" LOGIN NOBYPASSRLS')
                c.exec_driver_sql(f'GRANT app_user TO "{login}"')
            url = engine.url.set(username=login, password=None).render_as_string(hide_password=False)

            def balances_now() -> dict[str, object]:
                return {
                    str(r[0]): r[1]
                    for r in dest.execute(
                        sa.text(
                            "SELECT item_id, quantity_on_hand FROM mod_inventory.stock_balances WHERE tenant_id = :t"
                        ),
                        {"t": tenant},
                    )
                }

            first_run = _rebuild_command(url, tenant, tmp_path / "first.json")
            assert first_run.returncode == 4, first_run.stdout  # incomplete: i8 is inactive with stock
            incomplete = json.loads(first_run.stdout)
            assert (incomplete["pairs"], incomplete["rebuilt"], incomplete["inactive_with_stock"]) == (6, 5, 1)
            assert incomplete["complete"] is False and incomplete["committed"] is False
            dest.rollback()
            assert balances_now() == {}  # nothing is committed unless the rebuild is complete
            dest.execute(sa.text("UPDATE mod_inventory.items SET is_active = true WHERE id = :i"), {"i": i8})
            dest.commit()
            done = _rebuild_command(url, tenant, tmp_path / "second.json")
            assert done.returncode == 0, done.stdout
            assert (
                json.loads(done.stdout)["committed"] is True and (tmp_path / "second.json").stat().st_mode & 0o77 == 0
            )
            dest.rollback()
            assert balances_now() == {str(i1): 6, str(i3): 6, str(i5): 8, str(i6): 6, str(i7): 7, str(i8): 5}
            # a tenant with no movements has no pairs: never "complete", never an empty success (review C5)
            nobody = _rebuild_command(url, uuid4(), tmp_path / "nobody.json")
            assert nobody.returncode == 4 and json.loads(nobody.stdout)["pairs"] == 0
    finally:
        dest.rollback()
        dest.close()
        with engine.begin() as c:
            c.exec_driver_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
