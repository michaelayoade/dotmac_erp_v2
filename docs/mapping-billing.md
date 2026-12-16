# Billing opening-import design (wave 4)

Code: `src/erp_v2/importer/billing_opening.py`. Governed by the
billing freeze (no repair/backfill commands) and the register's
rulings: billing M1 gap plan for `dotmac-billing` runs Sub-first,
and ERP AR consumes the result rather than driving it.

## Shape

One translation per partition (billing account + currency):

- Legacy `invoice` rows become `OpeningReceivableItemV1`:
  original-document snapshot (seller/customer, subtotal/tax/grand as
  kernel Money), exact historical discharges from
  `invoice_payment_allocation`, and a residual in minor units.
- Customer payments with unallocated residual become
  `OpeningCashLotV1` with their allocation consumptions in order.
- Everything inexact or unprovable becomes a named blocker:
  inexact minor-unit money, missing payment for an allocation,
  over-allocation beyond the invoice total, currency mismatch,
  missing customer document snapshot.
- Collection evidence is honestly `unknown_unverified`: legacy ERP
  cannot prove verified service periods or due-date provenance, so
  `collectible_receivable_minor` stays 0 in manifest controls until
  product evidence exists. Automated collection therefore cannot
  start on migrated balances — by design, not by accident.
- **Sub-origin exclusion (F1).** ERP v2 is never the receivables
  authority for a Sub-originated record: Sub's own Billing owns those
  open items. Invoices (credit notes included) with
  `dotmac_sub_id IS NOT NULL` (blank string counts) get an `excluded`
  disposition with reason `sub_origin`, as do Sub-tagged payments whose
  allocations (if any) are all Sub-origin. An ERP-recorded payment that
  touches a Sub-origin invoice is a blocker for the exceptions review
  (per-allocation evidence in minor units); it is never split or
  re-attributed. An allocation to an invoice that is absent, void or
  blocked blocks its payment. Splynx-era rows (`splynx_id` set,
  `dotmac_sub_id` NULL) are blocked as `splynx_era_pending_ruling`
  (`SPLYNX_ERA_POLICY`, pending the M13 ruling). Required export
  fields, checked on every row (Sub-origin rows included) before
  classification: invoices carry `dotmac_sub_id`, `splynx_id` and
  `customer_dotmac_sub_id`; payments carry `dotmac_sub_id` and
  `splynx_id`. A row missing any is refused, so older exports must be
  re-exported. `customer_dotmac_sub_id` feeds a census only. Optional:
  `invoice_type` (CREDIT_NOTE). Payments are reconciled in the receipt
  census only; the manifest population lists invoices only. ERP cash
  in a partition with no ERP-native invoice is a named blocker. Receipts carry
  `sub_origin_exclusions` and a `census` that must balance per family
  (the run is refused otherwise). A wholly Sub-origin partition makes
  `billing-preflight` report `nothing_to_import` and exit 0.
- Void/draft invoices are excluded dispositions, counted in the
  manifest population; nothing is dropped silently.

## What the rehearsal still owes

1. Partition assignment: which legacy customers map to which
   billing account, and the customer document-snapshot source
   (Party import + document profile values).
2. The M1 gap list: any ERP AR behaviour the released billing
   contracts cannot represent goes back as a Starter extraction,
   never a local workaround (classification EXTRACT rule).
3. Capture binding: `OpeningCaptureV1` from the snapshot manifest
   (source sha, schema heads, cutoffs) — fields are wired in
   `build_manifest`; values come from the rehearsal runbook.
4. ~~Target fingerprints/watermarks (`OpeningTargetV1`) and the
   verifier round-trip~~ DONE 2026-11-08: `preflight_opening_import`
   (CLI `billing-preflight`) builds the manifest, binds
   `OpeningTargetV1` + migration authority, checks the module's
   fingerprint locally, and runs `preview_opening_account_import_v2`.
   With no signed-grant verifier injected the module itself reports
   `verifier_unavailable` and nothing is importable - execution
   still waits on ERP's trusted verifier composition (Sub-first) plus rehearsal/flip
   approvals. Preflight never executes.

Billing `0.1.0a11` publishes the Starter-native M1 verifier factory and
profile contracts (tag `dotmac-billing-v0.1.0a11`, commit
`8be175cc8bc470753e7edbc359f8415564c9f39f`). This assembly adopts its
`bi_0014_opening_variance_ledger` head with the existing tenant plane and
prerequisite bindings; kernel `0.1.0a107` satisfies its `>=0.1.0a105` floor.
ERP's trusted source, custody, grant, window, authorization, time,
revocation and target readers remain unwired. The default preview still
reports `verifier_unavailable` and `importable=False`; adoption alone
does not qualify rehearsal or activate imports. The 2026-10-12 Billing
freeze and no repair/backfill rule remain in force.

## Billing a14 and a15 (pin `dotmac-billing==0.1.0a15`, head `bi_0021_opening_late_items`)

- **a14 withholding release** (`bi_0020`, `release_withholding_component`, permission `billing.withholding.release`,
  default role `admin`): ERP never calls it (R9 owns Tax correction). Existing components read `released = 0`, so the
  cash requirement ERP sees does not change. No posting group or fact, so no GL mapping.
- **a15 opening late items** (`bi_0021`, fact V7, permission `billing.opening_late_item.record`, default role `admin`;
  ERP answers it from its own empty role `opening_late_item_recorder`, never `authorize_party`): ON since R8 PR-4b. A late
  debit or credit is recorded ONLY by the holdings `release` for 1400 (`holdings/late_adapter.py`), in the release's
  REPEATABLE READ transaction, together with its VAT (`holdings/late_vat.py`) and an evidence row. A window with
  `dual_control = 'on'` refuses (F-E). Reversal is unsupported in ERP (a mistaken item goes to the manual exceptions review).
  - **GL dispatch.** `opening_late_debit_recorded` and `opening_late_credit_applied` are `SKIP_LATE`: the mapper posts
    NOTHING (C3: the holding release already moved control against the holding) and SKIPs only when the fact is post-seal
    and its evidence row exists (else `BLOCKED late_vat_evidence_missing` / `v7_before_seal`); e2_0037 makes the same
    rule a database guard, so the runtime role cannot SKIP without the evidence. `opening_late_item_reversed` stays
    `BLOCKED v7_reversal_unsupported` and is never decoded.
  - **VAT (C2, C4).** The loader `vat-late-bases` (from `vat-extract --late-out`, sealed LATE.json, F7, once) loads each
    non-carried invoice remainder and each legacy credit note's 1455 share into three migration-role-only append-only
    tables (e2_0036, `app_user` reads). A debit creates its positions (origin `late`, D_k from the basis, `open_initial` =
    the debit amount) with version-0 `defer` movements and no journal. A credit absorbs `HALF_EVEN(share x amount /
    note total)` (CUMULATIVE rounding, so any split of a note works) of the note's 1455 per treatment (the credit that
    reaches the note's total takes the remainder; the cumulative never exceeds the note) as version-0 `credit_reduce`
    movements with NO journal, reduces the target's open amount, and when it closes the document posts one journal
    `late_item_vat_closeout` (Dr 1455 / Cr 1440) like a native credit. A debit's tax is checked EXACTLY: the grand
    total and the non-zero tax per treatment must equal the loaded basis (a snapshot's `treatment_code` and the basis
    treatment are both the `billing_gl.tax_accounts` keys). A credit's declared `source_total` must equal the loaded
    legacy note's total (`late_credit_source_total_differs`).
  - **C5.** `vat-tie` (also the `as_is_v1` check `vat_deferral_tie`): GL 1455 = sum R_k + carried bases with no VAT
    position (G2c, below) + late bases not yet admitted - credit-note debits not yet absorbed + named residue - AP input
    deferral.
  - **G2c carried bases.** `vat-extract --late-out` writes LATE.json v2: a `carried` section with one row per carried
    (legacy key, treatment): the GL 1455 `remainder` (the late-invoice rule: consistent = tax less derived reclass,
    inconsistent = the whole remaining on the first row), the `deferred` / E38 state `vat-opening` is meant to load and
    any Finance override sha. The extract refuses `carried_remainders_untied` unless the rows sum to the carried remaining
    its own GL tie already holds. ITEMS.json and the residue sha are byte-identical. Carried overrides follow the late
    rule: `override_difference_nonzero` / `override_key_incomplete` per (key, deferral account), so a real difference
    leaves the key E38 and in the manual exceptions review. `vat-late-bases apply` (generation 1) loads the rows into
    `erp_billing_vat_carried_bases` (e2_0038) in the same transaction, bound into the plan sha, and refuses
    `carried_bases_incomplete`, `carried_remainder_total_mismatch`, `carried_position_unexpected`,
    `carried_position_mismatch`, `vat_opening_not_applied` and `carried_override_difference_nonzero`. Order: T2
    `vat-opening`, then T4 `vat-late-bases`; `vat-opening apply` refuses `vat_opening_after_late_bases` once a load
    exists. `vat-tie` adds the sealed remainder of every carried row with no position (reported as a count and total,
    never per key), reports `override_drift` for carried overrides, and fails `vat_carried_bases_missing` for a
    pre-G2c load. After the flip a payment on such a document BLOCKs `vat_position_missing` and moves nothing.
  - **G2 override balance.** C5 carries NO term for an override. A `vat-late-bases override` may only re-attribute
    within its key: per (legacy key, deferral account) the overridden rows' sum of `deferred` must equal their sum of
    `remainder` (invoice) or of `journal_1455` (credit note), else `override_difference_nonzero`; every E38 row of a named
    key must be in the same plan (`override_key_incomplete`). Apply re-derives both inside its own transaction from the
    database rows. The debit and credit previews repeat the check from the basis rows (not from any counts) and refuse
    `late_override_difference_nonzero` before any write. `vat-late-bases plan --overrides O.json` previews an override
    and writes nothing (its sha is the one `override` takes); rows show `override_vs_basis` as information only. A real
    difference (misstatement) stays in the 1400 holding and goes to the manual exceptions review; Finance corrects the GL
    under the error policy. `vat-tie` reports `override_drift` and fails `vat_override_difference_nonzero` if an effective
    overridden key nets non-zero (loaded around the guard).
  - **Concurrency.** Document VAT state is serialised by an advisory lock (`vat_plan.vat_lock_key`): the mapper takes it in
    `load_doc`/`persist`; the release takes it on a dedicated connection BEFORE its snapshot (a lock taken inside a
    REPEATABLE READ transaction would be granted after the snapshot). Every release wait is bounded by `lock_timeout`
    (30s; the transaction and the dedicated connection): the mapper can hold the 1400 row lock across a page while it
    waits for a document lock the release's idle connection holds, a cycle PostgreSQL cannot detect, so the release
    gives up with the terminal `release_lock_timeout` (nothing recorded) and releases its locks.
- `reverse_opening_account_import` (and `_v2`) refuse `opening_import_has_late_items` once an account has any late
  item. The refusal is terminal: ERP never retries it (and calls neither function today).
- The prepayment holding refuses `prepayment_release_unavailable`: a late credit targets one open invoice.
- `get_open_item_tax_snapshots` now serves `imported_open_item` and `opening_late_item` documents; ERP does not call it
  yet. `vat_plan` blocks `opening_late_item` documents `vat_position_missing`, like imported ones.
- The restricted `erp_billing_opening_writer` gains no grant from a14/a15 (PG-tested).

## AR opening admission (AS-IS rework of #72): billing a13 contract (S9 composition)

Introduced at `dotmac-billing==0.1.0a13` (R1 + `bi_0018` + `bi_0019`, head `bi_0019_opening_dual_control`). The earlier a12
fallbacks are gone: every window provision passes `dual_control` explicitly.

a12/a13 bind ONE window to ONE complete `OpeningManifestV2`; every command carries the whole manifest and its
`partition` (customer x currency) only selects. `ar_opening_cli` runs census -> mint -> plan -> apply (provision as
app_admin, import every partition and seal as the restricted NOLOGIN `erp_billing_opening_writer` created by
`e2_0029`). The opening posts no GL.

### F6.5 apply: budget gate, outcomes, evidence and the F7 entry check (Billing a18 pin; a17 had no later migration, heads unchanged)

`apply` is hours long and irreversible at the seal, so it carries its own controls (`ar_opening_pause.py`):

- **Outcome and exit code (`receipt.outcome`, apply only).** `sealed` = 0, `holds_resolved` = 0 (`admit-holds`), `sealed_holds_pending` = 8, `hold_unresolvable` = 9, `refused` = 2, `budget_hold` = 4 (printed
  `paused (UNSEALED)`), `commit_uncertain` = 5 (printed `UNCERTAIN: reconcile`), `seal_unverified` = 5 (the seal
  COMMITTED but the DB check did not pass; printed `SEALED but UNVERIFIED: run status`; reconcile, never re-plan). The
  word "done" is retired for apply: exit 0 means sealed and nothing else. A killed run leaves an EMPTY receipt; that is
  incomplete evidence, never success. The other commands' refusal payloads are unchanged (no `outcome`). `plan` exits 3
  on blockers; `status` exits 6 (evidence defect) or 7 (`--require-f7`, not ready).
- **Committed-only evidence.** `admitted[]` holds this run's NEW commits and is appended only AFTER the partition's
  COMMIT. `in_flight` names the open partition (or `phase: seal`) with `status` `rolled_back` (the database reported the
  error before the commit finished) or `unknown` (lost connection at COMMIT, exit 5). An unknown outcome is settled from
  the DATABASE with `status` before any retry. After the `ON CONFLICT DO NOTHING` insert the persisted row is read back
  and must equal the expected window, plan, account, receipt and digest; a mismatch aborts the partition and never
  counts as progress. `sealed` is reported only after the seal COMMITS and the DB check below passes.
- **Resume SKIPS committed partitions; it never replays them.** A command rebuilt for an already-imported partition
  carries a moved cash target, and real a17 refuses it as a different request on the same idempotency key (hosted CI,
  run 49440160929). At the start of every run the committed set for (window, plan) is read from the ERP admissions and
  each row is matched against the LIVE Billing admission (`get_opening_window_admissions`): same receipt, the ERP
  idempotency key as `request_identity`, the stored ERP command digest as `request_digest`, this scope and window, and
  no live admission without an ERP row. Any mismatch refuses (`committed_admission_mismatch`); it is never a skip.
- **Progress sidecar.** `<receipt>.progress` (JSONL, 0600, O_APPEND, **O_EXCL: one per run**, fsync per line, written
  after the COMMIT) holds `run_started`, `setup_done`, one `partition` line per NEW commit (monotonic start/end, units
  = lines + receipts) and every budget `decision`. A reused receipt path refuses `progress_sidecar_exists`. EVERY
  existing `*.progress` in the receipts directory (plus `--prior-progress`) is read as prior evidence. A run refuses
  `prior_progress_missing` when more than one committed account appears in no log (one is allowed: a kill between
  COMMIT and the log write). A sidecar moved off the host with no committed gap is the one residual: the database
  cannot hold a decision without a migration.
- **Budget gate (in process, no pause-and-exit).** Typed `--budget-seconds`, `--held-count`, `--held-cost-seconds`,
  `--seal-floor-seconds` (default 780) are bound into the receipt. **Hard floors no flag lowers:** seal floor >= 780 s,
  held cost >= 34 s, budget <= 36,000 s (a higher budget needs `--override-approval-id`). The decision points are:
  the START of every run when anything is already committed (a stale earlier `continue` is never trusted), the first
  time the DB total reaches N = 20, every 100 new commits, and ALWAYS before the seal (a short plan or final segment is
  checked too). Over budget = `budget_hold`, UNSEALED, durable and sticky: a same-plan restart refuses
  `budget_hold_recorded` before any write.
- **How strongly the budget is bound (do not read more into it).** `plan` prints `budget.budget_sha256`, a plain hash
  of the four typed inputs, and `apply` refuses typed values that do not reproduce `--approved-budget-sha256`. It is
  NOT part of `plan_sha256` (the window id derives from that sha), and `plan` prints a token for any inputs. The
  binding is therefore exactly as strong as Michael's go text that names this token and the plan sha; the code only
  keeps a later run from drifting away from what the go named. A release from a hold, or a budget above the ruling,
  needs `--override-approval-id`; it is written to the receipt and the ledger and is **one-shot** (reuse refuses
  `override_approval_id_reused`). The code cannot check the id against the register; the go must name it.
- **Projection.** `T = measured (every logged NEW commit of every run, once) + setup + estimates for work not yet
  measured only (unlogged commits, this run's cold start if unpaid, remaining units x s, seal floor, H x h)`. There is
  no replay term. With fewer than 10 steady samples `s` is the max observed. **Estimates, not measurements:** the held
  cost (34 s is the CI upper bound; local 17 s; never measured on the host) and the seal floor. **Setup COUNTS toward
  the 10 h budget** (Michael's ruling F-6, 2026-12-15): it is the only behaviour, not a setting. The setup share is
  still reported separately in each projection (`setup_seconds`, `total_seconds_excluding_setup`).
- **Held partitions: sealed OUT, admitted AFTER the seal, inside the 10 h (Michael's ruling L-5, 2026-12-15).**
  A BillingError at import that is an operational hold (closed mapping `HOLD_CODES`, keyed by billing's real codes, which carry the `billing.` prefix:
  `billing.opening_target_not_pristine` -> `target_not_pristine`, `billing.opening_target_changed` ->
  `import_refused`, the two typed reasons billing allows) no longer aborts the run, under `dual_control` "off" only
  (under "on" nothing can admit a hold later, so a hold there is a refusal that aborts for a re-plan): the partition is recorded as HELD (`receipt.held[]`, a `held` progress line) and the run
  continues; every other refusal still aborts for a re-plan. The seal takes the clean set plus the sorted hold list
  with one typed reason each (a17 `seal_opening_window` accepts `held_account_ids` + `operational_holds`; the ERP
  seal verifier now requires clean set + hold list == the census population, disjoint, every held account typed).
  The apply then reports `sealed_holds_pending` (exit 8): sealed, but NOT complete. `ar_opening_cli admit-holds`
  (same flags, plus `--hold-dispositions` JSON {account: {disposition_ref, disposition_digest sha256:...}},
  `--maker-ref`, `--plan-file`) admits each sealed-hold account through billing's post-seal path
  (`admit_held_opening_lane_partition`), one per transaction, as the writer, with the same outcome and exit codes
  (`holds_resolved` 0, `budget_hold` 4, `commit_uncertain`/`seal_unverified` 5, `refused` 2), progress sidecar
  (`hold_admission` lines, a different kind from `partition`) and budget: the projection reserves `max(H, holds met)
  x h` before the seal and, after it, prices the pending holds at the held cost (>= 34 s, an ESTIMATE) or the slowest
  hold admission MEASURED, whichever is larger, on top of the measured partitions, seal and setup.
  **Cap:** more holds than the approved H abort the run BEFORE the seal (`held_exceeds_approved_h`), so a plan cannot
  seal out an unbounded set. Run `admit-holds` BEFORE the F9 revoke of the writer's grants: it writes as the writer.
  **Held accounts WITH ACTIVITY cannot currently be resolved, and F7 will not pass for them.** Billing a17 and a18
  admit a held account after the seal only if it is still financially pristine (`opening_hold_post_seal_activity`
  otherwise), and the two holds the importer can raise (`target_not_pristine`, `target_changed`) both mean activity on
  the account. `admit-holds` is pristine-only by design: it refuses such an account with the NAMED outcome
  `hold_unresolvable` (exit 9, `unresolvable[]` in the receipt, never silent) and `status --require-f7` keeps reporting
  `held_unresolved`. Michael has asked billing for a new route for active held accounts; it is not built and nothing
  else resolves them here.
  **Two things are not in this change and need a reviewed decision:** (1) the writer's closed grant set does not
  contain `opening_hold_admissions` (SELECT, INSERT), so `admit-holds` refuses (`writer_privileges_not_exact`) until
  that widening is granted by a reviewed migration; `ar_opening_role.HOLD_ADMISSION_PRIVILEGES` names it and
  `preflight(extra_privileges=...)` accepts exactly it, nothing is granted here; (2) under `dual_control` "on" billing
  needs an Approvals port and the ERP has none (`RefusingHoldApprovals`), so hold admission is refused there
  (`hold_admission_needs_approvals_adapter`); under "off" (the ERP default) none is needed or allowed.
- **F7 entry check (DB-only).** `ar_opening_cli status --manifest M --plan PLAN --approved-plan-sha256 S [--progress P]
  --require-f7`, read-only. Ready only when the window is SEALED and plan partitions = ERP admissions = LIVE Billing
  admissions one to one (omission, substitution, extra, wrong scope or window each refuse), receipt/request identities
  and digests agree, `opening_admission_population_digest` recomputed from the live rows equals the verified seal, and
  EVERY sealed-hold account is resolved by a billing post-seal hold admission (`held_unresolved:<n>` refuses while any
  is open; an admission for an account not on the hold list refuses). The originals are the plan minus the hold list;
  post-seal admissions are counted separately and never as originals; each must also carry this plan's hold key
  (`erp-ar-opening-hold:<plan16>:<account>`) as its import receipt's request identity and a well-formed reviewed
  disposition digest. An exit code, a receipt or the local log is never F7 evidence. Held-balance additions (below): F7
  also refuses `opening_variances_blocking:<n>`, `refused_v6_present:<n>`, `held_evidence_missing:<n>` and
  `held_evidence_differs`.
- **Held-balance evidence, variance stop and V6 visibility (design `c0-held-balance-design.md`, items C1-C6).**
  - **C1/C2: variance stop (aligned to Michael's 16-Dec rulings FQ3/FQ4/P2, register v3169).** `plan` lists in
    `unresolved_variances` only a variance that would emit a V6 fact (`emits_v6`: a ledger-lane partition-level
    variance) and reports `plan_ok = preview_ok and no such variance` (`preview_ok` keeps its meaning). Memo-basis
    (`document_residual`, `stored_balance`, `rebuild`) and batch-level variances emit no V6 fact: they do NOT block
    and are listed as `exceptions_register_items` (an open exceptions-register item each) in the plan and in the
    `apply` / `admit-holds` receipts. `apply` and `admit-holds` refuse `opening_variances_unresolved` BEFORE their
    first write (before provisioning / before any hold admission) for an `emits_v6` variance, so this CLI can never
    create a V6 fact. The check re-classifies the sha-bound `variances`; a stored `kind` is never trusted. **FQ4:**
    nothing marks a variance resolved or edits a plan; it leaves only through a source-side correction (manual
    correction tool) and a rebuilt plan from a fresh extract. **FQ2:** the opening business date is the economic
    cutoff for every opening (census cutoff = opening TB `as_of`); the command instant, seal and posting date are
    audit stamps only. **P2:** nobody writes to held accounts between cutoff and seal; any write is a fence breach,
    the account is never admitted (`admit-holds` records it `hold_unresolvable`, `fence_breach: true`, disposition
    `manual_exceptions_review`) and F7 keeps refusing `held_unresolved:<n>`. An approved plan made before this change
    has no `exceptions_register_items` key and is `plan_drift` on resume (intended).
  - **C3/C4: F7 and visibility.** `status --require-f7` stops on listed `emits_v6` variances only (from the sha-bound plan) and on REFUSED
    V6 rows (`erp_billing_fact_postings`, version 6; read only). `status` prints `refused_v6: {count, rows:[fact_id,
    billing_account_id, effect_kind, reason, first_seen_at]}` (ids and codes only). Nothing here updates, deletes or
    re-dispositions them; the e2_0031 trigger refuses it for any role. Existing REFUSED V6 rows are only counted and listed.
  - **C5: held evidence row.** `e2_0041_ar_hold_admissions` (after `e2_0039`; `e2_0040` stays reserved for the
    separate writer grant) adds `erp_ar_opening_hold_admissions`: one immutable row per held account Billing admitted after
    the seal (unique per account and per receipt; trigger refuses UPDATE and DELETE; `app_user` SELECT only; **no grant of
    any kind to `erp_billing_opening_writer`**). `admit-holds` writes it in the SAME transaction as
    `admit_held_opening_lane_partition`, after `RESET ROLE` as the operator session (exactly as the originals' INSERT), with
    the same read-back (`hold_evidence_conflict` rolls Billing's admission back with it). The row carries the plan, census,
    snapshot and manifest shas, the plain and keyed command digests, the reviewed disposition digest, Billing's receipt and
    posting group, and the partition's manifest opening amounts (`receivable_minor` = collectible receivable,
    `credit_minor` = available cash credit): never a position and never native activity.
  - **C6: holdings anchor.** The F1 census anchor (`anchor_census`) and `account_positions` read the originals and the held
    evidence as two disjoint sets (an account or key in both refuses `admission_in_both_populations`). A sealed hold with
    no evidence refuses `held_unresolved` (distinct from `admissions_differ_from_census`); a held row whose amounts differ
    from the census party refuses `held_evidence_differs_from_census`. N1 then ties each held party to Billing's position
    like an original.
  - **Known limits, closed by C8 (a19 reader).** F7 still reads two Billing names that are undeclared or private
    (`get_opening_hold_admissions` and the `opening_import_receipts` table). F7 compares the keyed `command_digest` with
    Billing's `import_command_digest` by direct attribute access (required on a18; a pin that drops it fails loudly, it
    never skips). The anchor's sealed hold list is the exported `get_opening_window_seal(...).command.held_account_ids`.
    `plan` exits 3 when `plan_ok` is false (blockers or a listed variance, with the reason printed); `f7_problems` and
    `reconcile` REQUIRE `plan_variances` and `plan_command_digests` (a caller that omits them fails).
  - **Ledger treatment is unchanged and unbuilt (FQ1, Michael).** An admitted held balance is CARRIED in the `erp.opening`
    1400 line with no posting. Nothing in C1-C6 posts, maps or SKIPs it; the mapper rule (C7), the a19 reader cross-check
    (C8) and the DB SKIP guard (H1) wait for the Billing a19 reader. Until then a post-seal held V5 fact stays BLOCKED
    (`opening_fact_after_seal`), and F7 does not pass on a real hold (every real hold is unadmittable on a18).
- **Recovery.** A window already SEALED in the DB refuses a re-run (`window_already_sealed_run_status`): read it with
  `status --require-f7`. Otherwise re-run the SAME approved plan into a NEW receipt path, passing the approved plan
  receipt with `--plan-file` (a plan rebuilt after imports carries moved cash targets and no longer reproduces the
  approved sha). `--plan-file` is accepted only for a resume (the window exists) or for `admit-holds`, never on a
  first apply; every rebuilt field except the per-partition digests and the blockers of committed partitions must equal
  the approved plan (`plan_drift:<fields>`), and each NEW import re-derives its key-less command digest and requires it
  to equal the plan's (`partition_digest_differs_from_plan`). Committed partitions are skipped after verification.

Billing owner's a13 answers (paths under Starter `packages/dotmac-billing/src/dotmac_billing/`):

- **P-1 = NO.** A customer x currency partition is the smallest holdable unit: any held or blocking row refuses the
  whole manifest (`manifest_noncarryable_row`, `opening_variance_validation.py:127-132`); no variance reason accepts
  source kind `credit_note` (`opening_variance_contracts.py:107-157`); a `customer_credit` variance is refused for a
  customer with cash lots (`opening_variance_validation.py:149-157`). So no row is held inside billing. An
  **unapplied credit note** (no allocation links) is simply not part of the manifest: its partition is carried, the
  note is a register work item (E35 key `ar_unapplied_credit_note:<id>`: party, document number, amount) and part of
  the itemised per-party GL-minus-subledger difference on 1400 that the B-14 holding reclass moves to the AR holding
  account. A credit note with allocation links, and every other dependency blocker, still excludes the whole
  partition (E35 `partition:`; its GL goes to holding).
- **P-2 = YES.** Open items with `unknown_unverified` collection evidence count in R1 `collectible_receivable_minor`
  (`control_position.py:176-188`); tie them into AR control. No special-casing (no due date, no dunning until
  verified).
- **P-3 = YES.** `stored_balance`, `document_residual` and `rebuild` variances are memo basis: no accounting fact, never
  suspense (`opening_variance.py:173-176`); they resolve only by `evidence_confirmed`. `apply` has no allow-variances
  switch: every variance must be listed in the plan (sha-bound) and equal the manifest's own, **and a listed variance
  now stops `apply` and `admit-holds` before their first write** (`opening_variances_unresolved`, held-balance C2, below;
  FQ3/FQ4 decide only how a variance could ever be released). Recognise / confirm are post-flip, as app_user.

Other rules: customers are the imported wave-4 `customer_accounts` (`SubOriginPolicy.INCLUDE`; the account id is the
legacy customer id); the mint creates billing accounts only and refuses `customer_not_imported`. The window binds the
ERP two-person policy (#62) as a13's per-window `dual_control`, passed explicitly and read back (policy OFF is the default). T1: `t1_credit_by_currency(manifest)` is the Sigma cash-lot residual of the sealed
manifest per currency (the seam for B-14's `ar_opening_credit`; cross-check against R1 only while the writer fence
is held). T2/T3 are the B-15 mapper, not here. M3 `batch_controls` is NOT built (see the PR description).

Writer role (R5): `e2_0029` creates `erp_billing_opening_writer` (or verifies an existing one: login, superuser,
bypassrls, createrole, createdb, replication or any membership is refused; PostgreSQL below 16 is refused) and grants
exactly the R5 list (20 INSERT tables, 9 SELECT-only, `UPDATE(generation)` on `opening_windows`, `UPDATE(id)` on
`billing_accounts`, kernel `idempotency_records` / `outbox_events` SELECT+INSERT). It grants NO membership, not to the
migrator. The operator (`erp_owner`)'s `SET ROLE` membership is a Michael root step for the window only
(`GRANT erp_billing_opening_writer TO erp_owner WITH SET TRUE, INHERIT FALSE, ADMIN FALSE`), revoked after the seal with the
writer's INSERT grants (runbook F9).

For Billing a17, `e2_0039` checks the active writer against that original list before adding SELECT and INSERT on
`mod_billing.posting_consequences` (21 INSERT tables in total). It leaves a writer without the direct
`accounting_facts` INSERT privilege untouched. Apply requires the expanded list and refuses effective database TEMP
or execution of user-defined SECURITY DEFINER functions. No queue privilege is needed.

Review af472276 hardening (architect findings):

- PostgreSQL 16 or newer is required (`WITH SET TRUE, INHERIT FALSE` and `REVOKE ... OPTION FOR` are PG16). Any membership
  row on the writer with SET or INHERIT, held by any role, is refused by the migration and again by `apply` (only the
  session operator may hold SET, never INHERIT). A creator's ADMIN-only row is tolerated by the migration only for a role it just created and only when no other role
  reaches the creator (see R1 below); a non-superuser CREATEROLE migrator gets one automatically on PG16; if `createrole_self_grant` also gave the creator SET or INHERIT on a role the migration
  just created, those two options are revoked. A superuser migrator gets no row. An adopted role has every privilege
  stripped and exactly the R5 set re-granted, and the exact set is asserted from the ACLs; owned objects and default
  privileges are refused (`erp_v2.importer.ar_opening_role`).
- The two-person policy (`dual_control`) is bound into the plan sha: a policy flip after approval changes the sha and
  `apply` refuses it (`approved_plan_sha_mismatch`).
- The GL attribution reads the legacy snapshot at the census cutoff D with the census's posting-date and status
  semantics, and REFUSES any 1400 line after D (`ar_gl_after_cutoff`). A non-functional currency on any partition or
  journal owner is refused (`ar_attribution_fx_unsupported`) until P-4/P-7; unowned journals are never forced to the
  functional currency. A census without `gl_attribution` cannot be loaded into the register.
- Nothing legacy recorded is dropped silently. A document with no posted journal (any non-void, non-reversed status,
  invoices and payments) is an H-DOC work item with its status. A document posted by D but dated after it is an E35
  `row:` item with its GL-signed amount held (`row_after_cutoff`). CLOSED is only for residual 0, void or reversed.
- A refused partition is held whole: one `partition_held:<blockers>` item equal to the party's entire legacy GL.
- The apply receipt carries the window's manifest fingerprint read back after the seal, T1 per currency and the
  per-account cash-lot split; an aborted apply keeps what was admitted (`partial_receipt`).
- Runbook: an aborted apply followed by a re-plan yields a new window id (the id derives from the plan sha), so the
  existing window is refused (`existing_window_differs`). The only way forward is a restore of the pre-F6 database and a
  fresh run; do not try to edit or reuse the half-provisioned window.
- Runbook R1 (Michael as root, BEFORE the deploy that carries `e2_0029`, rehearsal first, then production): a superuser
  pre-creates the role so that nobody holds ADMIN on it and the migration takes the ADOPT path (revoke all, grant R5, assert
  exact; it needs no CREATEROLE):
  `CREATE ROLE erp_billing_opening_writer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;`
  Read back: all attributes false; `SELECT count(*) FROM pg_auth_members WHERE roleid = w.oid OR member = w.oid` is 0;
  `pg_has_role('app_admin', 'erp_billing_opening_writer', 'MEMBER')` is false. Rollback: `DROP ROLE` (only before the
  migration grants; after, REVOKE first; never once a window binds the oid). Why: on PG16 a non-superuser CREATEROLE creator
  gets an ADMIN-only row, and in the probed graph `app_admin` is a member of `erp_owner` (admin, inherit, set), so
  `app_admin` would reach ADMIN on the writer and could grant it to itself. Both the migration and the apply preflight now
  refuse `writer_admin_reachable:<role>` for any non-superuser role that can reach (`pg_has_role(.., 'MEMBER')`, which
  follows SET-only chains too) a role holding ADMIN on the writer. The migration tolerates only its own freshly created
  creator row and only if no other role reaches the creator; apply tolerates nothing. Revoke-after-migrate is NOT a
  substitute (the migration refuses first).
- Operator (DR2/B3, replaces the earlier dedicated-login wording W9): the AR apply runs as `erp_owner`, the table owner
  and migrator. The command needs three things of the session user: it can `SET ROLE app_admin` (provision; bi_0009
  insists on current_user = app_admin), it holds SET on the writer (import and seal), and it can INSERT into
  `public.erp_ar_opening_admissions` (e2_0029 grants that table only SELECT to `app_user`, so only the owner can). A
  dedicated login would need more grants for no gain, so there is none. Michael, as superuser, immediately before the
  apply: `GRANT erp_billing_opening_writer TO erp_owner WITH SET TRUE, INHERIT FALSE, ADMIN FALSE;` (window-only SET,
  never INHERIT or ADMIN). This is safe in graph C because `app_admin` does not reach `erp_owner`, so the
  `writer_admin_reachable` guard still passes (the earlier concern came from the reversed test graph). After the seal:
  `REVOKE erp_billing_opening_writer FROM erp_owner;`, plus the writer's INSERT grants including `mod_billing.posting_consequences` (F9).
- App_admin provision grants (DR3/B2, review F1/F5): **only on the dedicated v2 cluster (graph C, after the move to it,
  "L2"), never on the shared `dotmac-erp` cluster.** The AR-opening apply is not run on the shared cluster at all.
  Provision needs a CLOSED set of grants (`ar_opening_role.PROVISION_GRANTS`, proved minimal by the PG test that provisions,
  imports and seals holding only these): `USAGE ON SCHEMA mod_billing`, `INSERT` and `SELECT` on
  `mod_billing.opening_windows`, and `SELECT` on `mod_billing.opening_import_receipts`. A fresh genesis gives `app_admin`
  only the schema `USAGE` (bi_0001), and no migration grants more (main stays deployable). `app_admin` ALREADY holds other
  privileges on `public` tables from genesis (kernel 0007, 0009, 0011/0012 for the outbox claim/settle functions, 0018,
  0031), so the window grant is a **delta against its own snapshot**, never `GRANT/REVOKE ... ON ALL TABLES`:
  1. Snapshot `app_admin`'s ACL and record its sha256 (A0): `SELECT n.nspname, c.relname, a.privilege_type FROM pg_class c
     JOIN pg_namespace n ON n.oid = c.relnamespace CROSS JOIN LATERAL aclexplode(c.relacl) a WHERE a.grantee =
     'app_admin'::regrole ORDER BY 1, 2, 3` (plus the schema ACL of `mod_billing`), hashed as one text.
  2. As `erp_owner` grant ONLY the members of `PROVISION_GRANTS` that the preflight reports missing.
  3. After the seal, revoke exactly that delta (the pairs granted in step 2) and nothing else.
  4. Read back: the ACL sha equals A0. Any difference is a stop.
  Apply checks the set read-only before any write and refuses `app_admin_grants_missing:<grant>;...` naming each missing
  grant (for example `INSERT ON mod_billing.opening_windows`) instead of the generic permission error. It grants nothing.
- Non-functional currency: `plan` refuses any partition whose currency is not NGN (`ar_opening_fx_unsupported`) before
  anything is imported or sealed, until the P-4/P-7 ruling.
- Merge precondition (deploy): `e2_0029` runs the role guard on every target. Probe production and rehearsal read-only
  first: PG >= 16; the migrator has CREATEROLE, is not `app_admin`, and `app_admin` is not a member of the migrator;
  `createrole_self_grant` unset; no pre-existing writer role with SET/INHERIT members.
- Before any plan/apply go: a read-only census + attribution dry run on g9 with a 0600 receipt, identical across two
  runs; confirm the distinct payment and invoice statuses per bucket and the GL sign of a positive credit note.
- The sha of the census `gl_attribution` block (`gl_attribution_sha256`, also on the receipt) is bound into the plan sha
  (plan.v4); `plan` and `apply` refuse without the attribution (`gl_attribution_required`) and the register refuses a
  receipt whose block does not match its sha (`gl_attribution_sha_mismatch`). The per-party split cannot be edited
  without detection. The census command therefore needs the destination chart (read only), like plan and apply.
- Migrator (reader facts): the deploy pipeline runs NO alembic step. `mod_billing` and `public` tables, the `mod_billing`
  schema and `alembic_version` are owned by `erp_owner`; the `public` schema is owned by `app_admin`. So `erp_owner` is the
  migrator, and migrations (including `e2_0029`) are run by an operator as `erp_owner`, not by the pipeline.
- R1 is approved by Michael (he pre-creates the writer as superuser) and the operator is `erp_owner` with window-only SET (DR2);
  the PG tests model R1 (superuser pre-create, adopt) as the expected path.
