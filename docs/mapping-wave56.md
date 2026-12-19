# Wave-5/6 transform specs - inventory, projects, satellites

Generated from `src/erp_v2/importer/waves36.py` against the real
legacy census and released module models. Same reading rules as mapping-wave2.md.

## public.item -> mod_inventory.items
- executable: True; mapped: 13; missing: none
- costing_method goes through the closed map `item_costing_method_by_legacy` (importer fix 5)
- residue (28): average_cost, barcode, category_id, cogs_account_id, default_supplier_id, inventory_account_id, is_purchaseable, is_saleable, is_taxable, item_type, last_purchase_cost, lead_time_days, list_price, manufacturer_part_number, maximum_stock, minimum_stock, purchase_uom, reorder_point, reorder_quantity, revenue_account_id, sales_uom, tax_code_id, track_inventory, track_serial_numbers ...

## public.warehouse -> mod_inventory.warehouses
- executable: True; mapped: 10; missing: none
- importer small fixes 7: v1 `is_receiving` -> `allows_receipts` and `is_shipping` -> `allows_issues` (v1 refuses a receipt
  when the first is false and an issue when the second is false; v2 enforces the same two switches), so a warehouse closed
  to receipts or issues stays closed instead of opening again with the default true
- residue (8): address, contact_email, contact_name, contact_phone, cost_center_id, is_consignment, is_transit, location_id

## public.inventory_lot -> mod_inventory.lots
- executable: True; mapped: 11; missing: none
- residue (6): allocation_reference, certificate_of_analysis, initial_quantity, is_active, purchase_order_id, supplier_id

## public.inventory_lot_balance -> mod_inventory.lot_balances
- executable: True; mapped: 7; missing: none
- residue (6): is_active, is_quarantined, qc_status, quantity_allocated, quantity_available, quarantine_reason

## public.inventory_serial -> mod_inventory.serials
- executable: True; mapped: 9; missing: none
- status goes through the closed map `serial_status_by_legacy` (importer fix 5)
- residue (3): is_active, location_id, notes

## public.inventory_transaction -> mod_inventory.stock_movements
- executable: True; missing: none (stock history PR 123; was blocked on `value_after`)
- `kind`, `quantity_delta`, `unit_cost`, `value_delta`, `quantity_after` and `value_after` are lookups into the enrolment
  map `stock_movement_basis` (key = the movement id), which judges every (item, warehouse) history as a whole in v1's own
  valuation order (`importer/stock_history.py`). Nothing is copied from v1's `quantity`, `quantity_before`,
  `quantity_after`, `unit_cost`, `total_cost` or `transaction_type`: the change is v1's quantity after minus before, a
  count sets the level, and the value is the replay's running value (goods in at the recorded cost, out at the recorded
  cost or the running average, never more than the value left, zero at zero quantity). `kind` follows the landed change
  through a closed map (no return, sale or opening kind exists in the module).
- every v1 movement lands or is named by id once. Refused by name: `stock_history_v1_on_hand_negative` and
  `stock_history_negative_after_count` (the whole history; both keep the census unproven), `stock_movement_no_change`,
  `stock_count_no_change`, `stock_transaction_type_unmapped`, `stock_movement_quantity_unusable`,
  `stock_movement_cost_unusable`, `stock_movement_date_unusable`.
- named lines are NOT mapped from v1: the mint step `stock_history_lines` adds at most one opening line and one cutover
  line per history (`kind` adjustment, `source_ref` `legacy-stock-line:<opening_line|cutover_line>:<item>:<warehouse>`).
- `movement_group_id` <- `transaction_id`, `occurred_at` <- `transaction_date`, `actor_ref` <- `created_by_user_id`;
  `source_ref` is computed as `legacy:<source table>:<key>`.
- residue: fiscal_period_id, journal_entry_id, location_id, reason_code, reference, source_document_id,
  source_document_line_id, source_document_type, to_location_id, to_warehouse_id, uom (the read-only columns above are
  consumed by the basis map and are not in the mapped set)

## public.inventory_serial_movement -> mod_inventory.movement_serials
- executable: True; mapped: 5; missing: none
- residue (9): created_by_user_id, from_location_id, from_warehouse_id, lot_id, movement_type, reason, to_location_id, to_warehouse_id, transaction_id

## public.stock_reservation -> mod_inventory.stock_reservations
- executable: True; mapped: 13; missing: none
- residue (7): priority, quantity_cancelled, reserved_at, reserved_by_user_id, source_id, source_line_id, source_type

## public.inventory_valuation -> mod_inventory.valuation_snapshots
- executable: True; mapped: 16; missing: none
- costing_method goes through the closed map `valuation_costing_method_by_legacy` (importer fix 5)
- residue (7): estimated_costs_to_complete, estimated_selling_costs, estimated_selling_price, fiscal_period_id, functional_currency_amount, uom, write_down_journal_entry_id

## public.project -> mod_projects.projects
- executable: True; mapped: 11 (start_date -> starts_at, end_date -> due_at, added by importer fix 5); missing: none
- status and priority go through the closed maps `project_status_by_legacy` / `project_priority_by_legacy`
- residue (13): actual_cost, budget_amount, budget_currency_code, business_unit_id, cost_center_id, customer_id, estimated_cost, is_capitalizable, percent_complete, project_manager_user_id, project_template_id, project_type, segment_id

## public.project_template -> mod_projects.project_templates
- executable: True; mapped: 5; missing: none
- residue (1): project_type

## public.project_template_task -> mod_projects.project_template_tasks
- executable: True; mapped: 6; missing: none
- residue (0): 

## public.project_template_task_dependency -> mod_projects.project_template_task_dependencies
- executable: True; mapped: 6; missing: none
- residue (0): 

## public.milestone -> mod_projects.project_tasks
- executable: True; mapped: 9; missing: none
- target_date lands as `due_at`: a date, stored at 00:00 UTC (the UTC session pin)
- status goes through the closed map `milestone_status_by_legacy` (importer fix 6): PENDING todo, ACHIEVED done, CANCELLED
  canceled; MISSED has no v2 meaning and is a named refusal (`project_milestone_status_unmapped`); priority is the
  constant `medium`
- residue (3): actual_date, linked_task_id, milestone_code

## public.task -> mod_projects.project_tasks (importer fix 6, plan 3.2)
- executable: True; mapped: 13 (+ effort_hours and completed_at from the `project_task_basis` map, + is_active default);
  missing: none; parent_task_id is DEFERRED (set after all tasks landed)
- status and priority go through the closed maps `task_status_by_legacy` / `task_priority_by_legacy`: OPEN todo,
  IN_PROGRESS in_progress, PENDING_REVIEW review, COMPLETED done, CANCELLED canceled, ON_HOLD blocked; LOW low, MEDIUM
  medium, HIGH high, URGENT urgent. Unknown, lower-case and NULL words are named refusals
  (`project_task_status_unmapped`, `project_task_priority_unmapped`)
- dates: start_date -> starts_at and due_date -> due_at, date only, stored as 00:00 UTC (the execute step pins the session
  to UTC); completed_at is the actual end date of a COMPLETED task at 00:00 UTC (the Starter service sets completed_at
  only for `done`); an end date on a task that is not COMPLETED is not carried and is counted
- effort_hours is the WHOLE-hour part of v1's estimated hours (v2 stores whole hours); a NULL estimate lands as 0 hours
  (v2 requires a value; no estimate and a zero estimate are the same in v2, and a milestone lands as 0 too); the
  fraction is never rounded silently: it is counted (`task_hours_fraction_kept_as_residue`) and the reconciliation reports the exact residue
- the whole source is judged before landing (`project_task_basis`, `importer/project_tasks.py`); each task is refused by
  name for: a parent in another project (`project_task_parent_other_project`; v2 ties a parent to its child by
  tenant, project and id), a parent that is not in the extract (`..._parent_missing`), a parent cycle or a task that is
  its own parent (`..._parent_cycle`), a parent that was itself refused (`..._parent_refused`, down the whole subtree),
  a blank or over-long title (`..._title_unusable`), negative, non-numeric or oversized hours (`..._hours_unusable`),
  and a task id that is also a milestone id (`..._id_collides_with_milestone`). A task whose project did not land is
  refused by the foreign key guard, never orphaned
- counted conditions (census assumptions and gate families `assumption:<code>`, source `public.task`, destination
  `mod_projects.project_tasks`): `task_hours_fraction_kept_as_residue`, `task_end_date_not_carried`,
  `task_done_without_end_date`
- residue (11): actual_end_date, actual_hours, actual_start_date, assigned_to_id, erpnext_id, estimated_hours,
  last_synced_at, progress_percent, task_code, ticket_id, updated_by_id. Task code, actual hours, percent done and the
  ticket link stay in the v1 archive; estimated_hours and actual_end_date are read by the basis map, assigned_to_id by
  the assignee pairing below. Comments and time entries have no v2 home. created_by_id is v1's person id (the party id)
  copied as an opaque reference
- ids: a task keeps its v1 id as the v2 id, so a task and a milestone could only clash on an identical UUID; that case
  is refused on the task side by name. Task codes and milestone codes are not carried (v2 has no code on a task)

## public.task -> mod_projects.project_task_assignees (importer fix 6, plan 3.2)
- executable: True; mapped: 7; missing: none; `require_columns = (assigned_to_id,)`
- one row per v1 task that has an assignee (v1 holds at most one); assignee_id goes through the existing
  employee-to-person map `employee_party` (an unknown employee is a named refusal); the row id is the task id
- a task without an assignee is out of scope, not a refusal: the census counts it in `not_applicable`
  (source = landed + not applicable + refused)
- the assignee row of a refused task is refused as a foreign key parent absent (named; no orphan row)
- soft parent `assignee_id` -> `parties`: v2 has no foreign key on the assignee, so a person who never landed as a party
  is refused by name (`foreign key parent absent in destination parties (soft_parent:assignee_id)`); the task still lands
- residue (18): everything but task_id, organization_id, project_id, assigned_to_id, created_at, updated_at

## public.ticket -> mod_tkt.tickets
- executable: True; mapped: 10; missing: none
- status and priority go through the closed maps `ticket_status_by_legacy` / `ticket_priority_by_legacy` (importer fix 5)
- residue (12): category_id, contact_address, contact_email, contact_phone, customer_id, opening_date, project_id, raised_by_email, raised_by_id, resolution, resolution_date, team_id

## public.ticket_comment -> mod_tkt.ticket_comments
- executable: True; mapped: 6 (+ is_internal from the `ticket_comment_basis` map); missing: none
- importer small fixes 7: v1 deletes a comment by setting `is_active` false (the column is NOT NULL, default true; the
  row stays). Such a comment is refused by name, `transform_queue:comment_deleted_in_v1`, one row each in the census and
  the gate; it never lands. A NULL (impossible in v1) is read as not deleted. The map reads only the two flags: no
  comment text reaches a reason or a count
- residue (5): action, comment_type, is_active, new_value, old_value (`is_active` is now judged by the map, not copied;
  `is_internal` is carried through the same map)

## public.hr_document -> mod_documents.documents
- executable: False; mapped: 9; missing: ['metadata', 'sensitivity', 'handling_instructions']
- residue (17): acknowledgment_deadline_days, applies_to_all_employees, applies_to_departments, category, content_hash, content_type, description, effective_date, expiry_date, extra_metadata, file_name, file_path, file_size_bytes, previous_version_id, requires_acknowledgment, updated_by, version

## public.form -> mod_forms.forms
- executable: True; mapped: 7; missing: none
- residue (2): owner_entity_id, owner_entity_type

## public.form_version -> mod_forms.form_versions
- executable: True; mapped: 8; missing: none
- residue (0): 

## public.form_section -> mod_forms.form_sections
- executable: True; mapped: 5; missing: none
- residue (0): 

## public.form_field -> mod_forms.form_fields
- executable: True; mapped: 11; missing: none
- field_type goes through the closed map `form_field_type_by_legacy` (importer fix 5)
- residue (5): is_filterable, placeholder, show_in_list, system_mapping, visibility_json

## public.form_field_option -> mod_forms.form_field_options
- executable: True; mapped: 6; missing: none
- residue (0): 

## public.form_submission -> mod_forms.form_submissions
- executable: True; mapped: 6; missing: none
- status goes through the closed map `form_submission_status_by_legacy` (VOIDED is a named refusal)
- residue (2): subject_type, submitted_by_email

## public.form_answer -> mod_forms.form_answers
- executable: True; mapped: 8; missing: none
- field_type_snapshot goes through the closed map `form_answer_field_type_by_legacy` (importer fix 5)
- residue (3): created_at, file_name, file_url

## public.workflow_execution -> mod_workflow.workflow_executions
- executable: True; mapped: 7; missing: none
- residue (11): duration_ms, entity_type, error_details, error_message, max_retries, result, retry_count, trigger_data, trigger_event, triggered_at, triggered_by

## GENERATED / command-import destinations
- mod_inventory.stock_balances: GENERATED: rebuildable projection from movements (parity-checked, never imported)
- mod_projects.project_task_dependencies: GENERATED/split from legacy task rows at rehearsal
- mod_projects.project_task_assignees: GENERATED/split from legacy task rows at rehearsal
- mod_analytics.metric_catalog_entries: GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip
- mod_analytics.metric_ingest_receipts: GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip
- mod_analytics.metric_observations: GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip
- mod_analytics.metric_points: GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip
- mod_analytics.metric_projection_rebuilds: GENERATED: metrics re-declared; observations rebuilt from authoritative module rows post-flip
- mod_aiops.ai_policies: GENERATED: coach prompts/context are e2 product code over the advisory protocol
- mod_aiops.ai_policy_versions: GENERATED: coach prompts/context are e2 product code over the advisory protocol
- mod_aiops.ai_operations: GENERATED: coach prompts/context are e2 product code over the advisory protocol
- mod_aiops.ai_execution_attempts: GENERATED: coach prompts/context are e2 product code over the advisory protocol
- mod_aiops.ai_insights: GENERATED: coach prompts/context are e2 product code over the advisory protocol
- mod_documents.document_libraries: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_type_versions: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_versions: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_renditions: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_classifications: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_relations: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_checkouts: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_annotations: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_access_grants: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_acknowledgements: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_documents.document_events: GENERATED/enrolment: libraries+types are config; versions/renditions derive from files storage
- mod_inbox.conversations: GENERATED post-flip: legacy email_delivery is kernel-outbox evidence, not inbox state
- mod_inbox.messages: GENERATED post-flip: legacy email_delivery is kernel-outbox evidence, not inbox state
- mod_inbox.conversation_read_states: GENERATED post-flip: legacy email_delivery is kernel-outbox evidence, not inbox state
- mod_inbox.message_transport_refs: GENERATED post-flip: legacy email_delivery is kernel-outbox evidence, not inbox state
- mod_timers.timers: GENERATED post-flip: timers are live scheduling state, re-armed by owners at the flip
- mod_timers.timer_acceptances: GENERATED post-flip: timers are live scheduling state, re-armed by owners at the flip
- mod_timers.timer_rejections: GENERATED post-flip: timers are live scheduling state, re-armed by owners at the flip
- mod_workflow.workflow_checkpoints: GENERATED: checkpoints only for executions live at the flip (drain-first ruling)
- mod_workflow.workflow_repairs: GENERATED: checkpoints only for executions live at the flip (drain-first ruling)

## Unpaired module destinations
none
