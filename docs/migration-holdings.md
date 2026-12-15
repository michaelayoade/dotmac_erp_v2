# Migration holdings (B-14, e2_0030)

Under the as-is ruling (2026-11-19) legacy records land as recorded. Where a legacy control account (2000, 1400, 2040,
2045, 1410, the AR prepayment account) differs from its v2 subledger, the difference is moved at the flip to a
**holding account**, per control code and currency, **itemised per party**, so control == subledger from day one.
Finance clears the items after the flip. Everything is a system-built journal through the posting bridge; nothing
here is a typed amount.

## Configuration

Run-spec `params` (bound in the plan sha), each an account **code or exact name** resolving to exactly one active,
postable account that is not a control or tax-role account:

| Key | Default |
|---|---|
| `migration.holding_account.2000` | AP migration clearing |
| `migration.holding_account.1400` and `.prepayment` | AR migration clearing (shareable with each other only) |
| `migration.holding_account.2040` and `.2045` | Employee liabilities migration clearing (shareable with each other only) |
| `migration.holding_account.1410` | Staff-loan migration clearing |
| `migration.writeoff_offset_codes` | empty = any postable non-control, non-tax-role, non-holding account |

### The holding accounts are settings with defaults (DR6/B5)

Each `migration.holding_account.<code>` is also a tenant setting (domain `accounting_policy`) whose default is the name in
the table above. The value used is, in order: the run-spec param, else the tenant setting, else that default. So:

- if the default names exist after the import, nothing needs configuring;
- otherwise Finance maps each key to an **existing** account, through `python -m erp_v2.billing_gl.settings_cli` (see
  `docs/billing-gl-mapper.md`) or a run-spec param. The CLI applies the same check as the plan: exactly one active, postable
  account that is not a control, tax-role or prepayment account, shared only where allowed;
- nothing here ever creates an account, and a key that resolves to nothing usable refuses `holding_account_invalid`
  (the key is named in the detail). An unreadable stored value refuses instead of degrading to the default.

The resolved accounts are in the plan body, so the plan sha binds them: a setting changed between plan and apply fails the
binding. `ar.prepayment_liability_account` has no run-spec override; it is mapped only through the settings CLI.

Runtime kernel settings (`erp_v2/ledger_settings.py`, domain `accounting_policy`): `ar.prepayment_liability_account`
(default "Customer prepayments"), `ar.prepaid_funding_account` (unset: T6). Other sharing refuses `holding_account_invalid`.

## Flip commands (`python -m erp_v2.holdings.cli`)

Dry-run by default; apply needs `--apply` AND `ERP_HOLDING_APPLY=1`; DSN is `MIGRATION_DATABASE_URL` only; receipts 0600.

1. `t1 plan|apply` (F7, first): Dr 1400 / Cr prepayment, the census cash-lot residuals per currency; must equal R1
   `available_credit_minor` (`t1_r1_mismatch`); amount 0 posts nothing.
2. `plan`: RR READ ONLY (GL, owner subledgers, R1), READ COMMITTED read-write ROLLED BACK (billing per-account
   positions), RR READ ONLY again (R1 fingerprint and ledger sha unchanged, else `moved_during_plan`). Output: items, X, journal
   lines, posting date, `plan_sha256` over all of it plus params, receipt shas, window id and the census sha.
3. `apply --plan-receipt P --plan-sha S`: re-plans, requires the same sha, then in one transaction registers the items
   (source `migration_holdings`), posts one `migration_holding` journal per code (gross lines) and inserts one `reclass`
   row per item. 2000/2040/2045/1410 assert control == subledger in the transaction. A replay is a no-op; a different
   plan for the same identity refuses `version_conflict`. Dual control follows `governance.policy.dual_control`.
4. `verify`: control == subledger (1400 and prepayment from R1), GL(holding) == sum of e2_0030 rows, item state vs
   outstanding, every `migration_holding` identity posted once.

## Itemisation

`D_P = GL_P - Sub_P` per party. Items: the party's refused (explained) components, `partygap:<code>:<ccy>:<party>`
(E36a for 1400/prepayment, else E37), `gljournal:`, `sharedjournal:` (never split), `opening:`. Explained items are
keyed `held:<code>:<ccy>:<source legacy key>` and keep the source class (E35 census holds, E36b variances, AP
E02/E03c/E07/E08/E11, claims E37). Refusals: `holding_unitemised` unless the items sum to X exactly,
`holding_fx_unsupported` for any non-functional currency (ledger lines carry no transaction currency).

Inputs are sealed receipts: the #72 census `gl_attribution` (1400 and prepayment) and, per other code, a generic
`holding_gl_attribution` v1 receipt (see `holdings/attribution.parse_gl_attribution`).

2045 (claims, B12): when GL(2045) != 0 the spec must name a 2045 receipt, and it must be listed in the H2 manifest. The
only 2045 receipt is S8's `attr-2045.json` (`claims_opening apply`); `attribution_cli` takes it as the third part of
the S8 source (`--s8-attribution`), re-derives every per-claimant amount from the posted reclass journal and lists the
exact file in the manifest (`codes["2045"]`, `source: "s8"`). Holdings itself is unchanged: the manifest stays the one
list of admitted receipts. The chain is F5 apply -> H2 -> H5; with the ledger tying to the claims subledger the 2045
holding has no items. See "GL attribution receipts and the 2045 path" in `docs/migration-ledger.md`.

## Post-flip tools

* `release --exception <key> --owner-command <file> --actor-party-id <person party uuid>`: (`--actor-party-id` is required; it names the tenant person recorded as the actor of an owner command that needs one, and is audit-bound into the command hash. `--operator-ref` stays audit text.) ONE REPEATABLE READ transaction (serialization retry x3). Locks the
  item, previews the owner command, posts `holding_release` FIRST, executes the owner command, re-reads the party (actual
  delta == preview), inserts the `release` row with the owner receipt sha, asserts GL == subledger, resolves `admitted` at 0.
  The owner delta (GL-signed) must have the sign of the item's difference and not exceed it.
  Owners: 2000 and 1410 bind through `release.default_adapters` (until bound: `release_owner_unbound:<code>`); 2040/2045
  `release_owner_unavailable`; 1400 is the R8 late-item owner (`holdings/late_adapter.py`: the `--owner-command` file is a JSON `kind` `debit` or `credit` plus the billing a15 command fields; the actor is `--actor-party-id`; `late_vat_basis_missing` / `late_vat_basis_e38:<reason>` / `late_debit_tax_disagrees` / `late_dual_control_on` refuse before anything is recorded); prepayment `prepayment_release_unavailable` (no billing command
  releases a prepayment holding).
* `writeoff plan|apply`: full outstanding only; offset account allowlist; Dr/Cr offset vs holding; `resolve(written_off)`.
  Dual control per the policy.

## Table `erp_migration_holdings` (e2_0030)

Append-only (trigger holds against the owner role): a `release`/`writeoff` needs the exception's `reclass` with the same
code, currency and holding account, the opposite sign, and the outstanding must keep the reclass sign or reach 0. RLS forced;
runtime SELECT only. Downgrade refuses while any row exists.

## Guard

`journals/service._control_guard` refuses any manual-journal or held-draft line on a holding account
(`holding_account_requires_holding_command`), so a bare journal cannot break the holding tie.

## Review hardening (architect review of 6b4adec)

* F1: T1 and the holding plan anchor the census to the `erp_ar_opening_admissions` rows (census digest = the receipt's own
  `census_sha256`, one manifest fingerprint, admitted partitions == census parties carrying items or cash lots); T1 also
  compares `BillingReader.window_manifest_fingerprint` (refuses `manifest_fingerprint_unavailable` until the a13 reader).
  Held accounts (held-balance C6): the anchor and `account_positions` read `erp_ar_opening_admissions` (originals) AND
  `erp_ar_opening_hold_admissions` (held evidence) as two disjoint sets; a sealed hold without evidence refuses
  `held_unresolved`, an account in both refuses `admission_in_both_populations`. A held balance is carried in the `erp.opening`
  1400 line (no posting).
* F2: `window_already_applied` once any `migration_holding` identity of the window is posted from another plan.
* F3: apply re-reads the owner subledgers inside its transaction. F4: a release refuses `release_dual_control_unbuilt` while D-9 is ON.
* F6: every explained (held) row must match an OPEN register exception, with an equal amount where the source records one.
* L3/L4/L6: TRUNCATE refused; a `migration_holdings` item cannot be resolved with an outstanding amount; resolved holding accounts are
  persisted (`erp_migration_holding_accounts`) and guarded even with no rows. L5: verify checks the prepayment account has not moved.

## Unit reproduction: straddle (E39) and sub-kobo (E15)

`holding straddle|subkobo plan|apply|verify` (module `holdings/units.py`) reproduces the legacy journals the importer
refuses as UNITS. Input is #74's own side file, exactly as written (`<receipt>.straddlers.json`, `<receipt>.subkobo.json`;
top level `{history_cutoff, class, reason, journals}`), bound in the run-spec as `receipts.straddle` / `receipts.subkobo`
together with the import receipt `receipts.import_receipt`: the side-file sha must equal
`history_cutoff_census.{straddlers|subkobo}.side_file_sha256`, the cutoff equals the receipt's and the posted opening's as-of
date, the full journal-id set and count equal the receipt's, `evidence_sha256` is recomputed through the shared evidence
function, and nets, type, `s_j` are recomputed from the lines.

* **straddle** (`migration_straddle`): one balanced journal per ledger-line day at the legacy account, amount and date, never
  suspense. Refuses a legacy journal that is not POSTED, S1 or any line on or before the cutoff, a non-zero net (total or per
  day), control, holding (persisted or run-spec), tax-role and prepaid-funding accounts, a non-functional currency, and a day
  whose period is not OPEN. Item: E39 OPEN (review only).
* **subkobo** (`migration_subkobo`): every legacy line re-posted exactly (6 dp) plus ONE residue line on
  `migration.rounding_account` (run-spec param), on the legacy day. Refuses lines on more than one day, lines on or before
  the cutoff, a net outside 0 < |net| < 0.01, `subkobo_control_line`, a closed period. Item: E15 RESOLVED with #74's evidence.
* Window closure: `<mode>_already_applied` if any journal of the kind exists from a different plan.
* The e2_0028 exceptions table carries a close-guard trigger from e2_0030 (a `migration_holdings` item with an outstanding
  amount cannot be resolved).

## Not in this change

The gate wiring (`holdings.ties.holding_tie` and the `verify` receipt as gate items 2/3, class rows), the control-code
tightening and the supplier-invoice V1 guard adoption (S9), the AR release (R8).


## Late-item owner commands (R8 G1): `late-commands plan`

`python -m erp_v2.holdings.cli late-commands plan ...` derives one sealed owner command per releasable 1400 late item
(read only; files 0600 in a new 0700 directory) and a manifest whose sha is what is approved. `release` takes the entry's
file as `--owner-command` and its `seal_sha256` as `--seal-sha`; the 1400 owner refuses anything unsealed.

- **Release order.** Release entries in manifest order. A credit split across several invoices (setting
  `holdings_late_credit` `split_across_targets`) is several entries of one item; their shares are cumulative, so the
  parts must be released in the order the manifest lists them. A part released out of order is refused
  (`late_command_shares_changed`), recording nothing.
- **Split parts.** `remaining_after_part` is the note's 1455 not yet absorbed once that part is recorded;
  `unabsorbable_share` is given on the last part of an item only.
- **One item per note.** The plan assumes one open holding item per legacy credit note. A second item naming the same
  note is planned against the credits already recorded and planned for it, and is refused if it does not fit.
- **Held by setting.** With `target_rule` `hold` every late credit is listed as not releasable (`held_by_setting`).
- Every basis key and every open 1400 item appears once in the manifest `coverage`, with its outcome or reason.
