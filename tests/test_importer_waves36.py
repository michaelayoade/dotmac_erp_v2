"""Waves 3-6 pairing completeness + pipeline aggregation contract."""

from __future__ import annotations

import os
from decimal import Decimal

import pytest
import sqlalchemy as sa
from disposable_postgres import require_disposable_postgres

from erp_v2.importer.pipeline import run_import
from erp_v2.importer.spec import DestinationColumn, build_spec
from erp_v2.importer.waves36 import (
    ALL_WAVE_PAIRINGS,
    WAVE3_PAIRINGS,
    WAVE4_PAIRINGS,
    WAVE56_PAIRINGS,
)


def test_every_billing_destination_is_command_import() -> None:
    billing = [p for p in WAVE4_PAIRINGS if p.destination.startswith("mod_billing.")]
    assert len(billing) == 35
    assert all(p.source is None for p in billing)


def test_no_destination_paired_to_conflicting_sources() -> None:
    by_dest: dict[str, set[str]] = {}
    for pairing in ALL_WAVE_PAIRINGS:
        if pairing.source:
            by_dest.setdefault(pairing.destination, set()).add(pairing.source)
    # Multi-source destinations are deliberate splits of one concept.
    multi = {d: s for d, s in by_dest.items() if len(s) > 1}
    assert set(multi) <= {
        "mod_customers.customer_accounts",
        "mod_customers.customer_profiles",
        # importer fix 6: v1 milestones and v1 tasks are two sources of one concept (a unit of project work)
        "mod_projects.project_tasks",
    }
    assert multi["mod_projects.project_tasks"] == {"public.milestone", "public.task"}


def test_wave_pairing_counts() -> None:
    assert len(WAVE3_PAIRINGS) == 73
    assert len(WAVE56_PAIRINGS) == 59  # fix 6: the task source and the assignee rows replace one generated pairing
    assert len(ALL_WAVE_PAIRINGS) == len(WAVE3_PAIRINGS) + len(WAVE4_PAIRINGS) + len(WAVE56_PAIRINGS)


def test_pipeline_aggregates_reports_and_heads() -> None:
    src = sa.create_engine("sqlite://")
    dst = sa.create_engine("sqlite://")
    spec = build_spec(
        source_table="account",
        destination_table="accounts",
        source_columns=("account_id", "organization_id", "account_code", "account_name", "account_type"),
        destination_columns=(
            DestinationColumn("id", nullable=False, has_default=False),
            DestinationColumn("tenant_id", nullable=False, has_default=False),
            DestinationColumn("code", nullable=False, has_default=False),
            DestinationColumn("name", nullable=False, has_default=False),
            DestinationColumn("kind", nullable=False, has_default=False),
        ),
    )
    assert spec.executable
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE account (account_id TEXT, organization_id TEXT,"
                " account_code TEXT, account_name TEXT, account_type TEXT)"
            )
        )
        c.execute(sa.text("INSERT INTO account VALUES ('a1','t1','1000','Cash','asset')"))
    with dst.begin() as c:
        c.execute(sa.text("CREATE TABLE accounts (id TEXT, tenant_id TEXT, code TEXT, name TEXT, kind TEXT)"))
    with src.connect() as s, dst.begin() as d:
        receipt = run_import(s, d, (spec,))
        assert receipt.complete
        assert (receipt.read, receipt.written) == (1, 1)
        assert "ac_0004_account_maintenance" in receipt.destination_heads
        assert d.execute(sa.text("SELECT code, kind FROM accounts")).one() == (
            "1000",
            "asset",
        )


# Legacy columns as parsed from dotmac_erp models (2026-11-08 census),
# for the pairings re-ruled in the wave-3/4/5/6 narrowing batch.
RULED_LEGACY = {
    "public.bank_statement_lines": (
        "line_id",
        "statement_id",
        "line_number",
        "transaction_id",
        "transaction_date",
        "value_date",
        "transaction_type",
        "amount",
        "running_balance",
        "description",
        "reference",
        "payee_payer",
        "bank_reference",
        "check_number",
        "bank_category",
        "bank_code",
        "is_matched",
        "matched_at",
        "matched_by",
        "raw_data",
        "notes",
        "categorization_status",
        "suggested_account_id",
        "suggested_rule_id",
        "suggested_confidence",
        "suggested_match_reason",
        "created_at",
    ),
    "public.supplier_invoice": (
        "invoice_id",
        "organization_id",
        "supplier_id",
        "invoice_number",
        "supplier_invoice_number",
        "invoice_type",
        "invoice_date",
        "received_date",
        "due_date",
        "vehicle_id",
        "currency_code",
        "exchange_rate",
        "exchange_rate_type_id",
        "subtotal",
        "tax_amount",
        "total_amount",
        "amount_paid",
        "balance_due",
        "functional_currency_amount",
        "status",
        "ap_control_account_id",
        "journal_entry_id",
        "posting_batch_id",
        "posting_status",
        "three_way_match_status",
        "withholding_tax_amount",
        "withholding_tax_code_id",
        "stamp_duty_amount",
        "stamp_duty_code_id",
        "is_prepayment",
        "prepayment_applied",
        "auto_create_inventory_receipt",
        "inventory_receipt_mode",
        "is_intercompany",
        "intercompany_org_id",
        "created_by_user_id",
        "submitted_by_user_id",
        "submitted_at",
        "approved_by_user_id",
        "approved_at",
        "posted_by_user_id",
        "posted_at",
        "approval_request_id",
        "correlation_id",
        "purpose",
        "comments",
        "created_at",
        "updated_at",
    ),
    "public.supplier_payment": (
        "payment_id",
        "organization_id",
        "supplier_id",
        "payment_batch_id",
        "payment_number",
        "payment_date",
        "payment_method",
        "currency_code",
        "amount",
        "exchange_rate",
        "functional_currency_amount",
        "bank_account_id",
        "reference",
        "status",
        "journal_entry_id",
        "posting_batch_id",
        "bank_reconciliation_id",
        "withholding_tax_amount",
        "withholding_tax_code_id",
        "gross_amount",
        "remittance_advice_sent",
        "remittance_sent_at",
        "created_by_user_id",
        "approved_by_user_id",
        "approved_at",
        "posted_by_user_id",
        "posted_at",
        "approval_request_id",
        "correlation_id",
        "created_at",
        "updated_at",
    ),
    "public.customer_payment": (
        "dotmac_sub_id",  # tagged legacy table (F1): the exclude policy needs the column
        "payment_id",
        "organization_id",
        "customer_id",
        "payment_number",
        "payment_date",
        "payment_method",
        "currency_code",
        "gross_amount",
        "amount",
        "exchange_rate",
        "functional_currency_amount",
        "wht_code_id",
        "wht_amount",
        "wht_certificate_number",
        "bank_account_id",
        "reference",
        "description",
        "status",
        "journal_entry_id",
        "posting_batch_id",
        "bank_reconciliation_id",
        "created_by_user_id",
        "posted_by_user_id",
        "posted_at",
        "correlation_id",
        "erpnext_id",
        "splynx_id",
        "splynx_receipt_number",
        "dotmac_sub_id",
        "dotmac_sub_receipt_number",
        "last_synced_at",
        "created_at",
        "updated_at",
    ),
    "public.expense_claim_action": (
        "action_id",
        "organization_id",
        "claim_id",
        "action_type",
        "status",
        "action_key",
        "created_at",
    ),
    "public.expense_entry": (
        "expense_id",
        "organization_id",
        "expense_number",
        "description",
        "notes",
        "expense_date",
        "expense_account_id",
        "payment_account_id",
        "amount",
        "currency_code",
        "tax_code_id",
        "tax_amount",
        "project_id",
        "ticket_id",
        "task_id",
        "cost_center_id",
        "business_unit_id",
        "payment_method",
        "payee",
        "receipt_reference",
        "status",
        "journal_entry_id",
        "submitted_by",
        "submitted_at",
        "approved_by",
        "approved_at",
        "posted_by",
        "posted_at",
        "created_by",
        "created_at",
        "updated_by",
        "updated_at",
    ),
    "public.request_for_quotation": (
        "rfq_id",
        "rfq_number",
        "title",
        "rfq_date",
        "closing_date",
        "status",
        "procurement_method",
        "requisition_id",
        "plan_item_id",
        "evaluation_criteria",
        "terms_and_conditions",
        "estimated_value",
        "currency_code",
        "created_by_user_id",
    ),
    "public.rfq_invitation": (
        "invitation_id",
        "rfq_id",
        "supplier_id",
        "invited_at",
        "responded",
        "response_date",
    ),
    "public.quotation_response": (
        "response_id",
        "rfq_id",
        "supplier_id",
        "response_number",
        "response_date",
        "total_amount",
        "currency_code",
        "delivery_period_days",
        "validity_days",
        "technical_proposal",
        "notes",
        "status",
        "received_at",
    ),
    "public.quotation_response_line": (
        "line_id",
        "response_id",
        "requisition_line_id",
        "line_number",
        "description",
        "quantity",
        "unit_price",
        "line_amount",
        "delivery_date",
    ),
    "public.bid_evaluation": (
        "evaluation_id",
        "rfq_id",
        "evaluation_date",
        "status",
        "recommended_supplier_id",
        "recommended_response_id",
        "evaluation_report",
        "approval_request_id",
        "evaluated_by_user_id",
        "approved_by_user_id",
        "approved_at",
    ),
    "public.purchase_order_line": (
        "line_id",
        "po_id",
        "line_number",
        "item_id",
        "description",
        "quantity_ordered",
        "quantity_received",
        "quantity_invoiced",
        "unit_price",
        "line_amount",
        "tax_code_id",
        "tax_amount",
        "expense_account_id",
        "asset_account_id",
        "cost_center_id",
        "project_id",
        "segment_id",
        "delivery_date",
        "created_at",
    ),
    "public.goods_receipt": (
        "receipt_id",
        "organization_id",
        "supplier_id",
        "po_id",
        "receipt_number",
        "receipt_date",
        "status",
        "received_by_user_id",
        "warehouse_id",
        "notes",
        "created_at",
    ),
    "public.approval_request": (
        "request_id",
        "organization_id",
        "workflow_id",
        "document_type",
        "document_id",
        "document_reference",
        "document_amount",
        "document_currency_code",
        "requested_by_user_id",
        "requested_at",
        "current_level",
        "status",
        "completed_at",
        "final_approver_user_id",
        "notes",
        "correlation_id",
    ),
    "public.approval_decision": (
        "decision_id",
        "request_id",
        "level",
        "approver_user_id",
        "delegated_from_user_id",
        "action",
        "comments",
        "decided_at",
        "ip_address",
        "mfa_verified",
    ),
    "public.approval_workflow": (
        "workflow_id",
        "organization_id",
        "workflow_code",
        "workflow_name",
        "description",
        "document_type",
        "threshold_amount",
        "threshold_currency_code",
        "approval_levels",
        "is_active",
        "created_at",
        "updated_at",
    ),
    "public.asset": (
        "asset_id",
        "organization_id",
        "asset_number",
        "asset_name",
        "description",
        "category_id",
        "location_id",
        "cost_center_id",
        "custodian_employee_id",
        "project_id",
        "acquisition_date",
        "in_service_date",
        "acquisition_cost",
        "currency_code",
        "functional_currency_cost",
        "source_type",
        "source_document_id",
        "supplier_id",
        "invoice_reference",
        "depreciation_method",
        "useful_life_months",
        "remaining_life_months",
        "residual_value",
        "depreciation_start_date",
        "accumulated_depreciation",
        "net_book_value",
        "revalued_amount",
        "impairment_loss",
        "status",
        "current_depreciation_schedule_id",
        "cash_generating_unit_id",
        "serial_number",
        "barcode",
        "manufacturer",
        "model",
        "warranty_expiry_date",
        "insured_value",
        "insurance_policy_number",
        "disposal_date",
        "disposal_proceeds",
        "disposal_gain_loss",
        "is_component_parent",
        "parent_asset_id",
        "created_by_user_id",
        "created_at",
        "updated_at",
    ),
    "public.asset_assignment": (
        "assignment_id",
        "organization_id",
        "asset_id",
        "employee_id",
        "issued_on",
        "expected_return_date",
        "returned_on",
        "status",
        "condition_on_issue",
        "condition_on_return",
        "notes",
        "transfer_from_assignment_id",
        "created_at",
        "updated_at",
    ),
    "public.asset_disposal": (
        "disposal_id",
        "asset_id",
        "fiscal_period_id",
        "disposal_date",
        "disposal_type",
        "cost_at_disposal",
        "accumulated_depreciation_at_disposal",
        "net_book_value_at_disposal",
        "disposal_proceeds",
        "costs_of_disposal",
        "net_proceeds",
        "gain_loss_on_disposal",
        "buyer_name",
        "buyer_reference",
        "invoice_number",
        "disposal_reason",
        "authorization_reference",
        "trade_in_asset_id",
        "insurance_claim_reference",
        "insurance_proceeds",
        "journal_entry_id",
        "created_by_user_id",
        "approved_by_user_id",
        "approved_at",
        "created_at",
    ),
    "public.asset_lifecycle_event": (
        "event_id",
        "organization_id",
        "asset_id",
        "event_category",
        "event_type",
        "event_at",
        "source_type",
        "source_record_id",
        "actor_user_id",
        "previous_status",
        "new_status",
        "previous_location_id",
        "new_location_id",
        "previous_owner_employee_id",
        "new_owner_employee_id",
        "notes",
        "event_payload",
        "created_at",
        "updated_at",
    ),
    "public.depreciation_run": (
        "run_id",
        "organization_id",
        "fiscal_period_id",
        "run_number",
        "run_description",
        "status",
        "assets_processed",
        "total_depreciation",
        "journal_entry_id",
        "posting_batch_id",
        "calculation_started_at",
        "calculation_completed_at",
        "posted_at",
        "created_by_user_id",
        "posted_by_user_id",
        "created_at",
    ),
    "public.customer": (
        "dotmac_sub_id",  # tagged legacy table (F1): the exclude policy needs the column
        "customer_id",
        "organization_id",
        "customer_code",
        "customer_type",
        "legal_name",
        "trading_name",
        "tax_identification_number",
        "vat_category",
        "registration_number",
        "credit_limit",
        "credit_terms_days",
        "credit_hold",
        "payment_terms_id",
        "currency_code",
        "price_list_id",
        "ar_control_account_id",
        "default_revenue_account_id",
        "default_tax_code_id",
        "sales_rep_user_id",
        "customer_group_id",
        "risk_category",
        "is_related_party",
        "related_party_type",
        "related_party_relationship",
        "is_wht_applicable",
        "default_wht_code_id",
        "wht_exemption_certificate",
        "wht_exemption_expiry",
        "is_vat_exempt",
        "billing_address",
        "shipping_address",
        "primary_contact",
        "bank_details",
        "is_active",
        "erpnext_id",
        "splynx_id",
        "dotmac_sub_id",
        "parent_customer_id",
        "splynx_partner_id",
        "dotmac_sub_reseller_id",
        "dotmac_sub_metrics",
        "created_by_user_id",
        "created_at",
        "updated_by_user_id",
        "updated_at",
    ),
    "public.contract": (
        "contract_id",
        "organization_id",
        "customer_id",
        "contract_number",
        "contract_name",
        "contract_type",
        "start_date",
        "end_date",
        "total_contract_value",
        "currency_code",
        "status",
        "approval_status",
        "is_enforceable",
        "has_commercial_substance",
        "collectability_assessment",
        "modification_history",
        "variable_consideration",
        "significant_financing",
        "financing_rate",
        "noncash_consideration",
        "consideration_payable",
        "terms_and_conditions",
        "created_at",
        "updated_at",
    ),
    "public.quote": (
        "quote_id",
        "organization_id",
        "quote_number",
        "reference",
        "customer_id",
        "contact_name",
        "contact_email",
        "quote_date",
        "valid_until",
        "subtotal",
        "discount_amount",
        "tax_amount",
        "total_amount",
        "currency_code",
        "exchange_rate",
        "payment_terms_id",
        "terms_and_conditions",
        "internal_notes",
        "customer_notes",
        "status",
        "converted_to_invoice_id",
        "converted_to_so_id",
        "converted_at",
        "sent_at",
        "sent_by",
        "viewed_at",
        "accepted_at",
        "rejected_at",
        "rejection_reason",
        "created_by",
        "created_at",
        "updated_by",
        "updated_at",
    ),
    "public.quote_line": (
        "line_id",
        "quote_id",
        "line_number",
        "item_code",
        "description",
        "quantity",
        "unit_of_measure",
        "unit_price",
        "discount_percent",
        "discount_amount",
        "tax_code_id",
        "tax_amount",
        "line_total",
        "revenue_account_id",
        "project_id",
        "cost_center_id",
    ),
    "public.inventory_lot": (
        "lot_id",
        "organization_id",
        "item_id",
        "lot_number",
        "manufacture_date",
        "expiry_date",
        "received_date",
        "supplier_id",
        "supplier_lot_number",
        "purchase_order_id",
        "unit_cost",
        "initial_quantity",
        "allocation_reference",
        "is_active",
        "certificate_of_analysis",
        "created_at",
        "updated_at",
    ),
    "public.inventory_transaction": (
        "transaction_id",
        "organization_id",
        "transaction_type",
        "transaction_date",
        "fiscal_period_id",
        "item_id",
        "warehouse_id",
        "location_id",
        "lot_id",
        "to_warehouse_id",
        "to_location_id",
        "quantity",
        "uom",
        "unit_cost",
        "total_cost",
        "currency_code",
        "cost_variance",
        "quantity_before",
        "quantity_after",
        "source_document_type",
        "source_document_id",
        "source_document_line_id",
        "reference",
        "reason_code",
        "journal_entry_id",
        "created_by_user_id",
        "created_at",
    ),
    "public.project_template": (
        "template_id",
        "organization_id",
        "name",
        "project_type",
        "created_at",
        "updated_at",
    ),
    "public.project_template_task": (
        "template_task_id",
        "template_id",
        "task_name",
        "description",
        "order_index",
        "created_at",
    ),
    "public.project_template_task_dependency": (
        "dependency_id",
        "template_task_id",
        "depends_on_template_task_id",
        "dependency_type",
        "lag_days",
        "created_at",
    ),
    "public.milestone": (
        "milestone_id",
        "organization_id",
        "project_id",
        "milestone_code",
        "milestone_name",
        "description",
        "target_date",
        "actual_date",
        "status",
        "linked_task_id",
        "created_at",
        "updated_at",
    ),
    "public.task": (
        "task_id",
        "organization_id",
        "project_id",
        "parent_task_id",
        "ticket_id",
        "task_code",
        "task_name",
        "description",
        "status",
        "priority",
        "assigned_to_id",
        "start_date",
        "due_date",
        "actual_start_date",
        "actual_end_date",
        "estimated_hours",
        "actual_hours",
        "progress_percent",
        "created_at",
        "updated_at",
        "created_by_id",
        "updated_by_id",
        "erpnext_id",
        "last_synced_at",
    ),
    "public.hr_document": (
        "document_id",
        "organization_id",
        "document_code",
        "title",
        "description",
        "category",
        "version",
        "previous_version_id",
        "file_path",
        "file_name",
        "content_type",
        "file_size_bytes",
        "content_hash",
        "effective_date",
        "expiry_date",
        "requires_acknowledgment",
        "acknowledgment_deadline_days",
        "applies_to_all_employees",
        "applies_to_departments",
        "status",
        "tags",
        "metadata",
        "created_by",
        "created_at",
        "updated_by",
        "updated_at",
    ),
    "public.form_section": (
        "section_id",
        "form_version_id",
        "title",
        "description",
        "sort_order",
    ),
    "public.form_field_option": (
        "option_id",
        "field_id",
        "label",
        "value",
        "sort_order",
        "is_active",
    ),
    "public.form_submission": (
        "submission_id",
        "organization_id",
        "form_version_id",
        "subject_type",
        "subject_id",
        "status",
        "submitted_by_email",
        "submitted_at",
    ),
    "public.workflow_execution": (
        "execution_id",
        "rule_id",
        "entity_type",
        "entity_id",
        "trigger_event",
        "trigger_data",
        "triggered_at",
        "started_at",
        "completed_at",
        "duration_ms",
        "status",
        "result",
        "error_message",
        "error_details",
        "retry_count",
        "max_retries",
        "triggered_by",
    ),
}

_RULED_DESTS = {
    "mod_banking.bank_statement_lines",
    "mod_payables.supplier_invoices",
    "mod_payables.settlement_observations",
    "mod_payments.payment_confirmations",
    "mod_expenses.expense_lifecycle_events",
    "mod_expenses.expense_requests",
    "mod_procurement.sourcing_events",
    "mod_procurement.sourcing_invitations",
    "mod_procurement.bid_submissions",
    "mod_procurement.bid_lines",
    "mod_procurement.bid_evaluations",
    "mod_procurement.purchase_order_lines",
    "mod_procurement.receipt_observations",
    "mod_approvals.approval_requests",
    "mod_approvals.approval_decisions",
    "mod_approvals.approval_policies",
    "mod_assets.assets",
    "mod_assets.asset_assignments",
    "mod_assets.asset_disposals",
    "mod_assets.asset_lifecycle_events",
    "mod_finance.depreciation_runs",
    "mod_customers.customer_profiles",
    "mod_agreements.agreements",
    "mod_sales.quotes",
    "mod_sales.quote_lines",
    "mod_inventory.lots",
    "mod_inventory.stock_movements",
    "mod_projects.project_templates",
    "mod_projects.project_template_tasks",
    "mod_projects.project_template_task_dependencies",
    "mod_projects.project_tasks",
    "mod_documents.documents",
    "mod_forms.form_sections",
    "mod_forms.form_field_options",
    "mod_forms.form_submissions",
    "mod_workflow.workflow_executions",
}


def _dest_tables():
    import importlib

    dest = {}
    for pkg in (
        "dotmac_banking",
        "dotmac_payables",
        "dotmac_payments",
        "dotmac_expenses",
        "dotmac_procurement",
        "dotmac_approvals",
        "dotmac_finance",
        "dotmac_assets",
        "dotmac_customers",
        "dotmac_commercial_agreements",
        "dotmac_sales",
        "dotmac_inventory",
        "dotmac_projects",
        "dotmac_documents",
        "dotmac_forms",
        "dotmac_workflow_runtime",
    ):
        models = importlib.import_module(pkg + ".models")
        for key, table in models.Base.metadata.tables.items():
            dest[key] = table
    return dest


def test_wave36_rulings_narrow_missing_to_named_decisions() -> None:
    from erp_v2.importer.waves36 import build_specs

    pairings = tuple(p for p in ALL_WAVE_PAIRINGS if p.destination in _RULED_DESTS)
    specs, _ = build_specs(pairings, RULED_LEGACY, _dest_tables())
    by_dest = {s.destination_table: s for s in specs}
    assert set(by_dest) == _RULED_DESTS
    # importer fix 6: the milestone source and the task source both land in project_tasks, and both are executable
    assert sorted(s.source_table for s in specs if s.destination_table == "mod_projects.project_tasks") == [
        "public.milestone",
        "public.task",
    ]
    assert all(s.executable for s in specs if s.destination_table == "mod_projects.project_tasks")

    expected_missing = {
        "mod_expenses.expense_lifecycle_events": ("actor_reference",),
        "mod_procurement.bid_evaluations": ("content_sha256",),
        "mod_expenses.expense_requests": ("needed_by",),
        "mod_inventory.stock_movements": ("value_after",),
        "mod_documents.documents": ("sensitivity", "handling_instructions"),
    }
    for dest, spec in by_dest.items():
        assert tuple(sorted(spec.missing_required)) == tuple(sorted(expected_missing.get(dest, ()))), dest

    # Spot-check the mechanisms the rulings rely on.
    assert by_dest["mod_banking.bank_statement_lines"].fk_rewrites == {"direction": "bank_direction_by_type"}
    assert by_dest["mod_payments.payment_confirmations"].constants == {}
    assert by_dest["mod_payments.payment_confirmations"].source_row_refusal.reason == (
        "historical_customer_payment_not_confirmation_evidence"
    )
    assert by_dest["mod_payments.payment_confirmations"].sub_origin.value == "exclude"
    # review R-1 (asset register): every v1 depreciation run is a named refusal, and no map can resurrect one
    runs = by_dest["mod_finance.depreciation_runs"]
    assert (runs.source_row_refusal.reason, runs.source_row_refusal.source_key) == (
        "depreciation_run_not_migrated",
        "run_id",
    )
    assert not runs.executable and not runs.column_map and not runs.fk_rewrites and not runs.lookups
    assert by_dest["mod_approvals.approval_requests"].lookups["policy_code"] == (
        "approval_request_policy",
        "id",
        "policy_code",
    )
    assert by_dest["mod_sales.quote_lines"].computed["gross_amount"] == "mul:quantity:unit_price"
    assert by_dest["mod_approvals.approval_requests"].computed["idempotency_key"] == "source_key"
    assert by_dest["mod_approvals.approval_policies"].computed["document_digest"] == "sha256_row"
    assert by_dest["mod_projects.project_templates"].computed["code"] == "slug:name"
    assert by_dest["mod_forms.form_submissions"].computed["submission_key"] == "source_key"


def test_generated_reclassifications_are_not_row_copies() -> None:
    generated = {p.destination for p in ALL_WAVE_PAIRINGS if p.source is None}
    for dest in (
        "mod_banking.match_allocations",
        "mod_banking.reconciliations",
        "mod_assets.asset_maintenance",
        "mod_finance.depreciation_lines",
        "mod_agreements.agreement_events",
    ):
        assert dest in generated, dest


def test_released_payables_mapping_omits_absent_receipt_proof() -> None:
    from erp_v2.importer.waves36 import build_specs

    pairing = next(p for p in WAVE3_PAIRINGS if p.destination == "mod_payables.supplier_invoices")
    specs, _ = build_specs((pairing,), RULED_LEGACY, _dest_tables())
    spec = specs[0]
    assert pairing.row_hash_columns == ("request_fingerprint",)
    assert "receipt_evidence_fingerprint" not in spec.column_map
    assert "receipt_evidence_fingerprint" not in spec.computed
    assert "receipt_evidence_fingerprint" not in spec.constants
    assert "receipt_evidence_fingerprint" not in spec.defaults
    assert "receipt_evidence_fingerprint" not in spec.missing_required
    assert spec.computed["request_fingerprint"] == "sha256_row"


def test_released_payables_absent_proof_lands_sql_null_with_exact_amounts() -> None:
    from erp_v2.importer.executor import execute_transform
    from erp_v2.importer.spec import destination_columns_from_table

    pairing = next(p for p in WAVE3_PAIRINGS if p.destination == "mod_payables.supplier_invoices")
    columns = destination_columns_from_table(_dest_tables()[pairing.destination])
    assert next(c for c in columns if c.name == "receipt_evidence_fingerprint").nullable
    # Use the released columns and the real pairing's fallback in a minimal
    # source/target fixture, retaining exact source text (no float affinity).
    selected = {"id", "subtotal", "tax_amount", "total_amount", "receipt_evidence_fingerprint", "request_fingerprint"}
    spec = build_spec(
        source_table="supplier_invoice",
        destination_table="supplier_invoices",
        source_columns=("invoice_id", "subtotal", "tax_amount", "total_amount"),
        destination_columns=tuple(c for c in columns if c.name in selected),
        row_hash_columns=pairing.row_hash_columns,
    )
    src, dst = sa.create_engine("sqlite://"), sa.create_engine("sqlite://")
    amounts = {"subtotal": "12345678901234567890.1200", "tax": "0.0000", "total": "12345678901234567890.1200"}
    with src.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE supplier_invoice (invoice_id TEXT, subtotal TEXT, tax_amount TEXT, total_amount TEXT)"
            )
        )
        c.execute(sa.text("INSERT INTO supplier_invoice VALUES ('inv1', :subtotal, :tax, :total)"), amounts)
    with dst.begin() as c:
        c.execute(
            sa.text(
                "CREATE TABLE supplier_invoices (id TEXT, subtotal TEXT, tax_amount TEXT, total_amount TEXT, "
                "receipt_evidence_fingerprint TEXT, request_fingerprint TEXT)"
            )
        )
    with src.connect() as source, dst.begin() as target:
        assert execute_transform(source, target, spec).complete
        row = target.execute(sa.text("SELECT * FROM supplier_invoices")).mappings().one()
        assert row["receipt_evidence_fingerprint"] is None
        assert len(row["request_fingerprint"]) == 64
        assert (row["subtotal"], row["tax_amount"], row["total_amount"]) == (
            amounts["subtotal"],
            amounts["tax"],
            amounts["total"],
        )


def test_hosted_payables_absent_proof_preserves_native_decimal() -> None:
    from erp_v2.importer.executor import execute_transform
    from erp_v2.importer.spec import destination_columns_from_table

    raw_url = os.environ.get("ERP_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("ERP_TEST_POSTGRES_URL is required for hosted PostgreSQL qualification")
    admin_url = sa.make_url(raw_url)
    require_disposable_postgres(admin_url)
    assert admin_url.get_backend_name() == "postgresql"
    assert admin_url.host in {"localhost", "127.0.0.1", "::1"} and not admin_url.query
    assert admin_url.username == "postgres" and admin_url.database == "postgres"
    pairing = next(p for p in WAVE3_PAIRINGS if p.destination == "mod_payables.supplier_invoices")
    columns = destination_columns_from_table(_dest_tables()[pairing.destination])
    selected = {"id", "subtotal", "tax_amount", "total_amount", "receipt_evidence_fingerprint", "request_fingerprint"}
    spec = build_spec(
        source_table="proof_hash_source",
        destination_table="proof_hash_target",
        source_columns=("invoice_id", "subtotal", "tax_amount", "total_amount"),
        destination_columns=tuple(c for c in columns if c.name in selected),
        renames={"id": "invoice_id"},
        row_hash_columns=pairing.row_hash_columns,
    )
    amounts = {
        "subtotal": Decimal("12345678901234567890.1200"),
        "tax": Decimal("0.0000"),
        "total": Decimal("12345678901234567890.1200"),
    }
    engine = sa.create_engine(admin_url, hide_parameters=True)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE proof_hash_source (invoice_id TEXT, subtotal NUMERIC(30,4), "
                    "tax_amount NUMERIC(30,4), total_amount NUMERIC(30,4)) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE proof_hash_target (id TEXT, subtotal NUMERIC(30,4), "
                    "tax_amount NUMERIC(30,4), total_amount NUMERIC(30,4), receipt_evidence_fingerprint TEXT, "
                    "request_fingerprint TEXT) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO proof_hash_source VALUES ('inv1', :subtotal, :tax, :total)"), amounts
            )
            assert execute_transform(connection, connection, spec).complete
            row = connection.execute(sa.text("SELECT * FROM proof_hash_target")).mappings().one()
            assert row["receipt_evidence_fingerprint"] is None
            assert len(row["request_fingerprint"]) == 64
            for field, key in (("subtotal", "subtotal"), ("tax_amount", "tax"), ("total_amount", "total")):
                assert isinstance(row[field], Decimal)
                assert row[field].as_tuple() == amounts[key].as_tuple()
    finally:
        engine.dispose()
