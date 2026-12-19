# Wave-3 transform specs - finance core

Generated from `src/erp_v2/importer/waves36.py` against the real
legacy census and released module models. Same reading rules as mapping-wave2.md.

## public.account -> mod_accounting.accounts
- executable: True; mapped: 11; missing: none
- residue (13): created_by_user_id, default_currency_code, deferral_pair_account_id, is_budgetable, is_cash_equivalent, is_deferral, is_financial_instrument, is_multi_currency, is_posting_allowed, is_reconciliation_required, search_terms, subledger_type, updated_by_user_id

## public.account_category -> mod_accounting.account_categories
- executable: True; mapped: 8; missing: none
- residue (4): display_order, financial_statement_line_id, hierarchy_level, parent_category_id

## public.fiscal_year -> mod_accounting.fiscal_years
- executable: True; mapped: 7; missing: none
- residue (5): closed_at, closed_by_user_id, is_adjustment_year, is_closed, retained_earnings_account_id

## public.fiscal_period -> mod_accounting.fiscal_periods
- executable: True; mapped: 9; missing: none
- residue (8): hard_closed_at, hard_closed_by_user_id, is_adjustment_period, is_closing_period, last_reopen_session_id, reopen_count, soft_closed_at, soft_closed_by_user_id

## public.coa_segment_definition -> mod_accounting.accounting_dimensions
- executable: True; mapped: 5; missing: none
- residue (5): code_length, code_position_start, display_order, is_required, separator

## public.coa_segment_value -> mod_accounting.accounting_dimension_values
- executable: True; mapped: 7; missing: none
- residue (1): parent_segment_value_id

## public.journal_entry -> mod_accounting.journal_entries
- executable: True; mapped: 23; missing: none
- residue (15): approval_request_id, approved_at, approved_by_user_id, auto_reverse_date, correlation_id, created_by_user_id, exchange_rate_type_id, intercompany_org_id, is_intercompany, is_reversal, matching_journal_id, posting_batch_id, source_module, submitted_at, submitted_by_user_id

## public.journal_entry_line -> mod_accounting.journal_lines
- executable: True; mapped: 10; missing: none
- residue (7): business_unit_id, cost_center_id, currency_code, exchange_rate, project_id, reconciliation_id, segment_id

## public.posted_ledger_line -> mod_accounting.posted_ledger_lines
- executable: True; mapped: 21; missing: none
- residue (8): business_unit_id, correlation_id, cost_center_id, posting_batch_id, posting_year, project_id, segment_id, source_module

## public.bank_directory -> mod_banking.bank_institutions
- executable: True; mapped: 3 (+ status); missing: none
- status comes from v1 `is_active` through the closed map `active_retired_status_by_active_flag` (true `active`, false `retired`, NULL or anything else a named refusal `transform_queue:active_flag_unmapped`); it is no longer the constant `active` (importer small fixes 7)
- residue (3): aliases, nibss_code, sort_code_prefix

## public.bank_accounts -> mod_banking.bank_accounts
- executable: True; mapped: 12; missing: none
- residue (27): allow_overdraft, bank_name, branch_code, branch_name, contact_email, contact_name, contact_phone, created_by, iban, is_primary, last_reconciled_balance, last_reconciled_date, last_statement_balance, last_statement_date, mono_account_id, mono_last_ingest_at, mono_last_sync_error, mono_last_synced_at, mono_last_transaction_date, mono_last_transaction_sync_at, mono_link_failed, mono_sync_buffer_days, mono_sync_from_date, mono_transaction_sync_status ...

## public.bank_statements -> mod_banking.bank_statements
- executable: True; mapped: 16; missing: none
- residue (8): import_filename, import_source, imported_by, notes, statement_date, statement_number, unmatched_lines, updated_at

## public.bank_statement_lines -> mod_banking.bank_statement_lines
- executable: True; mapped: 13; missing: none
- residue (14): bank_category, bank_code, categorization_status, check_number, matched_by, notes, payee_payer, raw_data, running_balance, suggested_account_id, suggested_confidence, suggested_match_reason, suggested_rule_id, transaction_id

## public.supplier_invoice -> mod_payables.supplier_invoices
- executable: True; mapped: 15; missing: none
- residue (33): amount_paid, approval_request_id, approved_by_user_id, auto_create_inventory_receipt, balance_due, comments, correlation_id, created_by_user_id, due_date, exchange_rate_type_id, functional_currency_amount, intercompany_org_id, inventory_receipt_mode, invoice_type, is_intercompany, is_prepayment, journal_entry_id, posted_at, posted_by_user_id, posting_batch_id, posting_status, prepayment_applied, purpose, stamp_duty_amount ...
- B-3: `subtotal`, `tax_amount` and `total_amount` land through the `supplier_invoice_transforms` lookup map (the
  legacy value unchanged unless a ruled transform applies; see "Importer transforms (B-3)" below), so the three
  source columns are consumed by that map and appear in the residue count above (they are not dropped).

## public.supplier_invoice_line -> mod_payables.supplier_invoice_lines
- executable: True; mapped: 8; missing: none
- residue (18): asset_account_id, asset_category_id, auto_receipt_transaction_id, capitalize_flag, cost_center_id, created_asset_id, expense_account_id, goods_receipt_line_id, item_id, line_amount, po_line_id, project_id, receipt_auto_generate_serials, receipt_reference, receipt_serial_numbers, receipt_warehouse_id, segment_id, tax_amount
- B-3: `posting_account_ref`, `tax_account_ref`, `line_amount` and `tax_amount` land through the
  `supplier_line_transforms` lookup map (`expense_account_id`, `line_amount` and `tax_amount` are consumed by it);
  `item_id` is provenance carried in the `T-ITEM-NONSTOCK` bridge line.

`tax_account_ref` is derived from `tax_code_id` by the `supplier_line_tax_accounts` enrolment map
(`erp_v2.importer.tax_accounts`, shared with the three verifiers). Two regimes, per invoice:

- Legacy-posted (the invoice journal has `gl.posted_ledger_line` rows; ledger lines are GL truth). The
  line follows what legacy posted: A1 split (the ledger debit on the snapshot tax account equals the tax,
  no other tax-code account is debited (the set is every tax code's paid/deferral account in the snapshot,
  not only the invoice's own), debits total the invoice; expense placement is not proved, and A1 invoices whose
  expense sits elsewhere are counted as `a1_expense_elsewhere` in the receipt) maps that account; A2 folded (no debit
  on any tax-code paid/deferral account, per expense account debit = line + tax) maps the line's own
  expense account (D1); A3 anything else lands the folded form and the verifiers refuse the invoice
  (`legacy_gl_tax_treatment_unrecognised`, Finance exceptions, with the A3 reason as the flag).
  - A1D (split through the legacy VAT-deferral journal): legacy posted a separate `gl.journal_entry` with
    `source_document_type = 'SUPPLIER_INVOICE_VAT_DEFERRAL'`, `source_document_id` = the invoice,
    `source_module = 'AP'`, status POSTED (amounts from its `gl.posted_ledger_line` rows only). With exactly one
    such journal, and the invoice journal alone not an A1, the combined NET map (debit - credit per account over both
    journals, AP control account excluded on the invoice-journal side only, zeros dropped) must show: every taxed line splits, each split account's
    net = its mapped tax, no other tax-code account with a net, nets sum to the invoice total, none negative. The
    ref is the split account (as A1); `a1d_expense_elsewhere` counts placement differences. An A1 invoice that also
    has a deferral journal is A3 `deferral_on_split_invoice`; two or more are A3 `deferral_journal_multiple` (never
    summed); otherwise A3 `deferral_amount_mismatch` (a split-account net differs from its tax),
    `invoice_lines_exceed_header` (the lines sum to more than the header subtotal while the combined ledger equals the
    header total) or `deferral_combined_unbalanced`. An invoice with a deferral journal is never A2. A deferral journal that is not
    POSTED is ignored and counted as `deferral_journal_not_posted`. The receipt also carries `a3_reasons` and the
    informational `untaxed_with_deferral`. An unposted taxed invoice with a POSTED deferral journal keeps its B class
    but is counted as `deferral_on_unposted_invoice` (that journal is already in the v2 ledger, so B1 would debit the
    deferral account twice) and the B1b verifier refuses it by that name.
- Not legacy-posted: legacy's current posting rule (`ap/posting/invoice.py`,
  `posting/tax.py:resolve_tax_posting_account_id`). B1 split (tax != 0, tax code of the invoice's
  organisation, type VAT/GST, `tax.tax_code.tax_paid_account_id` set) maps the paid account's
  `gl.account.deferral_pair_account_id` when set (D4), else the paid account; B2 folded maps the line's
  expense account (D1).
- Untaxed lines are NULL. A referenced tax code or account row that is absent refuses the map by name.

### Importer transforms (B-3, `erp_v2.importer.transforms`)

Five Michael-ruled transforms act on the v2 subledger documents (never on the legacy GL), each a pure function with a
receipt count and its own bridge line (rule id, legacy and v2 amounts, delta). Every invoice lands in exactly one
bucket, so `legacy = carried + transformed + queued` (receipt `transforms.partition`).

| Rule | Applies to | Effect |
|---|---|---|
| `T-EXP-LEGACY` | legacy-posted A1/A1D with `expense_elsewhere` | the line's `posting_account_ref` is the legacy GL account the ledger debited, only where the mapping is unambiguous (one expense account, or own-account groups pair one-to-one with legacy debits by distinct sums); else the lines keep their accounts and the invoice is queued (`expense_elsewhere_ambiguous`; it still lands) |
| `T-ROUND-2DP` | any invoice with a >2 dp amount | half-even to 2 dp per amount; the residue goes on the largest line; a line moving by 0.01 or more queues the invoice |
| `T-ITEM-NONSTOCK` | item-linked lines | land as plain expense lines; the item id is provenance in the bridge line (the verifiers' `source_item_link` acceptance is B-1) |
| `T-EXP-FALLBACK` | a line with no expense account | lands on `import.fallback_expense_account` |
| `T-UNPOSTED-CORRECT` (D-M2) | never-posted invoices (DRAFT/SUBMITTED/APPROVED, no ledger lines) | VAT lines on the split account which must be 1455; a WHT-type tax removed from the line and the header so the total is the gross (the WHT is a payment-time fact, recorded in the bridge line); a taxed line without a valid code, an expense on a control or tax-role account, or a deferral journal already in the v2 ledger queues the invoice; no folded form lands |

`import.fallback_expense_account` is a REQUIRED declared input (Finance F-1, `--import-params-json`): `execute`
refuses, dry-run and apply, before any write when it is missing or is not, in the DESTINATION `mod_accounting` chart, an
account of the run's tenant that is active, posting-allowed, of expense class, and neither a control account
(2000/2040/1410) nor a tax-role code (1455/1440). A queued invoice is not landed: its header and every line
are named row exceptions `transform_queue:<reason>`, so the receipt is incomplete until Finance resolves it.

**Parity.** Before B-3 a NULL-expense line never landed (`posting_account_ref` is required). The dest6 parity oracle
is dest6 plus the declared NET deltas in the receipt, which can be negative:
`declared_written_delta_lines` = NULL-expense lines landed (fallback or legacy GL account) minus the lines dest6 landed
that a queued, not-landed invoice no longer lands; `declared_written_delta_headers` = minus the newly not-landed
headers. `changed_header_values` counts landed headers whose values change (WHT removal, rounding), itemised in the
side file. The partition universe is every source header id (line-less invoices included) and the source line count.
Since B-13 the default is `import.unposted_wht` = `queue`: an unposted invoice with a WHT line is NOT landed and is
queued as `unposted_wht_line` (register class E04, H-DOC). Only with `import.unposted_wht` = `remove` (the old D-M2
rule, recorded in the manifest binding that the verifiers re-derive from) is the WHT removed to gross, the invoice
landed and also queued (`wht_payment_fact_pending`) until the a6 WHT table carries the fact; rounding rounds the tax first and derives the subtotal from the 2-dp total, and
`total_mismatch_after_transform` is counted in the queue. The itemised bridge is the
mode-600 side file `<receipt>.transforms.json` (sha256 in the receipt).

**Transform manifest and the verifier gate.** The itemised file's `landed` section, `binding` (snapshot sha256) and
`fallback_account` are the manifest the B1b, settled and unpaid verifiers read (`--transform-manifest PATH`,
`--transform-manifest-sha256` = the import receipt's `itemised_sha256`, `--import-params-json` = the declared
fallback). Receipt and manifest use ONE digest, `canonical_digest` over the whole body. The manifest is evidence, not
authority: each verifier RE-DERIVES the invoice with the pure `transform_invoice` from the snapshot (header, lines,
tax-code and account rows, GL, items) and the declared fallback, and requires manifest == re-derived == destination, so
a forged or edited manifest cannot launder a difference (every rule precondition is re-run: WITHHOLDING-type only,
rounding under a cent, the declared fallback, the legacy GL mapping, items link-only). The snapshot sha in the
binding must equal the verifier's. `T-ROUND-2DP` fixes `source_amount_scale` through `WaiverGate(transform=)`: no
waiver is needed and `waiver_not_needed` does not trip. Transforms and Finance waivers are recorded separately in the
evidence fingerprint. The owner admission (unpaid and settled) receives the LANDED subtotal, tax and total, with the
source values kept as provenance in the facts fingerprint; the payment schedule lands at the transformed total.

VAT is cash basis; deferred input VAT is released on payment by the B3 extension (follow-up, not here).
Supplier credit-note lines are GENERATED by the payables service (legacy credit notes of invoice type are split
at rehearsal), not imported: 0 imported rows, so `tax_account_ref` is not mapped for them.

## public.supplier_payment -> mod_payables.settlement_observations
- executable: True; mapped: 6; missing: none
- residue (25): approval_request_id, approved_at, approved_by_user_id, bank_account_id, bank_reconciliation_id, correlation_id, created_by_user_id, exchange_rate, functional_currency_amount, gross_amount, journal_entry_id, payment_batch_id, payment_method, payment_number, posted_at, posted_by_user_id, posting_batch_id, reference, remittance_advice_sent, remittance_sent_at, status, supplier_id, updated_at, withholding_tax_amount ...

## public.payment_intent -> mod_payments.payment_intents
- executable: True; mapped: 11; missing: none
- residue (21): authorization_url, bank_account_id, customer_payment_id, direction, email, fee_amount, fee_journal_id, gateway_response, intent_metadata, last_poll_error, paystack_access_code, paystack_transaction_id, poll_count, recipient_account_name, recipient_account_number, recipient_bank_code, source_id, source_type, transfer_code, transfer_recipient_code, unresolved_since

## public.customer_payment -> mod_payments.payment_confirmations
- executable: True; mapped: 9; missing: none
- residue (24): bank_account_id, bank_reconciliation_id, correlation_id, created_by_user_id, customer_id, description, dotmac_sub_id, dotmac_sub_receipt_number, erpnext_id, exchange_rate, functional_currency_amount, gross_amount, journal_entry_id, last_synced_at, payment_number, posted_at, posted_by_user_id, posting_batch_id, splynx_id, splynx_receipt_number, status, wht_amount, wht_certificate_number, wht_code_id

## public.expense_category -> mod_expenses.expense_categories
- executable: True; mapped: 10; missing: none
- residue (1): expense_account_id

## public.expense_claim -> mod_expenses.expense_claims
- executable: True; mapped: 15; missing: none
- residue (19): advance_adjusted, approved_on, approver_id, cash_advance_id, cost_center_id, net_payable_amount, paid_on, payment_reference, project_id, recipient_account_number, recipient_bank_code, recipient_bank_name, recipient_name, rejection_reason, requested_approver_id, supplier_invoice_id, task_id, ticket_id, vehicle_id

## public.expense_claim_item -> mod_expenses.expense_claim_lines
- executable: True; mapped: 12; missing: none
- residue (8): cost_center_id, distance_km, expense_account_id, is_travel_expense, receipt_number, receipt_url, travel_from, travel_to

## public.expense_limit_rule -> mod_expenses.expense_policies
- executable: True; mapped: 10; missing: none
- residue (13): action_config, action_type, block_count, custom_period_days, dimension_filters, evaluation_count, is_active, limit_amount, period_type, priority, scope_id, scope_type, trigger_count

## public.expense_limit_evaluation -> mod_expenses.expense_policy_evaluations
- executable: True; mapped: 10; missing: none
- residue (5): context_data, evaluated_by_id, period_spent_amount, result_message, rule_code

## public.expense_claim_action -> mod_expenses.expense_lifecycle_events
- executable: False; mapped: 6; missing: ['actor_reference']
- residue (2): action_key, action_type

## public.expense_entry -> mod_expenses.expense_requests
- executable: False; mapped: 12; missing: ['needed_by']
- residue (20): approved_at, approved_by, business_unit_id, cost_center_id, expense_account_id, expense_date, journal_entry_id, payee, payment_account_id, payment_method, posted_at, posted_by, project_id, receipt_reference, submitted_by, task_id, tax_amount, tax_code_id, ticket_id, updated_by

## public.purchase_requisition -> mod_procurement.purchase_requisitions
- executable: True; mapped: 10; missing: none
- residue (9): approval_request_id, approved_by_user_id, budget_verified, budget_verified_at, budget_verified_by_id, created_by_user_id, department_id, material_request_id, plan_item_id

## public.purchase_requisition_line -> mod_procurement.purchase_requisition_lines
- executable: True; mapped: 10; missing: none
- residue (3): delivery_date, expense_account_id, project_id

## public.request_for_quotation -> mod_procurement.sourcing_events
- executable: True; mapped: 11; missing: none
- residue (3): plan_item_id, requisition_id, terms_and_conditions

## public.rfq_invitation -> mod_procurement.sourcing_invitations
- executable: True; mapped: 4; missing: none
- residue (2): responded, response_date

## public.quotation_response -> mod_procurement.bid_submissions
- executable: True; mapped: 12; missing: none
- residue (2): notes, response_date

## public.quotation_response_line -> mod_procurement.bid_lines
- executable: True; mapped: 8; missing: none
- residue (1): delivery_date

## public.bid_evaluation -> mod_procurement.bid_evaluations
- executable: True; mapped: 7; missing: none
- residue (4): approval_request_id, approved_by_user_id, evaluation_report, recommended_supplier_id

## public.purchase_order -> mod_procurement.purchase_orders
- executable: True; mapped: 15; missing: none
- residue (13): amendment_reason, amendment_version, approval_request_id, approved_by_user_id, budget_id, commitment_journal_entry_id, correlation_id, created_by_user_id, exchange_rate, is_amendment, original_po_id, shipping_address, variation_id

## public.purchase_order_line -> mod_procurement.purchase_order_lines

Execution also depends on `mod_inventory.items`: the `inventory_item` enrolment
map reads imported `base_uom` and caches it on first use. The importer orders this
producer before purchase-order lines even though `item_ref` has no physical FK.
If the item producer is blocked, consumers are parent-blocked; an absent item
reference remains a named `unit` lookup exception, with no invented unit.

- executable: True; mapped: 12; missing: none
- residue (7): asset_account_id, delivery_date, expense_account_id, project_id, quantity_invoiced, segment_id, tax_code_id

## public.goods_receipt -> mod_procurement.receipt_observations
- executable: True; mapped: 6; missing: none
- residue (6): notes, receipt_number, received_by_user_id, status, supplier_id, warehouse_id

## public.approval_request -> mod_approvals.approval_requests
- executable: True; mapped: 8; missing: none
- residue (8): correlation_id, document_amount, document_currency_code, document_reference, final_approver_user_id, notes, requested_at, workflow_id

## public.approval_decision -> mod_approvals.approval_decisions
- executable: True; mapped: 7; missing: none
- residue (3): comments, delegated_from_user_id, ip_address

## public.approval_workflow -> mod_approvals.approval_policies
- executable: True; mapped: 6; missing: none
- residue (6): description, document_type, is_active, threshold_amount, threshold_currency_code, workflow_name

## public.asset -> mod_assets.assets (importer fix 7: the register WITHOUT values)
- executable: True; missing: none (kind, condition, serial_number and tag come from enrolment maps, source_ref is computed;
  the mapped and residue counts are regenerated by the census, not hand-counted here)
- the register record: code (asset_number), name, description, kind (the v1 category code), state, condition, serial
  number, tag (v1 barcode), manufacturer, model, acquired_on, location_id, created_at, updated_at. Ids are kept
- state: closed map `asset_state_by_legacy` (unchanged): IN_USE and FULLY_DEPRECIATED in_service, NOT_IN_USE and
  IN_STORE registered, FAULTY and UNDER_REPAIR out_of_service, RETIRED retired; unknown, lower-case and NULL words are
  named refusals (`asset_state_unmapped`)
- serial number and tag come from the `asset_register_basis` map (`importer/asset_register.py`): the value is trimmed, a
  blank lands as absent, and a value that two LANDING assets share (compared without regard to case) is withheld from
  both and counted, because identity is not decided: the assets still land. A blank or over-long code or name is a
  named refusal (`asset_code_unusable`, `asset_name_unusable`)
- location_id lands as v1's id; v2 has no location table until Starter people 0.1.0a3 (grades and locations), so the
  site has no name yet: counted (`asset_location_reference_without_site`)
- **No value lands.** Cost, depreciation, impairment, revaluation, book value, residual value, life, method, start date
  and currency are finance-owned (`mod_finance.asset_books`) and come later from Finance's signed list. They are not
  mapped, not refused and not dropped: each asset that holds a figure or a depreciation start date is COUNTED as
  `asset_values_waiting_for_signed_list` (over every source asset, a refused one included) and
  `asset_cost_missing_waiting_for_signed_list` counts assets with no cost figure at all. The books, depreciation lines,
  accounting events and consequences stay GENERATED (no source): no row is created. A register entry with no book is the
  "held, no values yet" state: the depreciation run reads books only, so it can never be charged
- counted conditions (census assumptions and gate families `assumption:<code>`, source `public.asset`, destination
  `mod_assets.assets`): `asset_values_waiting_for_signed_list`, `asset_cost_missing_waiting_for_signed_list`,
  `asset_serial_withheld_duplicate`, `asset_tag_withheld_duplicate`, `asset_location_reference_without_site`,
  `asset_parent_link_not_carried` (v2 has no component hierarchy), `asset_holder_without_active_assignment`,
  `asset_holder_differs_from_active_assignment` (v2 holds the holder only as an assignment; none is invented; an
  active assignment that is itself refused leaves no holder, so its asset counts as without one), and the merged
  states `asset_fully_depreciated_lands_in_service`, `asset_in_store_lands_registered`,
  `asset_under_repair_lands_out_of_service`. **The later book step must read v1's status word and the signed list,
  never the v2 state**: a fully depreciated asset lands `in_service`. Placeholder serials (`nil`, `n/a`, `na`, `none`,
  `null`, as v1 treats them) land as absent. The condition counts of ruling M2 are unchanged
- residue (hand-listed, expect the census to confirm): accumulated_depreciation, acquisition_cost, barcode, cash_generating_unit_id, category_id,
  cost_center_id, created_by_user_id, currency_code, current_depreciation_schedule_id, custodian_employee_id,
  depreciation_method, depreciation_start_date, disposal_date, disposal_gain_loss, disposal_proceeds,
  functional_currency_cost, impairment_loss, in_service_date, insurance_policy_number, insured_value,
  invoice_reference, is_component_parent, net_book_value, parent_asset_id, project_id, remaining_life_months,
  residual_value, revalued_amount, serial_number, source_document_id, source_type, supplier_id, useful_life_months,
  warranty_expiry_date. barcode and serial_number are residue only in the sense that they are read by the basis map, not
  by a column of their own; category_id is read by the kind map; custodian_employee_id by the holder counts. Everything
  else stays in the v1 archive (cost centre, project, supplier, source document, insurance, warranty, disposal figures
  and the value columns above)

## public.asset_assignment -> mod_assets.asset_assignments (importer fix 7: who holds it)
- executable: True; missing: none (ended_on comes from the `asset_assignment_basis` map);
  preceding_assignment_id is DEFERRED (set after all assignments landed)
- status: closed map `asset_assignment_status_by_legacy`: ISSUED active, RETURNED returned, TRANSFERRED transferred,
  LOST lost (unknown, lower-case and NULL words are named refusals, `asset_assignment_status_unmapped`); conditions on
  issue and return: closed map `asset_condition_by_legacy` (NEW new, GOOD good, FAIR fair, POOR poor, DAMAGED damaged;
  an unknown or lower-case word is a named refusal, `asset_assignment_condition_unmapped`; NULL passes)
- the current holder is the one active assignment of an asset. An asset with TWO active assignments has no single holder:
  both are refused by name (`asset_assignment_two_active_for_one_asset`), never one chosen; an active assignment that
  carries an end date contradicts itself and is refused (`asset_assignment_active_with_end_date`)
- ended_on is v1's returned_on. v1 sets no end date when it transfers an asset, so a closed assignment with no end date
  lands without one and is counted (`asset_assignment_closed_without_end_date`, source `public.asset_assignment`,
  destination `mod_assets.asset_assignments`); the successor's issue date is not copied into it
- expected_return_date lands as expected_return_on; transfer_from_assignment_id as preceding_assignment_id
- custodian_id is the employee's person id through `employee_party`. importer small fixes 7: soft parent `custodian_id`
  -> `parties`: v2 has no foreign key on the custodian and the column is NOT NULL, so an assignment whose custodian never
  landed as a party is refused by name (`foreign key parent absent in destination parties (soft_parent:custodian_id)`).
  The v2 asset has no custodian column: the asset itself is a separate row and still lands, without that holding
- residue (1): returned_on (read by the basis map)

## public.asset_disposal -> mod_assets.asset_disposals
- executable: True; mapped: 13; missing: none
- residue (13): accumulated_depreciation_at_disposal, buyer_name, cost_at_disposal, costs_of_disposal, disposal_proceeds, fiscal_period_id, gain_loss_on_disposal, insurance_claim_reference, insurance_proceeds, invoice_number, net_book_value_at_disposal, net_proceeds, trade_in_asset_id

## public.asset_lifecycle_event -> mod_assets.asset_lifecycle_events
- executable: True; mapped: 11; missing: none (importer fix 3: previous/new status now land as previous/new state through the asset state map)
- residue (8): actor_user_id, event_category, event_payload, new_owner_employee_id, previous_owner_employee_id, source_record_id, source_type, updated_at

## public.depreciation_run -> mod_finance.depreciation_runs (asset register review R-1: refused by name)
- not executable by design: `source_row_refusal` on `run_id`, reason `depreciation_run_not_migrated`. Every v1 run is a named
  refusal in the census and the gate, whatever its status. v2 computes runs from enrolled asset books, the lines of a v1
  run do not land, and the agreed figures replace them. No status map belongs on this pairing: a landed run would show an
  asset count and a total with no lines behind it
- `mod_finance.depreciation_runs` is in the reconciliation's value tables and must stay empty

## GENERATED / command-import destinations
- mod_accounting.journal_line_dimensions: GENERATED: dimension rows split from legacy line columns; period events from fiscal period state
- mod_accounting.posted_ledger_dimensions: GENERATED: dimension rows split from legacy line columns; period events from fiscal period state
- mod_accounting.period_events: GENERATED: dimension rows split from legacy line columns; period events from fiscal period state
- mod_banking.match_allocations: GENERATED: allocations are outputs of match decisions over cash observations (both GENERATED); legacy bank_statement_line_matches rows are r
- mod_banking.reconciliations: GENERATED: a module reconciliation binds one statement snapshot; legacy bank_reconciliations are per-account period reports with no statemen
- mod_banking.cash_account_observations: GENERATED: observations arrive via Integrator/adapters; policies are tenant config at enrolment
- mod_banking.match_policies: GENERATED: observations arrive via Integrator/adapters; policies are tenant config at enrolment
- mod_banking.match_decisions: GENERATED: observations arrive via Integrator/adapters; policies are tenant config at enrolment
- mod_payables.credit_notes: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payables.credit_note_lines: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payables.payment_obligations: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payables.liability_events: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payables.credit_applications: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payables.accounting_receipts: GENERATED/derived by payables service from imported invoices; legacy credit notes (invoice type) split at rehearsal
- mod_payments.payment_transfer_proofs: GENERATED: merchant context is enrolment config; proofs/qualifications are provider facts post-flip
- mod_payments.merchant_contexts: GENERATED: merchant context is enrolment config; proofs/qualifications are provider facts post-flip
- mod_payments.merchant_context_ends: GENERATED: merchant context is enrolment config; proofs/qualifications are provider facts post-flip
- mod_payments.provider_cash_qualifications: GENERATED: merchant context is enrolment config; proofs/qualifications are provider facts post-flip
- mod_expenses.expense_request_lines: GENERATED/split at rehearsal: lines and rules derive from legacy rows; receipts reference files-module ids
- mod_expenses.expense_policy_rules: GENERATED/split at rehearsal: lines and rules derive from legacy rows; receipts reference files-module ids
- mod_expenses.expense_receipts: GENERATED/split at rehearsal: lines and rules derive from legacy rows; receipts reference files-module ids
- mod_procurement.sourcing_event_lines: GENERATED: sourcing lines snapshot from requisition lines; evidence is digest-bound input
- mod_procurement.procurement_evidence: GENERATED: sourcing lines snapshot from requisition lines; evidence is digest-bound input
- mod_approvals.approval_withdrawals: GENERATED post-flip (no legacy withdrawal state)
- mod_assets.asset_maintenance: GENERATED post-flip: legacy asset_tracking_event rows are GPS/scan tracking observations (latitude/longitude/tracked_at), not maintenance re
- mod_finance.depreciation_lines: GENERATED: module lines are computed from enrolled asset books incl. the unimpaired-carrying shadow legacy never stored; legacy depreciation
- mod_finance.asset_books: GENERATED: books enrol per asset; consequences are balanced outputs of impairment/revaluation/depreciation events
- mod_finance.accounting_events: GENERATED: books enrol per asset; consequences are balanced outputs of impairment/revaluation/depreciation events
- mod_finance.accounting_consequences: GENERATED: books enrol per asset; consequences are balanced outputs of impairment/revaluation/depreciation events
- mod_finance.accounting_consequence_lines: GENERATED: books enrol per asset; consequences are balanced outputs of impairment/revaluation/depreciation events

## Unpaired module destinations
none

## Minted vehicle register entries (importer fix 3, ruling M3)

v2 requires an asset for every vehicle and v1 never linked them, so `--mint` creates one `mod_assets.assets` row per
vehicle that no asset matches by exact VIN (step `vehicle_assets`). These rows are NOT v1 fixed assets.

- **Exclusion marker:** `source_ref` starts with `legacy-vehicle:` (imported v1 assets carry `legacy:<schema>.asset:<id>`,
  so the two never overlap). `kind` is `VEHICLE` and `description` says the same in words.
- **Rule for the asset-values / books work:** create a book only for an asset whose id exists in v1 `fa.asset`. Exclude every
  `legacy-vehicle:` row unless Finance rules otherwise. Never take a cost from `vehicle.purchase_price`. The register tie is
  v1 assets + minted entries = v2 assets.
- **Counted in the receipt** (census assumptions, so each needs a ruling at the gate): `vehicle_asset_minted`,
  `vehicle_asset_condition_assumed_good`, `vehicle_asset_serial_withheld_duplicate_vin`, `vehicle_asset_not_owned` (LEASED,
  RENTED or unknown ownership: minted all the same), `vehicle_asset_disposed_as_retired`.
