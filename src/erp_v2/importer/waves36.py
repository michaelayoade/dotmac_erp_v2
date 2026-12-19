"""Waves 3-6 pairings: finance core, revenue, inventory/projects, satellites.

Same contract as wave2.py. Two destinations classes deserve emphasis:

- **Billing** is a fact store, not an invoice table set: legacy AR
  enters through its opening-window commands (open receivables,
  opening cash, historical discharges) per the billing cutover
  rulings, never as row copies. Every tenant billing table is
  therefore declared GENERATED here; the wave-4 work is command
  translation + parity, after the Starter billing gap plan (Sub M1).
- **Derived balances/projections** (inventory stock_balances,
  analytics points, payables obligations) are rebuilt by their
  module from imported movements/facts, never imported directly.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from erp_v2.importer import claims, disposals, draft_first
from erp_v2.importer.spec import (
    SourceRowRefusal,
    TransformSpec,
    UniqueWinner,
    build_spec,
    destination_columns_from_table,
)
from erp_v2.importer.sub_origin import SubCustomerRef, SubOriginPolicy
from erp_v2.importer.wave2 import Pairing

_BILLING_TENANT_TABLES: Final = (
    "settlement_earmarks",
    "settlement_earmark_targets",
    "settlement_earmark_effects",
    "opening_windows",
    "opening_window_admissions",
    "opening_window_seals",
    "receivable_source_claims",
    "opening_receivable_bases",
    "opening_historical_discharge_claims",
    "receivable_exposure_facts_v2",
    "opening_import_receipts",
    "opening_cash_lots",
    "opening_cash_effects",
    "cash_source_claims",
    "non_cash_credit_grants",
    "non_cash_credit_effects",
    "receivable_position_facts_v2",
    "withholding_discharges",
    "billing_accounts",
    "rated_obligations",
    "documents",
    "document_lines",
    "document_events",
    "confirmed_settlements",
    "posting_groups",
    "posting_effects",
    "allocation_effects",
    "applied_tax_snapshots",
    "applied_fx_snapshots",
    "party_tax_identity_snapshots",
    "invoice_document_facts",
    "document_artifacts",
    "accounting_facts",
    "receivable_position_facts",
    "receivable_exposure_facts",
)


def _generated(schema: str, tables: Sequence[str], note: str) -> tuple[Pairing, ...]:
    return tuple(Pairing(f"{schema}.{t}", None, note=note) for t in tables)


WAVE3_PAIRINGS: Final[tuple[Pairing, ...]] = (
    # accounting (mod_accounting) - history enters as typed facts;
    # posted lines are immutable ledger evidence.
    Pairing(
        "mod_accounting.accounts",
        "public.account",
        lookups={"posting_allowed": ("account_posting_allowed", "id", "posting_allowed")},
        note="legacy CONTROL/STATISTICAL accounts with posting allowed and no ledger lines land with "
        "posting_allowed=false (T-ACCOUNT-NONPOSTING, itemised in the receipt); with ledger lines they are "
        "named exceptions",
    ),
    Pairing(
        "mod_accounting.account_categories",
        "public.account_category",
        renames={"account_class": "ifrs_category"},
        fk_rewrites={"account_class": "account_class_by_legacy"},
    ),
    Pairing("mod_accounting.fiscal_years", "public.fiscal_year"),
    Pairing(
        "mod_accounting.fiscal_periods",
        "public.fiscal_period",
        constants={"status": "FUTURE"},
        note="lifecycle-staged: module trigger requires inserts to begin "
        "FUTURE; transitions step walks OPEN/SOFT_CLOSED after import",
    ),
    Pairing(
        "mod_accounting.accounting_dimensions",
        "public.coa_segment_definition",
        renames={"id": "segment_def_id", "code": "segment_type", "name": "segment_name"},
    ),
    Pairing(
        "mod_accounting.accounting_dimension_values",
        "public.coa_segment_value",
        renames={"dimension_id": "segment_def_id", "code": "segment_code", "name": "segment_name"},
    ),
    Pairing(
        "mod_accounting.journal_entries",
        "public.journal_entry",
        row_hash_columns=("source_fingerprint", "request_fingerprint"),
        renames={
            "number": "journal_number",
            "kind": "journal_type",
            "source_document_kind": "source_document_type",
            "posted_by": "posted_by_user_id",
            "reverses_journal_id": "reversed_journal_id",
        },
        constants={"status": "DRAFT"},
        fk_rewrites={"kind": "journal_kind_by_legacy"},
        computed={"source_document_id": "source_key"},
        deferred=("reverses_journal_id", "reversal_journal_id"),
        history_cutoff="journal",
        null_fallbacks={"source_document_kind": "literal:JOURNAL"},
        note="lifecycle-staged: journals must be assembled DRAFT (lines "
        "immutable after); transitions step posts/voids/reverses after "
        "lines + posted ledger land. Legacy approval_request_id is "
        "empty in production data - migrated journals need no "
        "approval provenance (ruling 2026-11-09): the posting stamp "
        "is the legacy journal ID + posting date, receipt-counted. "
        "source_document_id: legacy records none for 48% of journals "
        "and duplicates (type, id) across 4,289 documents, so it is "
        "not a posting identity; the legacy journal row itself is "
        "the source document of record (source_key) and the legacy "
        "source_document_id stays residue evidence",
    ),
    Pairing(
        "mod_accounting.journal_lines",
        "public.journal_entry_line",
        history_cutoff="journal_line",
        renames={
            "journal_id": "journal_entry_id",
            "debit": "debit_amount",
            "credit": "credit_amount",
            "debit_functional": "debit_amount_functional",
            "credit_functional": "credit_amount_functional",
        },
        note="dimension columns (business_unit/cost_center/project/segment) split into journal_line_dimensions",
    ),
    Pairing(
        "mod_accounting.posted_ledger_lines",
        "public.posted_ledger_line",
        history_cutoff="ledger_line",
        row_hash_columns=("source_fingerprint",),
        renames={
            "journal_id": "journal_entry_id",
            "currency_code": "original_currency_code",
            "debit": "debit_amount",
            "credit": "credit_amount",
            "original_debit": "original_debit_amount",
            "original_credit": "original_credit_amount",
            "source_document_kind": "source_document_type",
            "posted_by": "posted_by_user_id",
        },
        null_fallbacks={
            "source_document_id": "row_id",
            "source_document_kind": "literal:JOURNAL",
            "currency_code": "literal:NGN",
            "original_debit": "column:debit",
            "original_credit": "column:credit",
            "exchange_rate": "literal:1",
        },
        fk_rewrites={"journal_line_id": "journal_line"},
        lookups={"journal_number": ("journal_number_by_entry", "journal_id", "journal_number")},
        note="journal_line_id rewrites through the journal_line map: "
        "identity for real entry lines; 9 production ledger rows "
        "carry phantom line ids (payroll JE0001/JE0002) that resolve "
        "only to the unique same-journal/account/amount entry line, "
        "else named exceptions. "
        "167k legacy ledger lines are functional-only postings "
        "(no original leg recorded); every journal is NGN at rate 1 "
        "in production data, so original falls back to functional "
        "in NGN - the POSTED transition trigger verifies the sums "
        "against entry totals either way",
    ),
    *_generated(
        "mod_accounting",
        ("journal_line_dimensions", "posted_ledger_dimensions", "period_events"),
        "GENERATED: dimension rows split from legacy line columns; period events from fiscal period state",
    ),
    # banking (mod_banking)
    Pairing(
        "mod_banking.bank_institutions",
        "public.bank_directory",
        renames={"code": "bank_code", "name": "bank_name", "status": "is_active"},
        fk_rewrites={"status": "active_retired_status_by_active_flag"},
        constants={"country_code": "NG"},
        computed={"id": "uuid5_row"},
        note="legacy directory is the Nigerian NIBSS bank list (nibss_code); country fixed NG; status from v1 "
        "is_active: active / retired, NULL refused by name (importer small fixes 7)",
    ),
    Pairing(
        "mod_banking.bank_accounts",
        "public.bank_accounts",
        renames={
            "institution_id": "bank_account_id",
            "account_code": "account_number",
            "account_identifier": "account_number",
            "account_type_code": "account_type",
            "cash_account_ref": "gl_account_id",
        },
        fk_rewrites={"institution_id": "bank_institution_by_account", "status": "bank_account_status_by_legacy"},
        note="institution resolves per account (CBN code, else name; "
        "fintech institutions mint from legacy accounts first); "
        "mono_* sync state is adapter residue",
    ),
    Pairing(
        "mod_banking.bank_statements",
        "public.bank_statements",
        renames={"account_id": "bank_account_id", "imported_by_id": "imported_by"},
        fk_rewrites={"status": "bank_statement_status_by_legacy"},
        null_fallbacks={"imported_by_id": "run:imported_by_id"},
    ),
    Pairing(
        "mod_banking.bank_statement_lines",
        "public.bank_statement_lines",
        renames={"direction": "transaction_type", "external_ref": "bank_reference"},
        fk_rewrites={"direction": "bank_direction_by_type"},
        null_fallbacks={"external_ref": "source_key"},
        note="direction: legacy transaction_type value-mapped to the module "
        "check values (credit/debit) via the enrolment map; unmapped types "
        "are exceptions. Categorization suggestions are residue (re-derived). "
        "Traditional-bank statement lines carry no bank reference (all "
        "18,187 lines of landed statements) - external_ref falls back "
        "to the provenance source_key (Gate 5 ruling family)",
    ),
    Pairing(
        "mod_banking.match_allocations",
        None,
        note="GENERATED: allocations are outputs of match decisions over "
        "cash observations (both GENERATED); legacy bank_statement_line_matches "
        "rows are rehearsal evidence for re-derivation, never row copies - "
        "they carry neither decision nor observation ids",
    ),
    Pairing(
        "mod_banking.reconciliations",
        None,
        note="GENERATED: a module reconciliation binds one statement snapshot; "
        "legacy bank_reconciliations are per-account period reports with no "
        "statement link and ambiguous total_* semantics - recomputed per "
        "statement at enrolment, legacy rows are parity evidence",
    ),
    *_generated(
        "mod_banking",
        ("cash_account_observations", "match_policies", "match_decisions"),
        "GENERATED: observations arrive via Integrator/adapters; policies are tenant config at enrolment",
    ),
    # payables (mod_payables)
    Pairing(
        "mod_payables.supplier_invoices",
        "public.supplier_invoice",
        row_hash_columns=("request_fingerprint",),
        renames={
            "number": "invoice_number",
            "supplier_document_number": "supplier_invoice_number",
            "liability_account_ref": "ap_control_account_id",
            "submitted_by": "submitted_by_user_id",
            "approved_by": "approved_by_user_id",
        },
        constants={"status": "DRAFT"},
        # One copy per (organization, supplier, document number), chosen in the source: the paid/posted copy wins, the
        # rest are named refusals (Michael's ruling; v2 uniqueness stays). Ranking PAID above the open statuses keeps
        # v2 aware that the supplier's number was already paid, which is what the uniqueness rule protects.
        unique_winner=UniqueWinner(
            constraint="uq_supplier_invoices_supplier_document",
            keys=("organization_id", "supplier_id", "supplier_invoice_number"),
            rank=(
                "status",
                (
                    "PAID",
                    "PARTIALLY_PAID",
                    "POSTED",
                    "APPROVED",
                    "PENDING_APPROVAL",
                    "SUBMITTED",
                    "ON_HOLD",
                    "DISPUTED",
                    "DRAFT",
                    "REJECTED",
                    "VOID",
                ),
            ),
            order=("created_at:asc", "invoice_id:asc"),
        ),
        lookups={
            "supplier_name_snapshot": ("supplier", "supplier_ref", "name"),
            "payment_schedule": ("supplier_payment_schedule", "id", "payment_schedule"),
            "subtotal": ("supplier_invoice_transforms", "id", "subtotal"),
            "tax_amount": ("supplier_invoice_transforms", "id", "tax_amount"),
            "total_amount": ("supplier_invoice_transforms", "id", "total_amount"),
        },
        note="subtotal/tax_amount/total_amount: the supplier_invoice_transforms map (B-3, importer/transforms.py): "
        "the legacy values unchanged unless a ruled transform (T-ROUND-2DP, T-UNPOSTED-CORRECT WHT removal) "
        "applies; a queued invoice is a named row exception, never landed. "
        "payment_schedule: single-instalment JSON assembled at enrolment "
        "from due_date + total (module schedule shape, sums to the total); "
        "invoices without a due date exception. Lifecycle-staged DRAFT; "
        "transitions step walks SUBMITTED/APPROVED/VOID after lines land",
    ),
    Pairing(
        "mod_payables.supplier_invoice_lines",
        "public.supplier_invoice_line",
        lookups={
            "dimension_refs": ("supplier_line_dimensions", "id", "dimension_refs"),
            "posting_account_ref": ("supplier_line_transforms", "id", "posting_account_ref"),
            "tax_account_ref": ("supplier_line_transforms", "id", "tax_account_ref"),
            "line_amount": ("supplier_line_transforms", "id", "line_amount"),
            "tax_amount": ("supplier_line_transforms", "id", "tax_amount"),
        },
        note="posting_account_ref / tax_account_ref / line_amount / tax_amount: the supplier_line_transforms map "
        "(B-3, importer/transforms.py, five ruled transforms each itemised for the bridge; the legacy expense "
        "account, tax account and amounts unchanged where none applies). expense_account_id, line_amount and "
        "tax_amount are therefore source residue consumed by that map. "
        "dimension_refs: enrolment-assembled sorted [CODE, value] JSON "
        "from cost_center_id/project_id/segment_id (declared codes "
        "COST_CENTER/PROJECT/SEGMENT). tax_account_ref: enrolment-derived from "
        "tax_code_id under the two-regime rule (legacy-posted invoices follow the "
        "posted ledger lines: split -> deferral account, folded -> the line's "
        "expense account; unposted invoices follow legacy's current posting rule, "
        "ap/posting/invoice.py + posting/tax.py); NULL on untaxed lines. VAT is "
        "cash basis; deferred input VAT is released on payment by the B3 extension "
        "(follow-up)",
    ),
    Pairing(
        "mod_payables.settlement_observations",
        "public.supplier_payment",
        source_row_refusal=SourceRowRefusal(
            source_key="payment_id",
            reason="historical_ap_payment_not_settlement_evidence",
        ),
        note="Retain original supplier payment evidence in the source snapshot; "
        "legacy payment states and allocations do not establish bank settlement. "
        "Every source row is a named refusal, independent of destination obligations.",
    ),
    *_generated(
        "mod_payables",
        (
            "credit_notes",
            "credit_note_lines",
            "payment_obligations",
            "liability_events",
            "credit_applications",
            "accounting_receipts",
        ),
        "GENERATED/derived by payables service from imported invoices; "
        "legacy credit notes (invoice type) split at rehearsal",
    ),
    # payments (mod_payments)
    Pairing(
        "mod_payments.payment_intents",
        "public.payment_intent",
        renames={
            "reference": "paystack_reference",
            "requested_amount": "amount",
            "opened_at": "created_at",
            "settled_at": "paid_at",
        },
        constants={"provider_type": "paystack"},
        lookups={
            "payer_reference": ("payment_intent_terms", "id", "payer_reference"),
            "purpose": ("payment_intent_terms", "id", "purpose"),
            "channel": ("payment_intent_terms", "id", "channel"),
        },
        note="terms derive at enrolment where evidence is exact: INBOUND "
        "payer = customer email, INVOICE source = INVOICE_SETTLEMENT "
        "purpose, channel from the gateway response; EXPENSE_CLAIM/"
        "GENERAL intents have no exact module purpose and exception",
    ),
    Pairing(
        "mod_payments.payment_confirmations",
        "public.customer_payment",
        source_row_refusal=SourceRowRefusal(
            source_key="payment_id",
            reason="historical_customer_payment_not_confirmation_evidence",
        ),
        sub_origin=SubOriginPolicy.EXCLUDE,  # F1: Sub-origin cash is Sub Billing's, never ERP v2's
        note="Retain original customer payment evidence in the frozen source snapshot; "
        "native rows are named refusals, never confirmed cash. Sub-tagged rows "
        "remain excluded under the approved Sub-origin policy.",
    ),
    *_generated(
        "mod_payments",
        (
            "payment_transfer_proofs",
            "merchant_contexts",
            "merchant_context_ends",
            "provider_cash_qualifications",
        ),
        "GENERATED: merchant context is enrolment config; proofs/qualifications are provider facts post-flip",
    ),
    # expenses (mod_expenses)
    Pairing("mod_expenses.expense_categories", "public.expense_category"),
    Pairing(
        "mod_expenses.expense_claims",
        "public.expense_claim",
        renames={"reference": "claim_number", "claimant_party_id": "employee_id"},
        fk_rewrites={"claimant_party_id": "employee_party"},
        lookups={
            "status": (claims.STATUS_MAP, "id", "status"),
            "decision_reason": (claims.STATUS_MAP, "id", "decision_reason"),
            "decided_at": (claims.STATUS_MAP, "id", "decided_at"),
            "cancelled_at": (claims.STATUS_MAP, "id", "cancelled_at"),
        },
        note="claimant is a Party id: rewritten through the employee->party map from the people import. Design "
        "c0-status-words 3.3: every claim lands DRAFT (v2's triggers refuse new lines once a claim leaves draft) and "
        "the status walk (transitions) takes it to its final word; the per-claim map (claims.claim_status_basis) reads "
        "the amount to pay, the amount paid and the origin, refuses what the design refuses by name, and carries the "
        "rejection/withdrawal reason, the decision date and the cancellation date. request_id is never filled",
    ),
    Pairing(
        "mod_expenses.expense_claim_lines",
        "public.expense_claim_item",
        fk_rewrites={"claim_id": claims.LANDED_MAP},
        note="a line of a claim that does not land is a named refusal, claim_not_landed (design 3.7)",
    ),
    Pairing(
        "mod_expenses.expense_policies",
        "public.expense_limit_rule",
        constants={"version": 1},
        note="legacy rules enrol as policy v1",
    ),
    Pairing(
        "mod_expenses.expense_policy_evaluations",
        "public.expense_limit_evaluation",
        renames={"actual_amount": "claim_amount", "reason_code": "result"},
        lookups={"batch_id": ("expense_evaluation_batch", "claim_id", "batch_id")},
        note="batch_id: deterministic per-claim batch from the enrolment "
        "map (legacy evaluations are unbatched evidence)",
    ),
    Pairing(
        "mod_expenses.expense_lifecycle_events",
        "public.expense_claim_action",
        constants={"actor_reference": claims.ACTOR_NOT_RECORDED},
        lookups={
            "to_status": (claims.ACTION_MAP, "id", "to_status"),
            "occurred_at": (claims.ACTION_MAP, "id", "occurred_at"),
        },
        note="design c0-status-words 7.1: the step comes from the v1 action TYPE and only finished actions are steps "
        "(claims.claim_action_basis); posting, linking an advance and making a supplier invoice are not status "
        "changes and are refused by name; v1 records no actor, so the actor is written as 'not recorded in v1'; "
        "the step that reaches the claim's own final word takes the claim's decision date (v1 reuses one action row "
        "per claim and type, so created_at is the first attempt), others keep created_at",
    ),
    Pairing(
        "mod_expenses.expense_requests",
        "public.expense_entry",
        renames={
            "id": "expense_id",
            "reference": "expense_number",
            "requester_party_id": "created_by",
            "purpose": "description",
            "total_requested_amount": "amount",
        },
        fk_rewrites={"requester_party_id": "user_party"},
        note="needed_by stays MISSING (legacy expense_date is when the "
        "expense was incurred, not a need-by date); requester rewritten "
        "through the user->party map from identity enrolment",
    ),
    *_generated(
        "mod_expenses",
        ("expense_request_lines", "expense_policy_rules", "expense_receipts"),
        "GENERATED/split at rehearsal: lines and rules derive from legacy rows; receipts reference files-module ids",
    ),
    # procurement (mod_procurement)
    Pairing(
        "mod_procurement.purchase_requisitions",
        "public.purchase_requisition",
        renames={"requested_on": "requisition_date", "created_by_ref": "created_by_user_id"},
        fk_rewrites={"urgency": "requisition_urgency_by_legacy"},
        lookups={"status": (draft_first.REQUISITIONS.basis_map, "id", "status")},
        note="legacy requisition has no organization column: tenant comes from the run extent; status/urgency are "
        "closed total maps (importer/status_maps.py), CONVERTED is a named refusal (v2 sourced is not the same fact). "
        "Design B-2: a requisition lands draft (its lines are refused once it has left draft) and the status walk "
        "(transitions) moves it to the mapped word (draft_first.py)",
    ),
    Pairing(
        "mod_procurement.purchase_requisition_lines",
        "public.purchase_requisition_line",
        renames={
            "unit": "uom",
            "estimated_unit_cost": "estimated_unit_price",
            "estimated_total": "estimated_amount",
        },
        fk_rewrites={"requisition_id": draft_first.REQUISITIONS.landed_map},
        note="a line of a requisition that does not land is a named refusal, requisition_not_landed",
    ),
    Pairing(
        "mod_procurement.sourcing_events",
        "public.request_for_quotation",
        renames={
            "id": "rfq_id",
            "event_number": "rfq_number",
            "method": "procurement_method",
            "opens_at": "rfq_date",
            "closes_at": "closing_date",
            "criteria_json": "evaluation_criteria",
            "estimated_amount": "estimated_value",
            "created_by_ref": "created_by_user_id",
        },
        fk_rewrites={"method": "rfq_method_by_legacy"},
        lookups={"status": (draft_first.RFQS.basis_map, "id", "status")},
        note="tenant from the run extent (legacy RFQ carries no org column). Design 5 and B-2: the method is a closed "
        "map (lower case), the RFQ lands draft (invitations are refused once it has published) and the status walk "
        "moves it to its mapped word",
    ),
    Pairing(
        "mod_procurement.sourcing_invitations",
        "public.rfq_invitation",
        renames={"event_id": "rfq_id"},
        fk_rewrites={"event_id": draft_first.RFQS.landed_map},
        note="tenant/invited_by from the run extent; an invitation to an RFQ that does not land is a named refusal, "
        "rfq_not_landed",
    ),
    Pairing(
        "mod_procurement.bid_submissions",
        "public.quotation_response",
        row_hash_columns=("content_sha256",),
        renames={"event_id": "rfq_id", "source_event_id": "response_id"},
        fk_rewrites={"event_id": draft_first.RFQS.landed_map},
        lookups={"status": (draft_first.QUOTATIONS.basis_map, "id", "status")},
        note="source_event_id is the legacy response's own id in the source "
        "system; content_sha256 computes over the imported row. Design 5 and B-2: RECEIVED/UNDER_EVALUATION/"
        "ACCEPTED/REJECTED -> submitted/under_evaluation/selected/rejected; the bid lands draft (its lines are refused "
        "once it has been submitted) and the status walk moves it",
    ),
    Pairing(
        "mod_procurement.bid_lines",
        "public.quotation_response_line",
        renames={
            "bid_id": "response_id",
            "sourcing_line_id": "requisition_line_id",
            "line_total": "line_amount",
        },
        fk_rewrites={
            "sourcing_line_id": "sourcing_line_by_requisition_line",
            "bid_id": draft_first.QUOTATIONS.landed_map,
        },
        lookups={"event_id": ("bid_submission", "bid_id", "event_id")},
        note="sourcing lines are GENERATED snapshots of requisition lines - "
        "the rewrite map binds them; event via the parent bid lookup",
    ),
    Pairing(
        "mod_procurement.bid_evaluations",
        "public.bid_evaluation",
        renames={
            "event_id": "rfq_id",
            "selected_bid_id": "recommended_response_id",
            "evaluated_at": "evaluation_date",
            "evaluated_by_ref": "evaluated_by_user_id",
        },
        fk_rewrites={"status": "evaluation_status_by_legacy", "event_id": draft_first.RFQS.landed_map},
        lookups={
            "scores_json": ("bid_scores", "id", "scores_json"),
            "selected_total_score": ("bid_scores", "id", "selected_total_score"),
        },
        note="scores assemble at enrolment from legacy bid_evaluation_score "
        "rows (criterion codes slugified from criterion_name; weighted "
        "totals sum the legacy weighted_score column). Design 5: COMPLETED/APPROVED land as the same words in lower "
        "case; DRAFT and IN_PROGRESS are refused, evaluation_not_finished (v2 holds only finished evaluations)",
    ),
    Pairing(
        "mod_procurement.purchase_orders",
        "public.purchase_order",
        renames={
            "id": "po_id",
            "order_number": "po_number",
            "ordered_on": "po_date",
            "terms": "terms_and_conditions",
            "created_by_ref": "created_by_user_id",
        },
        lookups={"status": (draft_first.ORDERS.basis_map, "id", "status")},
        note="design 4: the v1 word maps by word (orders.py), a received word must agree with the line quantities, and "
        "v1's created_by_user_id is the creator. Every order is REFUSED BY NAME, order_outside_source_unavailable, "
        "until "
        "Starter procurement 0.1.0a2 lets an order name an outside source (ck_purchase_orders_source_required: v1 has "
        "no requisition or evaluation link); the importer never fills the link, so B-1 lets the table run",
    ),
    Pairing(
        "mod_procurement.purchase_order_lines",
        "public.purchase_order_line",
        renames={"order_id": "po_id"},
        fk_rewrites={"order_id": draft_first.ORDERS.landed_map},
        lookups={"unit": ("inventory_item", "item_ref", "base_uom")},
        note="unit from the item's base_uom via the enrolment item map; "
        "free-text lines without item_id exception for a unit ruling",
    ),
    Pairing(
        "mod_procurement.receipt_observations",
        "public.goods_receipt",
        row_hash_columns=("payload_sha256",),
        renames={
            "order_id": "po_id",
            "source_event_id": "receipt_id",
            "observed_at": "receipt_date",
        },
        lookups={"lines_json": ("receipt_lines", "id", "lines_json")},
        note="lines_json assembled at enrolment from legacy goods_receipt "
        "lines in the module canonical form; payload_sha256 computes "
        "over the imported row including the assembled lines",
    ),
    *_generated(
        "mod_procurement",
        ("sourcing_event_lines", "procurement_evidence"),
        "GENERATED: sourcing lines snapshot from requisition lines; evidence is digest-bound input",
    ),
    # approvals (mod_approvals, tenant plane)
    Pairing(
        "mod_approvals.approval_requests",
        "public.approval_request",
        row_hash_columns=("content_digest",),
        renames={
            "subject_type": "document_type",
            "subject_id": "document_id",
            "requested_by": "requested_by_user_id",
            "state": "status",
        },
        computed={"idempotency_key": "source_key"},
        lookups={
            "policy_code": ("approval_request_policy", "id", "policy_code"),
            "policy_version": ("approval_request_policy", "id", "policy_version"),
        },
        note="policy_code/version resolve from the legacy workflow via the "
        "approval_request_policy enrolment map (policies enrol as v1); "
        "content_digest computes over the imported row; state values "
        "verified against the module state set at rehearsal",
    ),
    Pairing(
        "mod_approvals.approval_decisions",
        "public.approval_decision",
        renames={"actor_id": "approver_user_id"},
        note="tenant from the run extent (legacy decisions carry no org column)",
    ),
    Pairing(
        "mod_approvals.approval_policies",
        "public.approval_workflow",
        row_hash_columns=("document_digest",),
        renames={"policy_code": "workflow_code", "levels": "approval_levels"},
        constants={"version": 1},
        note="enrols as policy v1 (re-published through the approvals "
        "service); document_digest computes over the imported row",
    ),
    *_generated(
        "mod_approvals",
        ("approval_withdrawals",),
        "GENERATED post-flip (no legacy withdrawal state)",
    ),
    # finance / fixed assets (mod_finance) + assets (mod_assets)
    Pairing(
        "mod_assets.assets",
        "public.asset",
        renames={
            "code": "asset_number",
            "state": "status",
            "acquired_on": "acquisition_date",
        },
        fk_rewrites={"state": "asset_state_by_legacy"},
        lookups={
            "kind": ("asset_kind", "id", "kind"),
            "condition": ("asset_condition", "id", "condition"),
            "serial_number": ("asset_register_basis", "id", "serial_number"),
            "tag": ("asset_register_basis", "id", "tag"),
        },
        note="kind from the legacy category_code; state through the closed asset_state_by_legacy map; condition "
        "from the latest assignment condition evidence (enum-exact values only). v1 records no condition: without "
        "evidence it is ASSUMED (ruling M2: 'good', and 'damaged' for FAULTY) and the receipt counts the assumption "
        "(census assumptions, a gate family). Asset register WITHOUT values (importer fix 7): serial number and tag "
        "(v1 barcode) come from the asset_register_basis map (a blank lands as absent; one that two landing assets "
        "share is withheld from both and counted; a blank code or name is a named refusal). Cost, depreciation, "
        "book value and every other valuation column are finance-owned (asset books, from Finance's signed list): "
        "they are not landed, are counted per asset as waiting for that list, and no book, event or journal is "
        "created. An asset without a book can never be depreciated (the run reads books only)",
    ),
    Pairing(
        "mod_assets.asset_assignments",
        "public.asset_assignment",
        renames={
            "custodian_id": "employee_id",
            "starts_on": "issued_on",
            "expected_return_on": "expected_return_date",
            "preceding_assignment_id": "transfer_from_assignment_id",
        },
        fk_rewrites={
            "custodian_id": "employee_party",
            "status": "asset_assignment_status_by_legacy",
            "condition_on_issue": "asset_condition_by_legacy",
            "condition_on_return": "asset_condition_by_legacy",
        },
        lookups={"ended_on": ("asset_assignment_basis", "id", "ended_on")},
        deferred=("preceding_assignment_id",),
        soft_parents={"custodian_id": "parties"},
        note="custodian rewritten through the employee->party map; importer fix 7: status (ISSUED active, RETURNED "
        "returned, TRANSFERRED transferred, LOST lost) and both conditions are closed maps (unknown, lower-case and "
        "NULL status words are named refusals; a NULL condition passes); ended_on is v1's returned_on through the "
        "asset_assignment_basis map, which refuses by name an asset with two active assignments and an active "
        "assignment that has an end date, and counts closed assignments with no end date (v1 sets none for a "
        "transfer); the predecessor link (a transfer) is set after all assignments landed (deferred). Importer small "
        "fixes 7: a custodian who never landed as a party is a named refusal of that assignment row (soft parent: "
        "custodian_id has no foreign key in v2 and is NOT NULL, so the row cannot land without one); the asset itself "
        "is a separate row and still lands, without that holding",
    ),
    Pairing(
        "mod_assets.asset_disposals",
        "public.asset_disposal",
        renames={
            "method": "disposal_type",
            "requested_by_id": "created_by_user_id",
            "reason": "disposal_reason",
            "approved_by_id": "approved_by_user_id",
            "recipient_ref": "buyer_reference",
            "external_authorization_ref": "authorization_reference",
            "external_finance_ref": "journal_entry_id",
        },
        fk_rewrites={"method": "asset_disposal_method_by_legacy"},
        lookups={
            "status": (disposals.MAP_NAME, "id", "status"),
            "disposed_on": (disposals.MAP_NAME, "id", "disposed_on"),
            "requested_on": (disposals.MAP_NAME, "id", "requested_on"),
        },
        note="design c0-status-words 6: a v1 disposal exists before it is approved and only approval retires the "
        "asset, so approved -> completed with the date of disposal, not approved -> requested with NO date of disposal "
        "(disposals.py; an empty reason, a half approval and two open requests for one asset are named refusals); the "
        "method is a closed map (SCRAPPING -> scrap, INSURANCE_CLAIM -> insurance); tenant from the run extent (no "
        "org column); proceeds/gain-loss amounts are finance consequences, not registry columns",
    ),
    Pairing(
        "mod_assets.asset_lifecycle_events",
        "public.asset_lifecycle_event",
        renames={
            "occurred_at": "event_at",
            "previous_state": "previous_status",
            "new_state": "new_status",
        },
        fk_rewrites={
            "event_type": "asset_event_type_by_legacy",
            "previous_state": "asset_event_state_by_legacy",
            "new_state": "asset_event_state_by_legacy",
        },
        note="previous/new state go through the asset state map (NULL stays NULL); event types are renamed to the "
        "dotmac-assets names, OWNERSHIP_CHANGED keeps its label, any other label is a named refusal",
    ),
    Pairing(
        "mod_assets.asset_maintenance",
        None,
        note="GENERATED post-flip: legacy asset_tracking_event rows are "
        "GPS/scan tracking observations (latitude/longitude/tracked_at), "
        "not maintenance records - they stay lifecycle/fleet evidence and "
        "must not be copied into maintenance. Corrected 2026-11-08",
    ),
    Pairing(
        "mod_finance.depreciation_runs",
        "public.depreciation_run",
        source_row_refusal=SourceRowRefusal(
            source_key="run_id",
            reason="depreciation_run_not_migrated",
        ),
        note="v1 depreciation runs are evidence in the source snapshot, never destination rows: v2 computes runs "
        "from enrolled asset books, the lines of a v1 run do not land, and the agreed figures replace them "
        "(c0-asset-stock-design 3.5). Every source row is a named refusal, whatever its status. No status map "
        "belongs here: a landed run would show an asset count and a total with no lines behind it.",
    ),
    Pairing(
        "mod_finance.depreciation_lines",
        None,
        note="GENERATED: module lines are computed from enrolled asset "
        "books incl. the unimpaired-carrying shadow legacy never stored; "
        "legacy depreciation_schedule rows are run-parity evidence "
        "(amount equality per run), never row copies",
    ),
    *_generated(
        "mod_finance",
        ("asset_books", "accounting_events", "accounting_consequences", "accounting_consequence_lines"),
        "GENERATED: books enrol per asset that exists in the v1 fixed-asset register (fa.asset); consequences are "
        "balanced outputs of impairment/revaluation/depreciation events. EXCLUDE every mod_assets.assets row whose "
        "source_ref starts with 'legacy-vehicle:' (importer register entries for vehicles: no cost, no book) unless "
        "Finance rules otherwise (review M-2; docs/mapping-wave3.md)",
    ),
)

WAVE4_PAIRINGS: Final[tuple[Pairing, ...]] = (
    *_generated(
        "mod_billing",
        _BILLING_TENANT_TABLES,
        "COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via "
        "opening-window commands (opening receivables/cash/discharges), never row copies; "
        "open items only per billing M8; after Starter billing gap plan (Sub M1 first)",
    ),
    Pairing(
        "mod_customers.customer_accounts",
        "public.customer",
        renames={"account_number": "customer_code", "display_name": "legal_name", "status": "is_active"},
        fk_rewrites={"status": "customer_status_by_active_flag"},
        sub_origin=SubOriginPolicy.INCLUDE,  # as-is ruling: the AR opening reuses these accounts
        note="importer small fixes 7: status from v1 is_active through the closed map customer_status_by_active_flag "
        "(true ACTIVE, false SUSPENDED, never PROSPECT or CLOSED; the row is never refused for being inactive, the AR "
        "opening needs the account); credit_hold is stored in v1 but never enforced and stays residue; "
        "credit/tax/banking detail lands in customer_profiles",
    ),
    Pairing(
        "mod_customers.customer_profiles",
        "public.customer",
        renames={"account_id": "customer_id"},
        sub_origin=SubOriginPolicy.INCLUDE,  # as-is ruling: the AR opening reuses these accounts
        note="second spec from the same legacy row (profile columns split); "
        "account_id is the preserved customer UUID (customer_accounts.id)",
    ),
    *_generated(
        "mod_customers",
        ("customer_party_references",),
        "GENERATED: party link resolved against kernel Party import",
    ),
    Pairing(
        "mod_agreements.agreements",
        "public.contract",
        renames={
            "reference": "contract_number",
            "counterparty_ref": "customer_id",
            "agreement_type": "contract_type",
            "effective_date": "start_date",
            "expiry_date": "end_date",
        },
        sub_customer_ref=SubCustomerRef("customer_id"),  # counterparty_ref may not be an FK
        lookups={"agreement_family_id": ("agreement_family", "id", "family_id")},
        note="commercial contracts only; employment/lease/performance "
        "contracts are e2. agreement_family_id: deterministic family per "
        "contract chain from the agreement_family enrolment map "
        "(amendment lineage via original_contract_id evidence)",
    ),
    Pairing(
        "mod_agreements.agreement_events",
        None,
        note="GENERATED post-flip: legacy contract_amendment_workflow rows "
        "are HR sign-off chains (appraisee/appraiser/hod/hr_head columns - "
        "e2 appraisals evidence), not agreement events; copying them here "
        "would fabricate agreement history. Corrected 2026-11-08",
    ),
    *_generated(
        "mod_agreements",
        ("agreement_lines", "agreement_approval_withdrawals"),
        "GENERATED/split at rehearsal",
    ),
    Pairing(
        "mod_sales.quotes",
        "public.quote",
        renames={
            "currency": "currency_code",
            "tax_total": "tax_amount",
            "total": "total_amount",
            "expires_at": "valid_until",
            "notes": "customer_notes",
            "authored_by_opaque_id": "created_by",
        },
        # accepted_at is pinned NULL: no accepted_* field is ever written (closed quotes never land, open quotes
        # carry no acceptance); the other accepted_* columns have no source and stay unmapped.
        constants={"authored_by_kind": "user", "accepted_at": None},
        sub_customer_ref=SubCustomerRef("customer_id"),
        lookups={
            # first, so a refused status is the named refusal (the executor stops at the first refusal)
            "status": ("quote_status_by_legacy", "id", "status"),
            "lead_id": ("quote_lead", "id", "lead_id"),
            "authored_by_label": ("user_label", "authored_by_opaque_id", "label"),
            "tax_rate": ("quote_tax_rate", "id", "tax_rate"),
        },
        note="status: closed total map (importer/legacy_quotes.py, ruling 2026-12-15): DRAFT/SENT/REJECTED/EXPIRED "
        "land lowercase, VIEWED lands sent; ACCEPTED/CONVERTED/VOID are named refusals kept as evidence, never "
        "imported, no accepted_*/snapshot/handoff field synthesised; unknown status refused by name. "
        "lead_id resolves to the enrolment-minted per-customer lead; "
        "authored_by_kind is the declared enrolment value for legacy user "
        "authors, label from the legacy credential username. tax_rate "
        "resolves only for single-rate quotes (legacy fraction x100 to "
        "the module percent semantics)",
    ),
    Pairing(
        "mod_sales.quote_lines",
        "public.quote_line",
        renames={"position": "line_number", "amount": "line_total"},
        fk_rewrites={"quote_id": "quote_line_parent"},
        computed={"gross_amount": "mul:quantity:unit_price"},
        sub_customer_ref=SubCustomerRef("quote_id", via_table="quote", via_key="quote_id", via_customer="customer_id"),
        note="gross_amount computes as quantity x unit_price (exact "
        "Decimal); rehearsal parity-checks amount+discount against it. quote_id rewrites through "
        "quote_line_parent: lines of quotes refused by STATUS are named refusals (legacy_quote_line_of_*). Lines of an "
        "open quote that itself fails (no lead, mixed tax rate, no user label, a check) are not guarded: quote_id is "
        "an fk_rewrite column, so the preloaded FK guard is off and they end as a destination ForeignKeyViolation, "
        "itemised and counted but not named",
    ),
    *_generated(
        "mod_sales",
        ("pipelines", "pipeline_stages", "leads", "lead_origins", "quote_discount_revisions"),
        "GENERATED: pipeline is enrolment config; no legacy lead estate in ERP",
    ),
    *_generated(
        "mod_coll",
        (
            "collection_policies",
            "collection_policy_versions",
            "collection_policy_steps",
            "collection_cases",
            "collection_case_exposures",
            "collection_case_transitions",
            "collection_step_attempts",
            "payment_arrangements",
            "payment_arrangement_exposures",
            "payment_arrangement_installments",
            "payment_arrangement_settlement_receipts",
            "collection_grace_grants",
            "collection_notice_requests",
            "collection_notice_receipts",
            "collection_action_requests",
            "collection_action_receipts",
            "collection_reconciliations",
        ),
        "GENERATED: cases open post-flip from billing exposures; policy is enrolment config",
    ),
    *_generated(
        "mod_party",
        (
            "party_roles",
            "party_relationships",
            "party_memberships",
            "party_contact_points",
            "party_external_references",
        ),
        "GENERATED at identity enrolment from kernel Party + employee/customer/supplier links",
    ),
)

WAVE56_PAIRINGS: Final[tuple[Pairing, ...]] = (
    # inventory (mod_inventory)
    Pairing(
        "mod_inventory.items",
        "public.item",
        fk_rewrites={"costing_method": "item_costing_method_by_legacy"},
        note="costing_method is a closed total map (importer/status_maps.py): the Starter service reads "
        "CostingMethod(item.costing_method) on every receipt, issue and transfer",
    ),
    Pairing(
        "mod_inventory.warehouses",
        "public.warehouse",
        # importer small fixes 7 (review M-2): v1 refuses a receipt when is_receiving is false and an issue when
        # is_shipping is false; v2 enforces the same two switches, so a closed warehouse must land closed
        renames={"allows_receipts": "is_receiving", "allows_issues": "is_shipping"},
        note="v1 is_receiving -> allows_receipts and is_shipping -> allows_issues (a warehouse closed to receipts or "
        "issues stays closed)",
    ),
    Pairing(
        "mod_inventory.lots",
        "public.inventory_lot",
        renames={"code": "lot_number", "received_at": "received_date", "supplier_lot_ref": "supplier_lot_number"},
        lookups={"status": ("lot_status", "id", "status")},
        note="status derives at enrolment from balance evidence "
        "(is_quarantined flag, then on-hand total: zero = depleted, "
        "else available) via the lot_status map",
    ),
    Pairing("mod_inventory.lot_balances", "public.inventory_lot_balance"),
    Pairing(
        "mod_inventory.serials",
        "public.inventory_serial",
        fk_rewrites={"status": "serial_status_by_legacy"},
        note="status is a closed total map (importer/status_maps.py): Starter compares it with `available` on every "
        "issue and transfer",
    ),
    Pairing(
        "mod_inventory.stock_movements",
        "public.inventory_transaction",
        renames={
            "movement_group_id": "transaction_id",
            "occurred_at": "transaction_date",
            "actor_ref": "created_by_user_id",
        },
        lookups={
            "kind": ("stock_movement_basis", "id", "kind"),
            "quantity_delta": ("stock_movement_basis", "id", "quantity_delta"),
            "unit_cost": ("stock_movement_basis", "id", "unit_cost"),
            "value_delta": ("stock_movement_basis", "id", "value_delta"),
            "quantity_after": ("stock_movement_basis", "id", "quantity_after"),
            "value_after": ("stock_movement_basis", "id", "value_after"),
        },
        note="importer fix 7 (design c0-asset-stock-design 2.2): every v1 movement lands or is named by id once. The "
        "histories (item at warehouse) are judged as a whole (enrolment map stock_movement_basis, importer/"
        "stock_history.py): the change is v1's quantity after minus before (never the stored quantity), a count sets "
        "the level, v1's valuation order is replayed (ERPNext name, date, creation, id) and value_after is the "
        "replay's running value (goods in at the recorded cost, out at the recorded cost or the running average, never "
        "more than the value left, zero at zero quantity); kind follows the landed change (closed map, no return or "
        "sale kind). A movement that changes nothing, a history whose v1 on-hand is negative and an unusable field are "
        "named refusals. The opening and cutover lines are minted (step stock_history_lines), never copied; the stock "
        "balances are rebuilt by the module. Nothing is posted",
    ),
    Pairing("mod_inventory.movement_serials", "public.inventory_serial_movement"),
    Pairing("mod_inventory.stock_reservations", "public.stock_reservation"),
    Pairing(
        "mod_inventory.valuation_snapshots",
        "public.inventory_valuation",
        renames={"as_of_date": "valuation_date", "write_down": "write_down_amount"},
        fk_rewrites={"costing_method": "valuation_costing_method_by_legacy"},
        note="costing_method is a closed total map (importer/status_maps.py), the same words as the item's",
    ),
    *_generated(
        "mod_inventory",
        ("stock_balances",),
        "GENERATED: rebuildable projection from movements (parity-checked, never imported)",
    ),
    # projects (mod_projects)
    Pairing(
        "mod_projects.projects",
        "public.project",
        renames={"starts_at": "start_date", "due_at": "end_date"},
        fk_rewrites={"status": "project_status_by_legacy", "priority": "project_priority_by_legacy"},
        note="status/priority are closed total maps (importer/status_maps.py); start_date/end_date land as starts_at/"
        "due_at: date only, stored as 00:00 UTC (the execute step pins the destination session to UTC); compare as a "
        "date, never as an instant. completed_at stays NULL: v1 holds no completion time, and end_date is the "
        "planned end",
    ),
    Pairing(
        "mod_projects.project_templates",
        "public.project_template",
        computed={"code": "slug:name"},
        note="code slugified from name (legacy has no template code); "
        "slug collisions surface as enrolment conflicts to rename, "
        "never silently suffixed",
    ),
    Pairing(
        "mod_projects.project_template_tasks",
        "public.project_template_task",
        renames={"title": "task_name", "sort_order": "order_index"},
        constants={"status": "todo", "priority": "medium"},
        computed={"key": "slug:title"},
        note="status/priority are declared enrolment values for template "
        "definitions (TaskStatus.TODO / Priority.MEDIUM) - explicit "
        "constants here, re-ruled per tenant at rehearsal if wanted",
    ),
    Pairing(
        "mod_projects.project_template_task_dependencies",
        "public.project_template_task_dependency",
        lookups={"template_id": ("project_template_task", "template_task_id", "template_id")},
        note="template via the parent-task lookup; tenant from the run extent",
    ),
    Pairing(
        "mod_projects.project_tasks",
        "public.milestone",
        constants={"priority": "medium"},
        renames={"due_at": "target_date"},
        fk_rewrites={"status": "milestone_status_by_legacy"},
        note="target_date lands as due_at, date only, stored as 00:00 UTC (the main fact of a milestone); priority "
        "is a declared enrolment value (Priority.MEDIUM) - legacy milestones carry none; status is a closed total map "
        "(importer/status_maps.py: PENDING todo, ACHIEVED done, CANCELLED canceled, MISSED a named refusal); the "
        "project finance stays e2. A milestone id and a task id never clash: a task whose id is also a milestone id "
        "is refused by name (project_task_id_collides_with_milestone)",
    ),
    Pairing(
        "mod_projects.project_tasks",
        "public.task",
        renames={"title": "task_name", "starts_at": "start_date", "due_at": "due_date"},
        fk_rewrites={"status": "task_status_by_legacy", "priority": "task_priority_by_legacy"},
        lookups={
            "effort_hours": ("project_task_basis", "id", "effort_hours"),
            "completed_at": ("project_task_basis", "id", "completed_at"),
        },
        deferred=("parent_task_id",),
        note="importer fix 6 (plan 3.2): status/priority are closed total maps (importer/status_maps.py); the tasks "
        "are judged as a whole before landing (enrolment map project_task_basis: a parent in another project, a "
        "missing parent, a parent cycle, a refused parent and a milestone id clash are named refusals); parent links "
        "are set AFTER all tasks land (deferred); effort_hours is the whole-hour part of v1's fractional estimate, the "
        "fraction is counted, never rounded; completed_at is the actual end date of a COMPLETED task at 00:00 UTC; "
        "starts_at/due_at are dates at 00:00 UTC; task code, actual hours, percent done, actual start date, ticket "
        "link and the assignee stay residue here (the assignee has its own pairing; the rest stays in the v1 archive)",
    ),
    Pairing(
        "mod_projects.project_task_assignees",
        "public.task",
        renames={"assignee_id": "assigned_to_id"},
        fk_rewrites={"assignee_id": "employee_party"},
        require_columns=("assigned_to_id",),
        soft_parents={"assignee_id": "parties"},
        note="importer fix 6 (plan 3.2): one row per v1 task that has an assignee (v1 holds at most one), through the "
        "employee-to-person map; the row id is the task id; an unassigned task is counted as not applicable, never "
        "refused; an assignee row of a refused task is refused as a foreign key parent absent; an assignee who "
        "never landed as a party is refused by name too (soft parent: assignee_id has no foreign key in v2)",
    ),
    *_generated(
        "mod_projects",
        ("project_task_dependencies",),
        "GENERATED/split from legacy task_dependency rows at rehearsal",
    ),
    # ticketing (mod_tkt, tenant plane)
    Pairing(
        "mod_tkt.tickets",
        "public.ticket",
        fk_rewrites={"status": "ticket_status_by_legacy", "priority": "ticket_priority_by_legacy"},
        note="status/priority are closed total maps (importer/status_maps.py); REPLIED -> waiting_on_customer is the "
        "plan's inferred ruling",
    ),
    Pairing(
        "mod_tkt.ticket_comments",
        "public.ticket_comment",
        renames={"body": "content"},
        lookups={"is_internal": ("ticket_comment_basis", "id", "is_internal")},
        note="tenant from the run extent (legacy comments carry no org column); "
        "action/old/new deltas are audit residue; importer small fixes 7: a comment deleted in v1 (is_active false) "
        "is a named refusal, comment_deleted_in_v1 (enrolment map ticket_comment_basis, which also carries the "
        "visibility flag); no comment text is read by the map",
    ),
    # satellites with no row import
    *_generated(
        "mod_analytics",
        (
            "metric_catalog_entries",
            "metric_ingest_receipts",
            "metric_observations",
            "metric_points",
            "metric_projection_rebuilds",
        ),
        "GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip",
    ),
    *_generated(
        "mod_aiops",
        ("ai_policies", "ai_policy_versions", "ai_operations", "ai_execution_attempts", "ai_insights"),
        "GENERATED: coach prompts/context are e2 product code over the advisory protocol",
    ),
    Pairing(
        "mod_documents.documents",
        "public.hr_document",
        renames={"state": "status"},
        constants={"type_version": 1},
        lookups={
            "library_id": ("document_library", "tenant_id", "library_id"),
            "type_code": ("document_type", "id", "type_code"),
            "folder_path": ("document_type", "id", "folder_path"),
        },
        note="library/type/folder resolve from enrolment (minted HR "
        "library, category-slug type codes, legacy file_path folders). "
        "sensitivity/handling_instructions stay MISSING: classification "
        "policy rulings for HR documents - never invented per row. "
        "state values verified against the module state set at rehearsal",
    ),
    *_generated(
        "mod_documents",
        (
            "document_libraries",
            "document_type_versions",
            "document_versions",
            "document_renditions",
            "document_classifications",
            "document_relations",
            "document_checkouts",
            "document_annotations",
            "document_access_grants",
            "document_acknowledgements",
            "document_events",
        ),
        "GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage",
    ),
    # forms (mod_forms): near 1:1 plural shapes
    Pairing("mod_forms.forms", "public.form"),
    Pairing(
        "mod_forms.form_versions",
        "public.form_version",
        renames={"settings": "settings_json"},
        fk_rewrites={"status": "form_version_status_by_legacy"},
    ),
    Pairing(
        "mod_forms.form_sections",
        "public.form_section",
        renames={"version_id": "form_version_id", "position": "sort_order"},
        computed={"key": "slug:title"},
        note="key slugified from title; tenant from the run extent",
    ),
    Pairing(
        "mod_forms.form_fields",
        "public.form_field",
        renames={
            "version_id": "form_version_id",
            "key": "field_key",
            "required": "is_required",
            "settings": "settings_json",
            "validation": "validation_json",
            "position": "sort_order",
        },
        fk_rewrites={"field_type": "form_field_type_by_legacy"},
        note="field_type is a closed total map (importer/status_maps.py): the Starter service runs FieldType(...) on "
        "the first answer to the form",
    ),
    Pairing(
        "mod_forms.form_field_options",
        "public.form_field_option",
        renames={"position": "sort_order", "active": "is_active"},
        note="tenant from the run extent",
    ),
    Pairing(
        "mod_forms.form_submissions",
        "public.form_submission",
        row_hash_columns=("request_fingerprint",),
        computed={"submission_key": "source_key"},
        fk_rewrites={"status": "form_submission_status_by_legacy"},
        note="submission_key is the stable legacy source key; request_fingerprint computes over the imported row; "
        "status is a closed map, VOIDED is a named refusal",
    ),
    Pairing(
        "mod_forms.form_answers",
        "public.form_answer",
        json_columns=("value_json",),
        fk_rewrites={"field_type_snapshot": "form_answer_field_type_by_legacy"},
        note="field_type_snapshot is a closed map (the field-type words); legacy answers include bare text JSON "
        "scalars, re-encoded for the json column",
    ),
    *_generated(
        "mod_inbox",
        ("conversations", "messages", "conversation_read_states", "message_transport_refs"),
        "GENERATED post-flip: legacy email_delivery is kernel-outbox evidence, not inbox state",
    ),
    *_generated(
        "mod_timers",
        ("timers", "timer_acceptances", "timer_rejections"),
        "GENERATED post-flip: timers are live scheduling state, re-armed by owners at the flip",
    ),
    Pairing(
        "mod_workflow.workflow_executions",
        "public.workflow_execution",
        row_hash_columns=("definition_digest", "request_fingerprint"),
        renames={
            "definition_version_ref": "rule_id",
            "subject_ref": "entity_id",
            "source_event_id": "execution_id",
        },
        fk_rewrites={"status": "workflow_status_by_legacy"},
        note="definition_digest/request_fingerprint compute over the "
        "imported row; tenant/source_owner from the run extent; only "
        "executions live at the flip enrol (drain-first ruling)",
    ),
    *_generated(
        "mod_workflow",
        ("workflow_checkpoints", "workflow_repairs"),
        "GENERATED: checkpoints only for executions live at the flip (drain-first ruling)",
    ),
)

ALL_WAVE_PAIRINGS: Final = WAVE3_PAIRINGS + WAVE4_PAIRINGS + WAVE56_PAIRINGS


def build_specs(
    pairings: Sequence[Pairing],
    source_columns: Mapping[str, Sequence[str]],
    destination_tables: Mapping[str, object],
) -> tuple[tuple[TransformSpec, ...], tuple[Pairing, ...]]:
    """Same contract as wave2.build_wave2_specs, for any pairing set."""

    specs: list[TransformSpec] = []
    generated: list[Pairing] = []
    for pairing in pairings:
        if pairing.source is None:
            generated.append(pairing)
            continue
        specs.append(
            build_spec(
                source_table=pairing.source,
                destination_table=pairing.destination,
                source_columns=source_columns[pairing.source],
                destination_columns=destination_columns_from_table(destination_tables[pairing.destination]),
                renames=pairing.renames,
                constants=pairing.constants,
                fk_rewrites=pairing.fk_rewrites,
                lookups=pairing.lookups,
                computed=pairing.computed,
                row_hash_columns=pairing.row_hash_columns,
                null_fallbacks=pairing.null_fallbacks,
                deferred=pairing.deferred,
                json_columns=pairing.json_columns,
                sub_origin=pairing.sub_origin,
                sub_customer_ref=pairing.sub_customer_ref,
                source_row_refusal=pairing.source_row_refusal,
                source_order=pairing.source_order,
                history_cutoff=pairing.history_cutoff,
                unique_winner=pairing.unique_winner,
                soft_parents=pairing.soft_parents,
                require_columns=pairing.require_columns,
            )
        )
    return tuple(specs), tuple(generated)


__all__ = [
    "ALL_WAVE_PAIRINGS",
    "WAVE3_PAIRINGS",
    "WAVE4_PAIRINGS",
    "WAVE56_PAIRINGS",
    "build_specs",
]
