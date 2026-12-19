# Wave-4 transform specs - revenue

Generated from `src/erp_v2/importer/waves36.py` against the real
legacy census and released module models. Same reading rules as mapping-wave2.md.
The `public.quote` and `public.quote_line` sections below were edited by hand (2026-12-15) for the legacy-quote
status ruling; the rest is as generated. Regenerate from the code when the destination models move.

## public.customer -> mod_customers.customer_accounts
- executable: True; mapped: 7 (status added); missing: none
- importer small fixes 7: `status` comes from v1 `is_active` through the closed map `customer_status_by_active_flag`: true
  `ACTIVE`, false `SUSPENDED`. Never `PROSPECT` (the module default, which every customer used to land with) and never
  `CLOSED` (final; v1 deactivation is reversible). An inactive customer is never refused, because the AR opening needs the
  account (`customer_not_imported`); only a NULL flag (impossible in v1: NOT NULL) is a named refusal,
  `transform_queue:customer_active_flag_unmapped`. `credit_hold` is stored in v1 but never enforced and stays residue. The map
  alone does not stop invoicing a `SUSPENDED` customer in v2: that is an ERP v2 follow-up before AR goes live
- residue (38): ar_control_account_id, bank_details, billing_address, created_by_user_id, credit_hold, credit_limit, credit_terms_days, currency_code, customer_group_id, customer_type, default_revenue_account_id, default_tax_code_id, default_wht_code_id, dotmac_sub_id, dotmac_sub_metrics, dotmac_sub_reseller_id, erpnext_id, is_related_party, is_vat_exempt, is_wht_applicable, parent_customer_id, payment_terms_id, price_list_id ...

## public.customer -> mod_customers.customer_profiles
- executable: True; mapped: 5; missing: none
- residue (41): ar_control_account_id, bank_details, billing_address, created_by_user_id, credit_hold, credit_limit, credit_terms_days, currency_code, customer_code, customer_group_id, customer_type, default_revenue_account_id, default_tax_code_id, default_wht_code_id, dotmac_sub_id, dotmac_sub_metrics, dotmac_sub_reseller_id, erpnext_id, is_active, is_related_party, is_vat_exempt, is_wht_applicable, legal_name, parent_customer_id ...

## public.contract -> mod_agreements.agreements
- executable: True; mapped: 9; missing: none
- residue (15): approval_status, collectability_assessment, consideration_payable, contract_name, currency_code, financing_rate, has_commercial_substance, is_enforceable, modification_history, noncash_consideration, organization_id, significant_financing, terms_and_conditions, total_contract_value, variable_consideration

## public.quote -> mod_sales.quotes
- executable: True; mapped: 14; lookups: status (quote_status_by_legacy), lead_id, authored_by_label, tax_rate; constants: authored_by_kind, accepted_at (NULL)
- residue (19): accepted_at, contact_email, contact_name, converted_at, converted_to_invoice_id, converted_to_so_id, customer_id, exchange_rate, internal_notes, payment_terms_id, quote_date, quote_number, reference, rejection_reason, sent_by, status, terms_and_conditions, updated_by, viewed_at
- status (ruling 2026-12-15, "Open quotes move, closed kept as records"): closed total map `quote_status_by_legacy`
  keyed on quote id (`importer/legacy_quotes.py`). Counts above were derived by hand from the new spec.

  | v1 status | outcome |
  |---|---|
  | DRAFT, SENT, REJECTED, EXPIRED | land as lowercase draft, sent, rejected, expired |
  | VIEWED | lands as sent (`viewed_at` stays residue evidence) |
  | ACCEPTED (no converted_to_invoice_id / converted_to_so_id) | named refusal `legacy_quote_accepted_unconverted_evidence_only` (the census of accepted-but-unconverted quotes; re-quoting them is a later business step, not built here). Scope: the Sub customer-reference refusal runs before the status lookup, so ACCEPTED quotes of Sub-tagged customers are refused as Sub-customer references and are NOT in this census (whether they are in scope is Michael's decision; order unchanged) |
  | ACCEPTED (converted ids set) | named refusal `legacy_quote_accepted_converted_evidence_only` |
  | CONVERTED | named refusal `legacy_quote_converted_evidence_only` |
  | VOID | named refusal `legacy_quote_void_evidence_only` |
  | anything else, or NULL | named refusal `legacy_quote_status_unknown` (never passed through) |

  Refusals are `transform_queue:<reason>` exceptions, itemised by key in the existing exception evidence. No
  accepted_at / accepted_by_* / accepted_event_id / snapshot / handoff value is ever written (accepted_at is a NULL
  constant; the rest have no source). Reconciliation: rows read = rows written + named refusals
  (+ any other exception rows, reported separately). The execute receipt carries a `legacy_quotes` section, built
  by `legacy_quotes.receipt_section` per quote spec: read, written, named refusals, other exception rows, counts and
  key digests by reason, `balanced` / `fully_named`, and the accepted-unconverted census (count and keys sha256; the
  itemised keys are in the receipt `exceptions`). `equation_proven` means: this was an apply (`applied`) AND both
  quote specs reported (`missing_specs` empty) AND no destination reported twice (`duplicate_specs` empty; the first
  report is kept, a repeat is flagged, never overwritten) AND every spec is `balanced`. It does not require
  `fully_named`: other exceptions are allowed by the equation and stay visible per spec. `in_scope` is false when no
  quote spec ran (read it first; `equation_proven` is then false too). Caveat: on a dry run `written` is read minus
  exception keys, so `balanced` holds by construction, which is why `equation_proven` needs an apply. A row with
  both a named refusal and another exception counts once, as named (named refusal wins); the current specs cannot
  produce both, because status is the first lookup. `complete` stays false while refusals exist, like the other
  by-design families.
  `ar.sales_order` has no pairing; `converted_to_so_id` is evidence only (separate ruling needed).

## public.quote_line -> mod_sales.quote_lines
- executable: True; mapped: 9; missing: none; rewrites: quote_id (quote_line_parent); computed: gross_amount
- residue (7): cost_center_id, discount_percent, item_code, project_id, revenue_account_id, tax_code_id, unit_of_measure
- Lines of quotes refused by status are named refusals `transform_queue:legacy_quote_line_of_<quote reason>` (via
  the `quote_line_parent` rewrite map), so those never land as orphan foreign-key failures.
- Not covered: lines of an OPEN quote that itself fails (no lead, mixed tax rate, no user label, a destination
  check). `quote_id` is an fk_rewrite column, so the preloaded FK guard for `fk_sales_quote_lines_quote` is off
  for this spec; those lines reach the database and end as an unnamed `destination rejected row
  (ForeignKeyViolation)` exception. They are still itemised and counted (`other_exception_rows`, `fully_named`
  false); nothing is lost. A PG test pins this.

> **Receipts change.** The quotes and quote_lines specs (lookups, constants, rewrites) and the enrolment map set
> changed, and so does every receipt's quote outcome (read, written, `exceptions_sha256`, and the new
> `legacy_quotes` section). There is no separate "transform hash" artifact in the code, and `plan.py` builds from
> `waves.py` TableMappings, which this change does not touch. Rehearsal evidence taken before this change must be
> re-run; do not compare quote counts or `exceptions_sha256` across it.

## GENERATED / command-import destinations
- mod_billing.settlement_earmarks: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.settlement_earmark_targets: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.settlement_earmark_effects: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_windows: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_window_admissions: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_window_seals: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.receivable_source_claims: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_receivable_bases: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_historical_discharge_claims: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.receivable_exposure_facts_v2: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_import_receipts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_cash_lots: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.opening_cash_effects: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.cash_source_claims: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.non_cash_credit_grants: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.non_cash_credit_effects: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.receivable_position_facts_v2: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.withholding_discharges: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.billing_accounts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.rated_obligations: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.documents: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.document_lines: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.document_events: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.confirmed_settlements: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.posting_groups: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.posting_effects: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.allocation_effects: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.applied_tax_snapshots: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.applied_fx_snapshots: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.party_tax_identity_snapshots: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.invoice_document_facts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.document_artifacts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.accounting_facts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.receivable_position_facts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_billing.receivable_exposure_facts: COMMAND-IMPORT: legacy invoice/invoice_line/customer_payment enter via opening-window commands (opening receivables/cash/discharges), never 
- mod_customers.customer_party_references: GENERATED: party link resolved against kernel Party import
- mod_agreements.agreement_events: GENERATED post-flip: legacy contract_amendment_workflow rows are HR sign-off chains (appraisee/appraiser/hod/hr_head columns - e2 appraisals
- mod_agreements.agreement_lines: GENERATED/split at rehearsal
- mod_agreements.agreement_approval_withdrawals: GENERATED/split at rehearsal
- mod_sales.pipelines: GENERATED: pipeline is enrolment config; no legacy lead estate in ERP
- mod_sales.pipeline_stages: GENERATED: pipeline is enrolment config; no legacy lead estate in ERP
- mod_sales.leads: GENERATED: pipeline is enrolment config; no legacy lead estate in ERP
- mod_sales.lead_origins: GENERATED: pipeline is enrolment config; no legacy lead estate in ERP
- mod_sales.quote_discount_revisions: GENERATED: pipeline is enrolment config; no legacy lead estate in ERP
- mod_coll.collection_policies: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_policy_versions: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_policy_steps: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_cases: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_case_exposures: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_case_transitions: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_step_attempts: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.payment_arrangements: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.payment_arrangement_exposures: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.payment_arrangement_installments: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.payment_arrangement_settlement_receipts: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_grace_grants: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_notice_requests: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_notice_receipts: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_action_requests: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_action_receipts: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_coll.collection_reconciliations: GENERATED: cases open post-flip from billing exposures; policy is enrolment config
- mod_party.party_roles: GENERATED at identity enrolment from kernel Party + employee/customer/supplier links
- mod_party.party_relationships: GENERATED at identity enrolment from kernel Party + employee/customer/supplier links
- mod_party.party_memberships: GENERATED at identity enrolment from kernel Party + employee/customer/supplier links
- mod_party.party_contact_points: GENERATED at identity enrolment from kernel Party + employee/customer/supplier links
- mod_party.party_external_references: GENERATED at identity enrolment from kernel Party + employee/customer/supplier links

## Unpaired module destinations
none
