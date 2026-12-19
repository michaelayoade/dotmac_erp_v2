"""Read-only evidence near misses, using historical column names and real SQL."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from erp_v2.importer import status_maps
from erp_v2.importer.cli import _resolve_sources
from erp_v2.importer.executor import execute_transform
from erp_v2.importer.payables_history import (
    SOURCE_JOURNAL_REFERENCE,
    HistoricalEvidenceError,
    HistoricalPayablesVerifier,
)
from erp_v2.importer.snapshot import SnapshotManifest
from erp_v2.importer.transitions import run_transitions
from erp_v2.importer.waves36 import ALL_WAVE_PAIRINGS, build_specs

T, INVOICE, S, J, AP, EXP, PERIOD = (str(UUID(int=n)) for n in range(1, 8))
STAMP = "2025-01-02T10:00:00+00:00"
DAY = "2025-01-02"


def facts():
    source = {
        "organization": [dict(organization_id=T, functional_currency_code="NGN")],
        "supplier": [dict(supplier_id=S, organization_id=T, legal_name="Actual supplier", trading_name=None)],
        "supplier_invoice": [
            dict(
                organization_id=T,
                invoice_id=INVOICE,
                supplier_id=S,
                invoice_number="AP1",
                supplier_invoice_number=None,
                invoice_type="STANDARD",
                status="POSTED",
                posting_status="POSTED",
                invoice_date=DAY,
                received_date=DAY,
                due_date=DAY,
                currency_code="NGN",
                exchange_rate="1",
                subtotal="100.000000",
                tax_amount="0.000000",
                total_amount="100.000000",
                amount_paid="0",
                functional_currency_amount="100",
                ap_control_account_id=AP,
                journal_entry_id=J,
                posted_at=STAMP,
                withholding_tax_amount="0",
                withholding_tax_code_id=None,
                prepayment_applied="0",
                is_prepayment=False,
                stamp_duty_amount="0",
                submitted_by_user_id=None,
                submitted_at=None,
                approved_by_user_id=None,
                approved_at=None,
                approval_request_id=None,
            )
        ],
        "supplier_invoice_line": [
            dict(
                line_id=str(UUID(int=11)),
                invoice_id=INVOICE,
                line_number=1,
                description="Inclusive line",
                quantity="3",
                unit_price="35",
                line_amount="100",
                tax_amount="0",
                tax_code_id=None,
                expense_account_id=EXP,
                cost_center_id=None,
                project_id=None,
                segment_id=None,
                po_line_id=None,
                goods_receipt_line_id=None,
                item_id=None,
            )
        ],
        "payment_allocation": [],
        "journal_entry": [
            dict(
                journal_entry_id=J,
                organization_id=T,
                journal_number="JE1",
                journal_type="STANDARD",
                status="POSTED",
                source_module="AP",
                source_document_type="SUPPLIER_INVOICE",
                source_document_id=INVOICE,
                is_reversal=False,
                reversed_journal_id=None,
                reversal_journal_id=None,
                currency_code="NGN",
                exchange_rate="1",
                entry_date=DAY,
                posting_date=DAY,
                fiscal_period_id=PERIOD,
                description="Original invoice",
                reference=None,
                total_debit="100",
                total_credit="100",
                total_debit_functional="100",
                total_credit_functional="100",
                posted_at=STAMP,
                posted_by_user_id=S,
            )
        ],
        "journal_entry_line": [],
        "posted_ledger_line": [],
    }
    target = {
        "supplier_invoices": [
            dict(
                tenant_id=T,
                id=INVOICE,
                number="AP1",
                supplier_ref=S,
                supplier_name_snapshot="Actual supplier",
                supplier_document_number=None,
                invoice_date=DAY,
                received_date=DAY,
                currency_code="NGN",
                exchange_rate="1",
                subtotal="100",
                tax_amount="0",
                total_amount="100",
                liability_account_ref=AP,
                payment_schedule=[dict(due_date=DAY, amount="100.000000")],
                procurement_ref=None,
                receipt_evidence_fingerprint=None,
                submitted_by=None,
                submitted_at=None,
                approved_by=None,
                approved_at=None,
                approval_reference=None,
                status="APPROVED",
            )
        ],
        "supplier_invoice_lines": [],
        "journal_entries": [],
        "journal_lines": [],
        "posted_ledger_lines": [],
        "journal_line_dimensions": [],
        "posted_ledger_dimensions": [],
    }
    line = source["supplier_invoice_line"][0]
    target["supplier_invoice_lines"] = [
        dict(
            id=line["line_id"],
            tenant_id=T,
            invoice_id=INVOICE,
            line_number=1,
            description=line["description"],
            quantity="3",
            unit_price="35",
            line_amount="100",
            tax_amount="0",
            posting_account_ref=EXP,
            tax_account_ref=None,
            dimension_refs=[],
        )
    ]
    journal = source["journal_entry"][0]
    target["journal_entries"] = [
        dict(
            id=J,
            tenant_id=T,
            number="JE1",
            kind="STANDARD",
            status="POSTED",
            source_owner="legacy-erp",
            source_document_kind="SUPPLIER_INVOICE",
            source_document_id=f"legacy:gl.journal_entry:{J}",
            approval_reference=f"legacy:gl.journal_entry:{J}@{DAY}",
            source_version="candidate",
            source_fingerprint="a" * 64,
            request_fingerprint="b" * 64,
            reverses_journal_id=None,
            reversal_journal_id=None,
            **{
                k: journal[k]
                for k in (
                    "currency_code",
                    "exchange_rate",
                    "entry_date",
                    "posting_date",
                    "fiscal_period_id",
                    "description",
                    "reference",
                    "total_debit",
                    "total_credit",
                    "total_debit_functional",
                    "total_credit_functional",
                    "posted_at",
                )
            },
            posted_by=S,
        )
    ]
    for n, account, debit, credit in ((21, EXP, "100", "0"), (22, AP, "0", "100")):
        lid, pid = str(UUID(int=n)), str(UUID(int=n + 10))
        sl = dict(
            line_id=lid,
            journal_entry_id=J,
            line_number=n - 20,
            account_id=account,
            description=None,
            debit_amount=debit,
            credit_amount=credit,
            debit_amount_functional=debit,
            credit_amount_functional=credit,
            currency_code="NGN",
            exchange_rate="1",
            business_unit_id=None,
            cost_center_id=None,
            project_id=None,
            segment_id=None,
        )
        source["journal_entry_line"].append(sl)
        target["journal_lines"].append(
            dict(
                id=lid,
                tenant_id=T,
                journal_id=J,
                line_number=n - 20,
                account_id=account,
                description=None,
                debit=debit,
                credit=credit,
                debit_functional=debit,
                credit_functional=credit,
            )
        )
        source["posted_ledger_line"].append(
            dict(
                ledger_line_id=pid,
                organization_id=T,
                journal_entry_id=J,
                journal_line_id=lid,
                account_id=account,
                account_code=str(n),
                fiscal_period_id=PERIOD,
                entry_date=DAY,
                posting_date=DAY,
                description=None,
                journal_reference=None,
                debit_amount=debit,
                credit_amount=credit,
                original_currency_code="NGN",
                original_debit_amount=debit,
                original_credit_amount=credit,
                exchange_rate="1",
                source_module="AP",
                source_document_type="SUPPLIER_INVOICE",
                source_document_id=INVOICE,
                posted_by_user_id=S,
                posted_at=STAMP,
                business_unit_id=None,
                cost_center_id=None,
                project_id=None,
                segment_id=None,
            )
        )
        target["posted_ledger_lines"].append(
            dict(
                id=pid,
                tenant_id=T,
                journal_id=J,
                journal_line_id=lid,
                account_id=account,
                account_code=str(n),
                fiscal_period_id=PERIOD,
                journal_number="JE1",
                entry_date=DAY,
                posting_date=DAY,
                description=None,
                debit=debit,
                credit=credit,
                original_debit=debit,
                original_credit=credit,
                currency_code="NGN",
                exchange_rate="1",
                source_owner="legacy-erp",
                source_document_kind="SUPPLIER_INVOICE",
                source_document_id=INVOICE,
                source_version="candidate",
                source_fingerprint="c" * 64,
                posted_by=S,
                posted_at=STAMP,
            )
        )
    for table in ("supplier_invoice", "supplier_invoice_line", "journal_entry", "journal_entry_line"):
        for row in source[table]:
            row["created_at"] = STAMP
    for table in ("supplier_invoices", "supplier_invoice_lines", "journal_entries", "journal_lines"):
        for row in target[table]:
            row["created_at"] = STAMP
    target["supplier_invoices"][0]["request_fingerprint"] = "d" * 64
    return source, target


@pytest.fixture
def db(tmp_path):
    src, dst = facts()
    engines = [sa.create_engine(f"sqlite:///{tmp_path / name}") for name in ("source.db", "destination.db")]
    with engines[0].connect() as source, engines[1].connect() as target:
        target.exec_driver_sql("ATTACH DATABASE ':memory:' AS mod_payables")
        target.exec_driver_sql("ATTACH DATABASE ':memory:' AS mod_accounting")
        tables = {}
        for connection, data in ((source, src), (target, dst)):
            for name, rows in data.items():
                schema = (
                    None
                    if connection is source
                    else "mod_payables"
                    if name.startswith("supplier_")
                    else "mod_accounting"
                )
                sample = (
                    rows[0]
                    if rows
                    else {"invoice_id": INVOICE}
                    if name == "payment_allocation"
                    else dict(
                        id=INVOICE,
                        tenant_id=T,
                        journal_line_id=INVOICE,
                        ledger_line_id=INVOICE,
                        dimension_id=INVOICE,
                        dimension_value_id=INVOICE,
                        dimension_code="",
                        value_code="",
                    )
                )
                table = sa.Table(
                    name,
                    sa.MetaData(),
                    *(
                        sa.Column(
                            k,
                            sa.JSON
                            if isinstance(v, list)
                            else sa.Boolean
                            if isinstance(v, bool)
                            else sa.Integer
                            if isinstance(v, int)
                            else sa.Text,
                        )
                        for k, v in sample.items()
                    ),
                    schema=schema,
                )
                table.create(connection)
                if rows:
                    connection.execute(table.insert(), rows)
                tables[(connection is source, name)] = table
        source.commit()
        target.commit()
        manifest = SnapshotManifest("d" * 64, "source.db", "destination.db", "candidate", (T,))
        verifier = HistoricalPayablesVerifier(source, manifest)
        with Session(bind=target) as session:
            yield source, target, session, verifier, tables
    for engine in engines:
        engine.dispose()


def evidence(db):
    db[0].exec_driver_sql("PRAGMA query_only=1")
    return db[3].evidence(scope=SimpleNamespace(tenant_id=UUID(T)), invoice_id=UUID(INVOICE), destination=db[2])


def test_complete_evidence_preserves_null_and_inclusive_line(db):
    item = evidence(db)
    assert item.total_amount == Decimal("100")
    assert item.supplier_document_number is None
    assert item.approved_by is item.approved_at is item.approval_reference is None
    assert item.fingerprint().startswith("cv1:")
    command = db[3].command(item)
    assert db[3].verify(scope=SimpleNamespace(tenant_id=UUID(T)), command=command, destination=db[2]) == item
    with pytest.raises(HistoricalEvidenceError, match="command_fingerprint"):
        db[3].verify(
            scope=SimpleNamespace(tenant_id=UUID(T)),
            command=replace(command, evidence_fingerprint="cv1:" + "f" * 64),
            destination=db[2],
        )


def test_resolved_journal_producer_references_verify_and_reject_public_namespace(db):
    source, target, session, verifier, tables = db
    # Use the complete accounting evidence fixture, but produce the journal
    # header through the same resolved pairing and lifecycle as the importer.
    # Attached SQLite schemas exercise qualified SQL without a mocked resolver.
    source.exec_driver_sql("ATTACH DATABASE ':memory:' AS gl")
    original = tables[True, "journal_entry"]
    journal = original.to_metadata(sa.MetaData(), schema="gl")
    journal.create(source)
    journal_rows = [dict(row) for row in source.execute(sa.select(original)).mappings()]
    source.execute(journal.insert(), journal_rows)
    original.drop(source)
    source.commit()

    destination = tables[False, "journal_entries"]
    target.execute(destination.delete())
    target.exec_driver_sql("ALTER TABLE mod_accounting.journal_entries ADD COLUMN updated_at TEXT")
    destination.append_column(sa.Column("updated_at", sa.Text))
    # Released accounting requires these per-run provenance values. All other
    # header facts, including UUIDs, exact money text and dates, come from SQL.
    for name in ("source_owner", "source_version"):
        destination.c[name].nullable = False
    pairing = next(p for p in ALL_WAVE_PAIRINGS if p.destination == destination.fullname)
    assert pairing.source == "public.journal_entry"
    # Attached schemas belong to this connection, so reflect that connection.
    resolved, columns, resolution, _schemas = _resolve_sources(source, (pairing,))
    assert resolution["resolved"] == {pairing.source: "gl.journal_entry"}
    assert not resolution["missing"] and not resolution["ambiguous"]
    (spec,), generated = build_specs(resolved, columns, {destination.fullname: destination})
    assert not generated and spec.executable
    cutoff = date(2000, 1, 1)  # B-13: the journal pairing requires a history cutoff; this fixture is dated after it
    report = execute_transform(
        source,
        target,
        spec,
        id_maps={"journal_kind_by_legacy": status_maps.status_map("journal_kind_by_legacy")},
        run_constants={"source_owner": "legacy-erp", "source_version": "candidate"},
        history_cutoff=cutoff,
    )
    assert report.complete and report.read == report.written == 1
    draft = target.execute(sa.select(destination)).mappings().one()
    assert draft["status"] == "DRAFT" and draft["approval_reference"] is None
    (outcome,) = run_transitions(source, target, (spec,), history_cutoff=cutoff)
    assert not outcome.exceptions and outcome.transitioned == {"POSTED": 1}
    assert outcome.stamped_approval_refs == 1
    produced = target.execute(sa.select(destination)).mappings().one()
    assert produced["source_document_id"].startswith("legacy:gl.journal_entry:")
    assert produced["approval_reference"].startswith("legacy:gl.journal_entry:")

    item = evidence(db)
    command = verifier.command(item)
    scope = SimpleNamespace(tenant_id=UUID(T))
    assert verifier.verify(scope=scope, command=command, destination=session) == item
    # Mutate each actual producer output independently; a document failure must
    # not hide a posting-stamp regression or vice versa.
    for column, reason in (
        ("source_document_id", "journal_source_document_id"),
        ("approval_reference", "journal_posting_stamp"),
    ):
        wrong_namespace = produced[column].replace("legacy:gl.", "legacy:public.", 1)
        target.execute(destination.update().values(**{column: wrong_namespace}))
        with pytest.raises(HistoricalEvidenceError, match=reason):
            verifier.verify(scope=scope, command=command, destination=session)
        target.execute(destination.update().values(**{column: produced[column]}))
    assert verifier.verify(scope=scope, command=command, destination=session) == item


@pytest.mark.parametrize(
    "is_source,table,column,value,reason",
    [
        (True, "supplier_invoice", "amount_paid", "1", "source_paid"),
        (True, "supplier_invoice", "invoice_type", "CREDIT_NOTE", "source_type"),
        (True, "supplier_invoice", "status", "APPROVED", "source_status"),
        (True, "supplier_invoice", "withholding_tax_amount", "1", "source_withholding"),
        (True, "supplier_invoice", "is_prepayment", True, "source_prepayment"),
        (True, "supplier_invoice", "is_prepayment", None, "source_prepayment"),
        (True, "supplier_invoice", "total_amount", "100.000001", "source_amount_scale"),
        (True, "supplier_invoice", "subtotal", "100.000001", "source_amount_scale"),
        (True, "supplier_invoice", "due_date", None, "source_due_date"),
        (True, "supplier_invoice", "posted_at", None, "source_posted_at"),
        (True, "journal_entry", "source_document_id", S, "source_journal_invoice"),
        (True, "journal_entry", "source_module", "AR", "source_journal_owner"),
        (True, "journal_entry", "is_reversal", True, "source_journal_reversal"),
        (True, "journal_entry", "is_reversal", None, "source_journal_reversal"),
        (True, "organization", "functional_currency_code", "USD", "unsupported_currency"),
        (False, "supplier_invoices", "supplier_document_number", "FAKE", "header_supplier_document_number"),
        (False, "supplier_invoices", "supplier_name_snapshot", "Other", "header_supplier_name_snapshot"),
        (False, "supplier_invoices", "procurement_ref", "legacy-unverified-order", "unsupported_procurement_evidence"),
        (False, "supplier_invoices", "receipt_evidence_fingerprint", "a" * 64, "unsupported_procurement_evidence"),
        (False, "supplier_invoice_lines", "line_amount", "99", "invoice_line_line_amount"),
        (False, "journal_entries", "source_document_id", INVOICE, "journal_source_document_id"),
        (False, "journal_entries", "approval_reference", "fake", "journal_posting_stamp"),
        (
            False,
            "journal_entries",
            "source_document_id",
            f"legacy:public.journal_entry:{J}",
            "journal_source_document_id",
        ),
        (
            False,
            "journal_entries",
            "approval_reference",
            f"legacy:public.journal_entry:{J}@{DAY}",
            "journal_posting_stamp",
        ),
        (False, "journal_lines", "credit", "99", "journal_line_credit"),
        (False, "posted_ledger_lines", "original_credit", "99", "ledger_original_credit"),
    ],
)
def test_near_misses_fail_closed(db, is_source, table, column, value, reason):
    conn = db[0] if is_source else db[1]
    conn.execute(db[4][is_source, table].update().values(**{column: value}))
    with pytest.raises(HistoricalEvidenceError, match=reason):
        evidence(db)


def test_any_allocation_even_zero_is_excluded(db):
    db[0].execute(db[4][True, "payment_allocation"].insert().values(invoice_id=INVOICE))
    with pytest.raises(HistoricalEvidenceError, match="source_allocations"):
        evidence(db)


def test_extra_line_is_not_hidden(db):
    table = db[4][False, "supplier_invoice_lines"]
    row = dict(db[1].execute(sa.select(table)).mappings().one())
    row["id"] = str(UUID(int=999))
    db[1].execute(table.insert().values(**row))
    with pytest.raises(HistoricalEvidenceError, match="invoice_line_count"):
        evidence(db)


def test_readonly_binding_scope_and_select_only(db):
    with pytest.raises(HistoricalEvidenceError, match="source_not_readonly"):
        db[3].evidence(scope=SimpleNamespace(tenant_id=UUID(T)), invoice_id=UUID(INVOICE), destination=db[2])
    evidence(db)
    with pytest.raises(HistoricalEvidenceError, match="tenant_extent"):
        db[3].evidence(scope=SimpleNamespace(tenant_id=UUID(int=999)), invoice_id=UUID(INVOICE), destination=db[2])
    wrong = HistoricalPayablesVerifier(db[0], replace(db[3].manifest, destination_database="wrong"))
    with pytest.raises(HistoricalEvidenceError, match="destination_database"):
        wrong.evidence(scope=SimpleNamespace(tenant_id=UUID(T)), invoice_id=UUID(INVOICE), destination=db[2])
    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement.lstrip().upper())

    sa.event.listen(db[1], "before_cursor_execute", record)
    try:
        evidence(db)
    finally:
        sa.event.remove(db[1], "before_cursor_execute", record)
    assert statements and all(s.startswith(("SELECT", "PRAGMA")) for s in statements)


def test_dirty_session_cannot_flush_as_part_of_verification(db):
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class Base(DeclarativeBase):
        pass

    class Pending(Base):
        __tablename__ = "must_never_be_written"
        id: Mapped[int] = mapped_column(primary_key=True)

    db[2].add(Pending(id=1))
    with pytest.raises(HistoricalEvidenceError, match="destination_dirty_session"):
        evidence(db)
    assert db[2].new


def test_mutable_owner_status_is_not_part_of_immutable_retry_proof(db):
    original = evidence(db)
    table = db[4][False, "supplier_invoices"]
    db[1].execute(table.update().values(status="VOID"))
    # The owner checks first-admission eligibility after durable replay. It can
    # therefore replay a completed admission despite later settlement/voiding.
    assert evidence(db).fingerprint() == original.fingerprint()


@pytest.mark.parametrize(
    "source_table,column",
    [
        ("supplier_invoice", "organization_id"),
        ("supplier", "organization_id"),
        ("journal_entry", "organization_id"),
        ("posted_ledger_line", "organization_id"),
    ],
)
def test_source_tenant_near_miss(db, source_table, column):
    db[0].execute(db[4][True, source_table].update().values(**{column: str(UUID(int=999))}))
    with pytest.raises(HistoricalEvidenceError, match="tenant"):
        evidence(db)


@pytest.mark.parametrize(
    "table", ["supplier_invoices", "supplier_invoice_lines", "journal_entries", "journal_lines", "posted_ledger_lines"]
)
def test_destination_tenant_near_miss(db, table):
    db[1].execute(db[4][False, table].update().values(tenant_id=str(UUID(int=999))))
    with pytest.raises(HistoricalEvidenceError, match="tenant"):
        evidence(db)


def test_same_command_survives_later_settlement_structures(db):
    original = evidence(db)
    command = db[3].command(original)
    obligation = sa.Table(
        "payment_obligations",
        sa.MetaData(),
        sa.Column("tenant_id", sa.Text),
        sa.Column("invoice_id", sa.Text),
        sa.Column("outstanding_amount", sa.Text),
        schema="mod_payables",
    )
    observation = sa.Table(
        "settlement_observations",
        sa.MetaData(),
        sa.Column("tenant_id", sa.Text),
        sa.Column("invoice_id", sa.Text),
        sa.Column("amount", sa.Text),
        schema="mod_payables",
    )
    obligation.create(db[1])
    observation.create(db[1])
    db[1].execute(obligation.insert().values(tenant_id=T, invoice_id=INVOICE, outstanding_amount="100"))
    db[1].execute(obligation.update().values(outstanding_amount="0"))
    db[1].execute(observation.insert().values(tenant_id=T, invoice_id=INVOICE, amount="100"))
    assert db[3].verify(scope=SimpleNamespace(tenant_id=UUID(T)), command=command, destination=db[2]) == original


def add_dimension(db):
    dimension_id, value_id = str(UUID(int=700)), str(UUID(int=701))
    source, target, _, _, tables = db
    for table_name in ("journal_entry_line", "posted_ledger_line"):
        table = tables[True, table_name]
        source.execute(table.update().where(table.c.account_id == EXP).values(cost_center_id=value_id))
    definitions = sa.Table(
        "accounting_dimensions",
        sa.MetaData(),
        sa.Column("id", sa.Text),
        sa.Column("tenant_id", sa.Text),
        sa.Column("code", sa.Text),
        schema="mod_accounting",
    )
    values = sa.Table(
        "accounting_dimension_values",
        sa.MetaData(),
        sa.Column("id", sa.Text),
        sa.Column("tenant_id", sa.Text),
        sa.Column("dimension_id", sa.Text),
        sa.Column("code", sa.Text),
        schema="mod_accounting",
    )
    definitions.create(target)
    values.create(target)
    target.execute(definitions.insert().values(id=dimension_id, tenant_id=T, code="COST_CENTER"))
    target.execute(values.insert().values(id=value_id, tenant_id=T, dimension_id=dimension_id, code="CC1"))
    for table_name, parent in (
        ("journal_line_dimensions", str(UUID(int=21))),
        ("posted_ledger_dimensions", str(UUID(int=31))),
    ):
        target.execute(
            tables[False, table_name]
            .insert()
            .values(
                id=str(UUID(int=800 if table_name == "journal_line_dimensions" else 801)),
                tenant_id=T,
                journal_line_id=parent,
                ledger_line_id=parent,
                dimension_id=dimension_id,
                dimension_value_id=value_id,
                dimension_code="COST_CENTER",
                value_code="CC1",
            )
        )
    return definitions, values


def test_preserved_accounting_dimension_and_invoice_dimension(db):
    add_dimension(db)
    source_line = db[4][True, "supplier_invoice_line"]
    target_line = db[4][False, "supplier_invoice_lines"]
    value_id = str(UUID(int=701))
    db[0].execute(source_line.update().values(cost_center_id=value_id))
    db[1].execute(target_line.update().values(dimension_refs=[["COST_CENTER", value_id]]))
    assert evidence(db).accounting_evidence_fingerprint.startswith("cv1:")


@pytest.mark.parametrize(
    "table,column,value,reason",
    [
        ("definition", "tenant_id", str(UUID(int=999)), "accounting_dimension_tenant"),
        ("value", "dimension_id", str(UUID(int=999)), "accounting_dimension_duplicate_or_parent"),
        ("ledger", "value_code", "OTHER", "ledger_dimension_snapshot"),
    ],
)
def test_accounting_dimension_near_miss(db, table, column, value, reason):
    definitions, values = add_dimension(db)
    selected = {"definition": definitions, "value": values, "ledger": db[4][False, "posted_ledger_dimensions"]}[table]
    db[1].execute(selected.update().values(**{column: value}))
    with pytest.raises(HistoricalEvidenceError, match=reason):
        evidence(db)


def test_v1_same_command_survives_unrelated_nullable_destination_columns(db):
    original = evidence(db)
    command = db[3].command(original)
    for table in (
        "mod_payables.supplier_invoices",
        "mod_payables.supplier_invoice_lines",
        "mod_accounting.journal_entries",
        "mod_accounting.journal_lines",
        "mod_accounting.posted_ledger_lines",
    ):
        db[1].exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN future_annotation TEXT")
        db[1].exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN future_numeric_annotation FLOAT")
    assert db[3].verify(scope=SimpleNamespace(tenant_id=UUID(T)), command=command, destination=db[2]) == original


def test_consumed_financial_float_metadata_is_still_refused(db, monkeypatch):
    from erp_v2.importer import payables_history as module

    reflect = module._reflect

    def approximate_money(connection, name, schema=None):
        table = reflect(connection, name, schema)
        if connection is db[0] and name == "supplier_invoice":
            table.c.total_amount.type = sa.Float()
        return table

    monkeypatch.setattr(module, "_reflect", approximate_money)
    with pytest.raises(HistoricalEvidenceError, match="unsupported_float_numeric"):
        evidence(db)


# ---- tax account on imported lines: the two-regime rule against the legacy GL as posted ----------------

TAX, PAID, OTHER, CODE = (str(UUID(int=n)) for n in (41, 42, 43, 44))


def taxed(db, mode, *, ref="derived"):
    """Make the posted invoice carry 15 of tax (total 115) and a GL shaped like ``mode``.

    A1 split: Dr expense 100 + Dr TAX 15 (TAX is the deferral pair of the code's PAID account).
    A2 folded: Dr expense 115.  A3 other: Dr expense 100 + Dr OTHER 15 (no tax-account debit).
    The destination ref defaults to the derived one (A1: TAX, else the expense account).
    """

    source, target, _, _, tables = db
    sx = lambda name: tables[True, name]  # noqa: E731
    dx = lambda name: tables[False, name]  # noqa: E731
    source.execute(
        sx("supplier_invoice").update().values(tax_amount="15", total_amount="115", functional_currency_amount="115")
    )
    source.execute(sx("supplier_invoice_line").update().values(tax_amount="15", tax_code_id=CODE))
    target.execute(
        dx("supplier_invoices")
        .update()
        .values(tax_amount="15", total_amount="115", payment_schedule=[dict(due_date=DAY, amount="115.000000")])
    )
    derived = TAX if mode == "A1" else EXP
    target.execute(
        dx("supplier_invoice_lines")
        .update()
        .values(tax_amount="15", tax_account_ref=derived if ref == "derived" else ref)
    )
    for name in ("journal_entry", "journal_entries"):
        connection = source if name == "journal_entry" else target
        table = tables[name == "journal_entry", name]
        connection.execute(
            table.update().values(
                total_debit="115", total_credit="115", total_debit_functional="115", total_credit_functional="115"
            )
        )
    side = {
        "journal_entry_line": dict(
            debit=("debit_amount", "debit_amount_functional"), credit=("credit_amount", "credit_amount_functional")
        ),
        "journal_lines": dict(debit=("debit", "debit_functional"), credit=("credit", "credit_functional")),
        "posted_ledger_line": dict(
            debit=("debit_amount", "original_debit_amount"), credit=("credit_amount", "original_credit_amount")
        ),
        "posted_ledger_lines": dict(debit=("debit", "original_debit"), credit=("credit", "original_credit")),
    }
    for name, columns in side.items():
        is_source = name in ("journal_entry_line", "posted_ledger_line")
        connection, table = (source if is_source else target), tables[is_source, name]
        connection.execute(
            table.update().where(table.c.account_id == AP).values(**dict.fromkeys(columns["credit"], "115"))
        )
        if mode == "A2":
            connection.execute(
                table.update().where(table.c.account_id == EXP).values(**dict.fromkeys(columns["debit"], "115"))
            )
        else:
            row = dict(connection.execute(sa.select(table).where(table.c.account_id == EXP)).mappings().one())
            new_line, new_ledger = str(UUID(int=23)), str(UUID(int=33))
            for key, value in dict(line_id=new_line, id=new_ledger if "ledger" in name else new_line).items():
                if key in row:
                    row[key] = value
            if "ledger_line_id" in row:
                row["ledger_line_id"] = new_ledger
            if "journal_line_id" in row:
                row["journal_line_id"] = new_line
            row["account_id"] = TAX if mode == "A1" else OTHER
            row.update(dict.fromkeys(columns["debit"], "15"))
            if "line_number" in row:
                row["line_number"] = 3
            if "account_code" in row:
                row["account_code"] = "9"
            connection.execute(table.insert(), [row])
    tax_code = sa.Table(
        "tax_code",
        sa.MetaData(),
        *(sa.Column(c, sa.Text) for c in ("tax_code_id", "organization_id", "tax_type", "tax_paid_account_id")),
    )
    account = sa.Table(
        "account", sa.MetaData(), sa.Column("account_id", sa.Text), sa.Column("deferral_pair_account_id", sa.Text)
    )
    tax_code.create(source)
    account.create(source)
    source.execute(
        tax_code.insert(), [dict(tax_code_id=CODE, organization_id=T, tax_type="VAT", tax_paid_account_id=PAID)]
    )
    source.execute(
        account.insert(),
        [dict(account_id=PAID, deferral_pair_account_id=TAX), dict(account_id=TAX, deferral_pair_account_id=None)],
    )
    source.commit()
    target.commit()
    return tax_code, account


@pytest.mark.parametrize("mode", ["A1", "A2"])
def test_recognised_legacy_gl_treatments_admit_with_the_derived_tax_account(db, mode):
    taxed(db, mode)
    item = evidence(db)
    assert item.tax_amount == Decimal("15")
    command = db[3].command(item)
    assert db[3].verify(scope=SimpleNamespace(tenant_id=UUID(T)), command=command, destination=db[2]) == item


@pytest.mark.parametrize(
    "mode,ref",
    [("A1", None), ("A1", EXP), ("A1", PAID), ("A2", None), ("A2", TAX)],
)
def test_destination_tax_account_must_equal_the_derived_account(db, mode, ref):
    taxed(db, mode, ref=ref)
    with pytest.raises(HistoricalEvidenceError, match="invoice_line_tax_account"):
        evidence(db)


def test_legacy_gl_treatment_not_recognised_is_refused_for_finance(db):
    taxed(db, "A3")  # destination carries the folded form, exactly what the importer lands for A3
    with pytest.raises(HistoricalEvidenceError, match="legacy_gl_tax_treatment_unrecognised"):
        evidence(db)


def test_split_tax_debit_not_equal_to_the_tax_is_not_recognised(db):
    taxed(db, "A1", ref=EXP)  # an unrecognised treatment lands the folded form
    ledger = db[4][True, "posted_ledger_line"]
    db[0].execute(
        ledger.update().where(ledger.c.account_id == TAX).values(debit_amount="14", original_debit_amount="14")
    )
    with pytest.raises(HistoricalEvidenceError, match="legacy_gl_tax_treatment_unrecognised"):
        evidence(db)


def test_untaxed_line_with_a_tax_account_is_refused(db):
    db[1].execute(db[4][False, "supplier_invoice_lines"].update().values(tax_account_ref=EXP))
    with pytest.raises(HistoricalEvidenceError, match="invoice_line_tax_account"):
        evidence(db)


def test_missing_tax_code_or_account_row_is_a_named_refusal(db):
    tax_code, account = taxed(db, "A1")
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(account.delete().where(account.c.account_id == TAX))
    with pytest.raises(HistoricalEvidenceError, match="tax_deferral_account_row_missing"):
        evidence(db)
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(tax_code.delete())
    with pytest.raises(HistoricalEvidenceError, match="tax_code_row_missing"):
        evidence(db)


def test_fingerprint_covers_the_tax_facts_and_the_derived_class(db):
    tax_code, _ = taxed(db, "A2")
    before = evidence(db).fingerprint()
    # Same derived ref (folded either way), different source tax-code fact: the proof must differ.
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(tax_code.update().values(tax_type="GST"))
    assert evidence(db).fingerprint() != before


def test_debit_on_another_codes_tax_account_keeps_the_invoice_out_of_a1(db):
    """Global set: the A1 journal also debits a tax account only ANOTHER code owns, offset by less expense."""
    tax_code, account = taxed(db, "A1", ref=EXP)  # an unrecognised treatment lands the folded form
    source = db[0]
    ledger = db[4][True, "posted_ledger_line"]
    row = dict(source.execute(sa.select(ledger).where(ledger.c.account_id == TAX)).mappings().one())
    row.update(ledger_line_id=str(UUID(int=34)), account_id=OTHER, debit_amount="15", original_debit_amount="15")
    source.execute(
        ledger.update().where(ledger.c.account_id == EXP).values(debit_amount="85", original_debit_amount="85")
    )
    source.execute(ledger.insert(), [row])
    source.execute(
        tax_code.insert(),
        [dict(tax_code_id=str(UUID(int=45)), organization_id=T, tax_type="VAT", tax_paid_account_id=OTHER)],
    )
    source.execute(account.insert(), [dict(account_id=OTHER, deferral_pair_account_id=None)])
    with pytest.raises(HistoricalEvidenceError, match="legacy_gl_tax_treatment_unrecognised"):
        evidence(db)


def _add_deferral_journal(db, debit, *, n=60, status="POSTED", land=True, dest_status="POSTED"):
    """A legacy VAT-deferral journal of the invoice: Dr TAX ``debit`` / Cr EXP ``debit`` (copies of source rows).

    ``land`` also writes it to the destination (journal and ledger lines, copies of the invoice journal's rows).
    """

    source, tables = db[0], db[4]
    source.exec_driver_sql("PRAGMA query_only=0")
    header = tables[True, "journal_entry"]
    row = dict(source.execute(sa.select(header)).mappings().first())
    row.update(
        journal_entry_id=str(UUID(int=n)),
        source_module="AP",
        source_document_type="SUPPLIER_INVOICE_VAT_DEFERRAL",
        source_document_id=INVOICE,
        status=status,
    )
    source.execute(header.insert(), [row])
    ledger = tables[True, "posted_ledger_line"]
    base = dict(source.execute(sa.select(ledger).where(ledger.c.account_id == EXP)).mappings().first())
    for offset, account, side in ((1, TAX, "debit_amount"), (2, EXP, "credit_amount")):
        copy = dict(base, journal_entry_id=str(UUID(int=n)), account_id=account)
        copy.update(ledger_line_id=str(UUID(int=n * 10 + offset)), debit_amount="0", credit_amount="0")
        copy.update(original_debit_amount="0", original_credit_amount="0")
        copy[side] = str(debit)
        copy["original_" + side] = str(debit)
        source.execute(ledger.insert(), [copy])
        if land:
            _land_deferral_ledger_line(db, n, offset, account, side, debit)
    source.commit()
    if land:
        _land_deferral_journal(db, row, n, debit, dest_status)


def _land_deferral_journal(db, source_row, n, debit, status):
    target, tables = db[1], db[4]
    source = db[0]
    source.execute(
        tables[True, "journal_entry"]
        .update()
        .where(tables[True, "journal_entry"].c.journal_entry_id == str(UUID(int=n)))
        .values(total_debit=str(debit), total_credit=str(debit))
    )
    dest = tables[False, "journal_entries"]
    base = dict(target.execute(sa.select(dest)).mappings().first())
    base.update(
        id=str(UUID(int=n)),
        status=status,
        total_debit=str(debit),
        total_credit=str(debit),
        source_document_id=f"{SOURCE_JOURNAL_REFERENCE}{UUID(int=n)}",
    )
    target.execute(dest.insert(), [base])
    target.commit()
    source.commit()


def _land_deferral_ledger_line(db, n, offset, account, side, debit):
    target, tables = db[1], db[4]
    dest = tables[False, "posted_ledger_lines"]
    base = dict(target.execute(sa.select(dest).where(dest.c.account_id == EXP)).mappings().first())
    column = "debit" if side == "debit_amount" else "credit"
    base.update(id=str(UUID(int=n * 10 + offset)), journal_id=str(UUID(int=n)), account_id=account)
    base.update(debit="0", credit="0", original_debit="0", original_credit="0")
    base[column] = str(debit)
    base["original_" + column] = str(debit)
    target.execute(dest.insert(), [base])


def test_deferral_journal_equal_to_the_vat_admits_as_a1d(db):
    taxed(db, "A2", ref=TAX)  # legacy folded the VAT; the destination carries the split account
    _add_deferral_journal(db, 15)
    from erp_v2.importer import payables_history as module

    item = evidence(db)
    assert item.tax_amount == Decimal("15")
    command = db[3].command(item)
    assert db[3].verify(scope=SimpleNamespace(tenant_id=UUID(T)), command=command, destination=db[2]) == item
    lines = [
        dict(
            line_id=str(UUID(int=11)),
            line_amount=Decimal(100),
            tax_amount=Decimal(15),
            tax_code_id=CODE,
            expense_account_id=EXP,
        )
    ]
    outcome, _ = module.invoice_tax(db[0], T, J, lines, INVOICE, AP)
    assert outcome.klass == "A1D" and outcome.lines[str(UUID(int=11))].ref == TAX and outcome.deferral_journals == 1


@pytest.mark.parametrize(
    "scenario,flag", [("unequal", "deferral_amount_mismatch"), ("multiple", "deferral_journal_multiple")]
)
def test_unequal_or_multiple_deferral_journals_refuse_with_the_flag(db, scenario, flag):
    taxed(db, "A2")
    _add_deferral_journal(db, 14 if scenario == "unequal" else 5)
    if scenario == "multiple":
        _add_deferral_journal(db, 5, n=61)
    with pytest.raises(HistoricalEvidenceError, match="legacy_gl_tax_treatment_unrecognised") as caught:
        evidence(db)
    assert caught.value.flag == flag


def test_missing_deferral_journal_still_admits_a2_and_a_not_posted_one_is_ignored(db):
    taxed(db, "A2")
    _add_deferral_journal(db, 15, status="DRAFT")
    item = evidence(db)  # ignored: the folded GL is A2
    assert item.tax_amount == Decimal("15")


def test_verifier_classification_reports_a1_expense_elsewhere(db):
    taxed(db, "A1")
    ledger = db[4][True, "posted_ledger_line"]
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(ledger.update().where(ledger.c.account_id == EXP).values(account_id=OTHER))
    # The expense debit moved to another account: still A1 (tax side proved), flagged for the receipt/evidence.
    from erp_v2.importer import payables_history as module

    lines = [
        dict(
            line_id=str(UUID(int=11)),
            line_amount=Decimal(100),
            tax_amount=Decimal(15),
            tax_code_id=CODE,
            expense_account_id=EXP,
        )
    ]
    outcome, _ = module.invoice_tax(db[0], T, J, lines)
    assert outcome.klass == "A1" and outcome.expense_elsewhere


def test_no_deferral_fingerprint_is_pinned(db):
    """Adding the deferral rule must not re-key existing evidence: an invoice without a deferral journal keeps its
    fingerprint byte for byte (the deferral keys are absent from the fingerprinted tax_accounts block)."""
    taxed(db, "A2")
    # Value recorded on origin/main 7f6a194 (before the deferral rule) for this exact scenario.
    assert evidence(db).fingerprint() == "cv1:f95cd3c9ce5bad6fa50e691307381179a4623c34a5a69a72f8a413ac9e79a341"


def test_deferral_journal_ids_enter_the_fingerprint_and_the_destination_must_hold_them_posted(db):
    taxed(db, "A2", ref=TAX)
    _add_deferral_journal(db, 15)
    item = evidence(db)
    from erp_v2.importer import payables_history as module

    lines = [
        dict(
            line_id=str(UUID(int=11)),
            line_amount=Decimal(100),
            tax_amount=Decimal(15),
            tax_code_id=CODE,
            expense_account_id=EXP,
        )
    ]
    outcome, _ = module.invoice_tax(db[0], T, J, lines, INVOICE, AP, Decimal(100), Decimal(115))
    assert outcome.deferral_journal_ids == (str(UUID(int=60)),)
    assert module._deferral_evidence(outcome)["deferral_journal_ids"] == [str(UUID(int=60))]
    assert item.fingerprint() != "cv1:f95cd3c9ce5bad6fa50e691307381179a4623c34a5a69a72f8a413ac9e79a341"


def test_deferral_journal_missing_from_the_destination_refuses(db):
    taxed(db, "A2", ref=TAX)
    _add_deferral_journal(db, 15, land=False)
    with pytest.raises(HistoricalEvidenceError, match="destination_deferral_journal_missing"):
        evidence(db)


def test_deferral_journal_not_posted_in_the_destination_refuses(db):
    taxed(db, "A2", ref=TAX)
    _add_deferral_journal(db, 15, dest_status="DRAFT")
    with pytest.raises(HistoricalEvidenceError, match="destination_deferral_journal_status"):
        evidence(db)


def test_deferral_journal_ledger_that_differs_in_the_destination_refuses(db):
    taxed(db, "A2", ref=TAX)
    _add_deferral_journal(db, 15)
    dest = db[4][False, "posted_ledger_lines"]
    db[1].execute(
        dest.update().where(dest.c.journal_id == str(UUID(int=60)), dest.c.account_id == TAX).values(debit="14")
    )
    db[1].commit()
    with pytest.raises(HistoricalEvidenceError, match="deferral_journal_ledger"):
        evidence(db)


# --- B-13: a journal the history cutoff did not import is proven on the snapshot and asserted absent in v2 ----------


def _cutoff(monkeypatch, day):
    monkeypatch.setattr(HistoricalPayablesVerifier, "history_cutoff", property(lambda self: day))


def _add_opening(db, day="2025-12-31", status="POSTED", owner="erp.opening"):
    """The B-9 opening journal in v2 (a copy of the landed invoice journal row, owned by ``erp.opening``)."""
    target = db[1]
    table = db[4][False, "journal_entries"]
    base = dict(target.execute(sa.select(table)).mappings().first())
    base.update(id=str(UUID(int=777)), source_owner=owner, status=status, posting_date=day)
    target.execute(table.insert(), [base])
    target.commit()


def _empty_destination_journals(db):
    for name in ("journal_entries", "journal_lines", "posted_ledger_lines"):
        table = db[4][False, name]
        db[1].execute(table.delete().where(table.c.id != str(UUID(int=777))))  # keep the opening, if any
    db[1].commit()


def test_a_cutoff_excluded_invoice_journal_is_proven_on_the_snapshot_and_asserted_absent_in_v2(db, monkeypatch):
    _add_opening(db)
    _empty_destination_journals(db)
    with pytest.raises(HistoricalEvidenceError, match="destination_journal_missing"):  # no cutoff: still required
        evidence(db)
    _cutoff(monkeypatch, date(2025, 12, 31))  # the fixture journal and its ledger lines are dated 2025-01-02
    _add_opening(db)
    _empty_destination_journals(db)
    item = evidence(db)
    assert item.total_amount == Decimal("100")
    scope = SimpleNamespace(tenant_id=UUID(T))
    assert db[3].verify(scope=scope, command=db[3].command(item), destination=db[2]) == item
    # the proof enters the fingerprint: the same invoice with the journal imported is NOT the same evidence
    assert item.fingerprint().startswith("cv1:")


def test_a_cutoff_excluded_journal_that_is_present_in_v2_refuses(db, monkeypatch):
    _cutoff(monkeypatch, date(2025, 12, 31))
    _add_opening(db)
    with pytest.raises(HistoricalEvidenceError, match="cutoff_journal_present_in_destination"):
        evidence(db)


def test_a_cutoff_before_the_journal_date_takes_the_ordinary_path(db, monkeypatch):
    _cutoff(monkeypatch, date(2024, 12, 31))
    assert evidence(db).total_amount == Decimal("100")
    _empty_destination_journals(db)
    with pytest.raises(HistoricalEvidenceError, match="destination_journal_missing"):
        evidence(db)


def test_a_cutoff_excluded_journal_whose_ledger_is_on_the_other_side_or_undated_refuses(db, monkeypatch):
    _cutoff(monkeypatch, date(2025, 12, 31))
    _add_opening(db)
    _empty_destination_journals(db)
    ledger = db[4][True, "posted_ledger_line"]
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(ledger.update().values(posting_date="2026-01-01"))
    db[0].commit()
    with pytest.raises(HistoricalEvidenceError, match="journal_straddles_history_cutoff"):
        evidence(db)
    db[0].exec_driver_sql("PRAGMA query_only=0")
    db[0].execute(ledger.update().values(posting_date=None))
    db[0].commit()
    with pytest.raises(HistoricalEvidenceError, match="journal_ledger_line_undated"):
        evidence(db)


@pytest.mark.parametrize(
    "opening", [None, dict(day="2025-12-30"), dict(status="DRAFT"), dict(owner="legacy-erp")], ids=lambda o: str(o)
)
def test_the_cutoff_proof_needs_a_posted_opening_dated_exactly_the_cutoff(db, monkeypatch, opening):
    """A journal absent from v2 is only 'closed' if the opening that carries it is posted as of the cutoff."""
    _cutoff(monkeypatch, date(2025, 12, 31))
    if opening is not None:
        _add_opening(db, **opening)
    _empty_destination_journals(db)
    with pytest.raises(HistoricalEvidenceError, match="cutoff_opening_not_posted"):
        evidence(db)


def test_a_cutoff_excluded_deferral_journal_is_proven_on_the_snapshot_and_asserted_absent(db, monkeypatch):
    taxed(db, "A2", ref=TAX)
    _add_deferral_journal(db, 15, land=False)  # dated 2025-01-02, in the opening, not in v2
    _cutoff(monkeypatch, date(2025, 12, 31))
    _add_opening(db)
    _empty_destination_journals(db)
    assert evidence(db).total_amount == Decimal("115")
    # the same deferral journal present in v2 is refused: it must be absent
    db[0].exec_driver_sql("PRAGMA query_only=0")
    _land_deferral_journal(db, None, 60, 15, "POSTED")
    with pytest.raises(HistoricalEvidenceError, match="cutoff_deferral_journal_present_in_destination"):
        evidence(db)


def test_the_cutoff_is_parsed_from_a_real_manifest_binding_without_any_patching(db):
    from erp_v2.legacy_ap.transform_manifest import TransformManifest, TransformManifestError

    def manifest(**binding):
        return TransformManifest.from_itemised(
            {"binding": {"snapshot_sha256": "a" * 64, **binding}, "landed": {}, "fallback_account": str(UUID(int=5))}
        )

    tm = manifest(history_cutoff="2025-12-31")
    assert tm.history_cutoff == date(2025, 12, 31)
    assert replace(db[3], transform_manifest=tm).history_cutoff == date(2025, 12, 31)
    assert manifest().history_cutoff is None and db[3].history_cutoff is None
    for bad in ("2025-13-45", "yesterday", ""):
        with pytest.raises(TransformManifestError):
            manifest(history_cutoff=bad)
