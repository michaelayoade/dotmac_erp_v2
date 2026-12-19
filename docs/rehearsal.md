# Snapshot rehearsal runbook (Gate 4 operator sequence)

Implements Gate 4 of `docs/cutover.md` against the dedicated test
server. Nothing here runs without the Gate 4 approval naming the
production source and test-server target. Legacy ERP stays
untouched (read-only `pg_dump`); rollback is "do not flip".

## Inputs checklist (assemble before starting)

| Input | Source |
|---|---|
| Production read-only DSN (dump role) | ops, env-only |
| Test-server destination DSN (isolated DB) | ops, env-only |
| Snapshot manifest JSON (`snapshot_sha256`, source/destination DB names, `candidate_revision`, `tenant_extent`) | written at dump time |
| `ERP_ENROLMENT_ACTOR_ID` | enrolment actor UUID (kernel user) |
| `ERP_PAYROLL_NET_PAYABLE_ACCOUNT_REF` | tenant payroll-payable GL account ref |
| Tax rule policy JSON (legacy `tax_type` -> module code fields `fact_kind`, `recognition_basis_code`, `transaction_side`, `calculation_method`, `treatment_code`, `calculation_base_code`) | finance ruling |
| Tax band binding JSON (legacy band `name` -> legacy `tax_code`) | finance ruling |
| `ERP_SELLER_LEGAL_NAME` / `ERP_SELLER_ADDRESS_LINE` (billing-plan only) | document snapshot authority |
| HR document sensitivity/handling ruling | Michael (blocks `hr_document` import until named) |

## Sequence

All commands from the repo root. Receipts are private evidence:
write them outside Git (`.cutover-private/` or the ops evidence
store). Exit codes: 0 ok, 2 refusal (named), 3 incomplete receipt.

The importer execute receipt is incomplete by design under the as-is ruling (`complete` false, exit 3). What the
opening, the GL attribution and the holdings units accept is an **applied, ledger-complete** receipt: `ledger_complete`
true and an `exceptions_sha256` (DR11 option A; `docs/migration-ledger.md`, "Ledger-complete receipt"). Anything else,
including an old receipt without those fields, is a stop. `complete` stays an F8 gate input.

1. **Dump + restore** (ops): read-only `pg_dump` of production;
   restore into the isolated test-server database; disable
   outbound SMTP/PSP/integration writers there. Record
   `snapshot_sha256` of the dump file in the manifest.

2. **Genesis on the destination** (first live proof):

   ```
   MIGRATION_DATABASE_URL=<dest> uv run python -m erp_v2.migrate upgrade heads
   ```

   Compare the exact observed Alembic revision set with the candidate
   `EXPECTED_STAMPED_HEADS` in `erp_v2.migrate` (current e2 lineage
   ends at `e2_0012_academy_sync`). A matching count alone is insufficient.
   Any revision-set mismatch stops the rehearsal.

3. **Census** (no DB): `uv run python -m erp_v2.importer census --receipt <path>`
   - 426 legacy tables, one destination each.

4. **Plan against the restored snapshot**:

   ```
   LEGACY_DATABASE_URL=<restored-source> \
   uv run python -m erp_v2.importer plan --manifest <manifest.json> --receipt <path>
   ```

   Review the receipt before proceeding: `source_resolution`
   (declared `public.*` sources resolved to real legacy schemas —
   `ambiguous` entries need a ruling), blocked specs with named
   missing columns, `enrolment_maps_required` vs
   `enrolment_maps_without_builder` (must be empty).

> **F23 destination guard.** `execute` (and `plan` when `MIGRATION_DATABASE_URL` is set) refuses with
> `import_destination_not_empty` when the tenant already holds rows in the importer's target tables or the migration
> ledger receipt tables; there is no override, a re-flip uses a fresh genesis. Other refusals:
> `import_guard_rls_blind` (the DSN role must be superuser or BYPASSRLS, as `erp_owner` is) and
> `import_guard_incomplete`. The importer lock excludes only other importer executes: flip import (S5) runs alone,
> with ERP v2 not serving and no other migration command running.

5. **Dry-run execute with minting** (writes roll back):

   ```
   ERP_IMPORT_APPROVED=1 LEGACY_DATABASE_URL=<restored-source> \
   MIGRATION_DATABASE_URL=<dest> ERP_ENROLMENT_ACTOR_ID=<uuid> \
   ERP_PAYROLL_NET_PAYABLE_ACCOUNT_REF=<ref> \
   uv run python -m erp_v2.importer execute --mint \
     --manifest <manifest.json> --receipt <path> --history-cutoff 2025-12-31 \
     --tax-rule-policy-json <policy.json> --tax-band-binding-json <binding.json>
   ```

   `--history-cutoff` (B-13) is REQUIRED whenever the journal pairings run: the run refuses before touching either
   database without it. Legacy journals, journal lines and posted ledger lines dated on or before it are not
   imported (closed years arrive only through the B-9 opening journal, so importing them too would count every
   closed-year line twice). The receipt carries `history_cutoff` (ISO date) and `history_cutoff_census` (per pairing: source and excluded
   counts, a sha256 over the excluded legacy keys, status split, unit refusals) with a mode-600 side file; undated rows are
   named refusals. A legacy journal whose ledger lines straddle the cutoff refuses the run
   (`history_cutoff_straddling_journals`). A post-cutoff journal whose reversal link points at a pre-cutoff journal
   lands as is with the link empty (target kept in the census and side file). `import.unposted_wht` (`--import-params-json`, default `queue`)
   decides what happens to an unposted supplier invoice with a WHT line: `queue` does not land it (class E04, reason
   `unposted_wht_line`), `remove` is the old D-M2 WHT removal.

   Read the receipt as the exception queue: every unresolved
   exception is a rehearsal finding, never edited away.
   `mints[].refused` names missing rulings/config. Note dry-run
   fidelity: destination-reading enrolment maps see an empty
   destination (spec writes roll back), so map-dependent rows
   over-report exceptions in dry-run - the apply run is the true
   measure for those families.

6. **Apply** (same command + `--apply`, additionally
   `ERP_IMPORT_APPLY_OK=1`). Apply commits per spec and transition;
   it is NOT one atomic destination transaction. Failure or timeout can
   leave a partially populated destination. Preserve the receipt and
   logs, discard only the explicitly bound disposable destination,
   rebuild it cleanly, and restart from the bound snapshot. Never rerun
   apply into a partially imported destination. Exit 3 means incomplete,
   not accepted: every exception class needs an explicit disposition
   before a flip; see `docs/deployment.md`.

7. **Billing (per partition, never executes here)**:
   `billing-plan` from read-only AR exports, then
   `billing-preflight` with the destination-observed
   `--expected-position-fingerprint`/`--posting-watermark` and the
   named `--migration-authority-ref`. Expect
   `verifier_unavailable` until the Sub-first M1 signed-grant
   verifier is injected — that is the honest state.

8. **Parity verification** before any flip discussion:
   GL balances by account/period, AR/AP open positions, payroll
   run totals + year-to-date liabilities, inventory
   quantities/valuation (the importer's stock history replay, fix 7: `value_after`),
   per-table read/written vs receipt, exception decisions
   recorded per row class. Record total duration
   (dump + restore + genesis + transform + verification) as the
   downtime estimate.

9. **Smoke**: boot the candidate against the rehearsal
   destination (`ERP_WEB_ENABLED` per packet), sign in, load
   People/Finance/Payroll/Inventory workspaces.

## Known blocked specs at rehearsal start (4)

`tax_returns` (regenerate-vs-archive ruling), expense lifecycle
`actor_reference`, expense request `needed_by`, HR document
sensitivity/handling (classification ruling). (Inventory `value_after`
was the fifth: importer fix 7 replays it, see below.) Their rows stay in
legacy as the system of record until ruled — they block Gate 5,
not Gate 4 findings collection.

## Cutover DDL: ledger journal index (Gate 4 finding)

The released accounting module has no index on
`mod_accounting.posted_ledger_lines (tenant_id, journal_id)`, but its
posting trigger aggregates ledger lines by journal on every
DRAFT -> POSTED transition. At production scale (446k ledger lines)
each posting seq-scans the ledger (~27k cost units); 197k journal
transitions would take hours. Until a released module migration
adds the index (reported upstream), the cutover procedure creates
it on the destination right after genesis — additive DDL, stamped
heads unaffected:

```sql
CREATE INDEX IF NOT EXISTS ix_cutover_ledger_tenant_journal
ON mod_accounting.posted_ledger_lines (tenant_id, journal_id);
```

Measured at Gate 4: journal transitions 251s total with the index
vs still unfinished after 14 minutes without it.

The index must exist BEFORE `execute` starts: creating it
mid-run does not help, because the posting trigger's cached
plan never picks it up (Gate 5 clean re-run, 2026-11-09: ~12k
postings in 25 minutes without a usable plan; the run was
killed, rolled back cleanly, and relaunched with the index
created right after genesis).

## Gate 5 family-fix re-rehearsal (2026-11-09, commits af60bf5..f3f8ff6)

Clean genesis + execute at `f3f8ff6`: written
1,342,544/1,401,472 (95.8%), 83,965 named exceptions (Gate 4:
184,891), `complete=False` exit 3 by design. Parity is now
exact: journal entries 217,600/217,600, journal lines
477,789/477,789, posted ledger 445,950/445,950 with debit =
credit = 11,234,343,218.68 on both sides. Transitions: POSTED
201,694, REVERSED 3,946, VOID 1,263; 201,697 approval stamps
and 206 posted_by stamps receipt-counted; 601 zero-total
headers recomputed from their own lines. Tax mint landed 6/6
rules published. Tenant smoke green incl. verified
`erp.dotmac.io`; unknown host returns 404.

The previous run's 9 missing ledger lines (D 18,296,921.25)
belonged to JE0001/JE0002 — balanced payroll journals whose
legacy ledger rows reference phantom `journal_line_id`s that
never existed as entry lines, so the FK guard dropped the
ledger evidence and POST refused on "requires complete
balanced ledger evidence" (corrected 2026-11-09; an earlier
revision of this section wrongly blamed empty
`approval_reference`). Fix: the `journal_line` enrolment map
resolves a phantom only to the unique entry line in the same
journal with the same account and amounts (all 9 resolve
uniquely, verified pair-for-pair against SQL); ambiguous
phantoms stay named exceptions. JE0001/JE0002 now post:
`approval_reference = legacy:gl.journal_entry:<id>@2026-01-31`.

Approval provenance is ruled (Michael, 2026-11-09): migrated
journals need no approver — they post through the import path
with their legacy journal ID and posting date as the source.
Three POSTED rejects remain: legacy journals unbalanced by
0.000001 in the source itself; they stay named exceptions (no
amounts are adjusted).

Two operational findings from the clean run:

- A savepoint probe on the shared source connection crashes
  once executor streaming has put it in psycopg server-cursor
  mode (`DECLARE CURSOR FOR SAVEPOINT`). Existence probes on
  that connection must be error-free SELECTs (`to_regclass`),
  never savepoints.
- The cutover ledger index (previous section) must be created
  right after genesis, before `execute`.

Tax minting now follows the module publication lifecycle
(`tx_0004`): insert unpublished, attach bands, then a
publish-only `UPDATE` flips `is_published` (a deferred trigger
requires published by commit). Validated live: 6 rules
created+published. PAYE bands (NTA 2025) stay an explicit
blocker — legacy has no PAYE `tax_code` to bind bands to.

## Dest3 rehearsal — payables 0.1.0a2 candidate (2026-11-11)

Candidate `7e3da63` (image `sha-7e3da63`, digest
`sha256:5489105d...`) pins Starter `dotmac-payables 0.1.0a2`
(Starter PR #1032, tag `dotmac-payables-v0.1.0a2`). Michael
ruled that a supplier-issued invoice number that was never
captured stays empty: `pa_0002_optional_supplier_doc` makes
`supplier_document_number` nullable for historical/imported
rows, while new documents created through the Payables
contracts still require it. The frozen importer needed no
code change — it already maps the source NULL straight
through.

Fresh genesis into `erp_v2_dest3` from the exact image
stamped 30/30 `EXPECTED_STAMPED_HEADS` including
`pa_0002_optional_supplier_doc`, both columns nullable, with
the cutover ledger index created before `execute`. Full
execute (same approvals/materials as dest2) completed with
the by-design exit 3, `complete=False`
(`dest3-receipt.json` on the test server).

Supplier-document result, accounted row-for-row
(`ap_reconcile.py` + cohort script):

- Source supplier invoices with NULL `supplier_invoice_number`:
  1,208. Landed in `mod_payables.supplier_invoices` with
  `supplier_document_number` NULL: **1,151**. Landed with an
  invented document number: **0**.
- The remaining 57 are all named header exceptions in a
  pre-existing finance family: 56 × `ck_supplier_invoices_total`,
  1 × `ck_supplier_invoices_amounts` (50 PAID, 4 APPROVED,
  2 DRAFT, 1 SUBMITTED). Nothing was adjusted to force them in.
- `supplier_document_number` exceptions in the receipt: **0**
  (dest2: 1,208 NotNullViolation).
- Captured-document cohort is byte-identical to dest2
  (732 landed, 264 missing: 199 supplier-document duplicates,
  totals checks and REJECTED statuses), so the delta is
  isolated to the ruling. Landed-row mismatches across
  document presence/value, totals, currency and status
  mapping: 0.

Everything else matches dest2 except the deliberate F1
Sub-origin exclusion, which first takes effect in this
candidate: read 1,382,524 (dest2 1,401,472), written 1,336,803
(dest2 1,342,544), customer accounts 456 (dest2 5,380;
4,924 Sub-origin excluded with hashed side-file keys),
journal entries 217,600 and posted ledger 445,950 unchanged,
account-level GL reconciliation exact (108 accounts,
0 mismatches). AP lines rose 1,867 → 4,823 with the newly
landed invoices.

Runtime proof on dest3: the candidate image served with
dedicated `erp_v2_runtime`/`erp_v2_platform` logins
(NOBYPASSRLS) reported `payables@0.1.0a2` in its startup
order, `/health/ready` returned database mode, the tenant
host redirected to login and an unknown host returned 400.
Guarded startup also refused sub-32-byte secrets before
serving. The rehearsal app container was stopped; `erp_v2_dest`,
`erp_v2_dest2` and `erp_v2_dest3` all remain for comparison.

## Verified historical unpaid AP admission

The separate historical admission operation requires the released Payables
version containing `admit_historical_unpaid_invoice` and its forward
`pa_0003_historical_invoice` migration. Payables `0.1.0a3` was published by
the PR #1044 integration train: tag `dotmac-payables-v0.1.0a3`, source commit
`ec7af09897c8123067344b57216ff643fafb09d1`, release run `43237641857`.
This assembly adopts that exact version. Retain the publication and subsequent
ERP image qualification receipts; source adoption alone does not qualify data.

This operation covers only STANDARD invoices already posted in the source,
wholly unpaid, with a genuine due date, no payment allocations, withholding,
prepayment or unsupported adjustments, and exact source/destination invoice
and posted-ledger evidence. It preserves missing supplier document numbers and
approval facts. It creates no modern approval, cash settlement or GL posting.
Other historical positions remain in the exception register.

Use a held, read-only restored source and a clean disposable destination on the
dedicated server. Retain the independent restore/role-closure receipt: hashing
a dump and naming a database does not prove that database came from the dump.
The manifest's candidate revision must match the imported rows' recorded
`source_version`. For an upgraded prior rehearsal, retain its original import
manifest and separately record the newer operator image/revision. Do not relabel
old imported data as a fresh run of a newer image.

Create a private cohort JSON with exactly `version` (integer 1), `tenant_id`,
`snapshot_sha256`, `candidate_revision`, and `invoice_ids`. The cohort must name
one manifest tenant and 1–1,000 unique canonical invoice UUIDs. Keep the cohort,
full plan, commands, row-level refusals and receipts outside Git; use private
directories. Each receipt path must be new and have an existing real parent.

Plan with operator materials supplied only to that command:

```sh
python -m erp_v2.importer.payables_history_cli \
  --manifest /private/manifest.json \
  --snapshot-file /private/source.dump \
  --cohort /private/cohort.json \
  --receipt /private/ap-plan.json
```

The command consumes `LEGACY_DATABASE_URL` and `MIGRATION_DATABASE_URL`, removes
them before loading owner code, and rejects serving database materials. Both
connections are bound to the manifest identities. The source transaction and
the plan destination transaction are read-only; source reads refuse RLS
filtering and bind the evidenced AP/GL namespaces explicitly. Execution uses SERIALIZABLE
isolation. Admission uses a separate nonprivileged destination login, with no
superuser, BYPASSRLS, role-management or ownership authority, including through
role membership. Schema upgrades use their own offline migration credentials.
The operator checks the exact released owner version and stamped schema heads,
then binds and verifies the cohort tenant transaction-locally before evidence
reads. Console output contains counts only. Full evidence stays in the private
receipt.

Review every refusal and compare the exact planned commands with the bound
source evidence. Every member of an apply cohort must qualify. If a narrower
cohort is justified, retain the original refused plan, record the exclusions,
and generate a new explicit cohort and plan. Never edit the old plan into an
acceptance result.

Apply the exact reviewed bytes using a new receipt path:

```sh
ERP_IMPORT_APPROVED=1 ERP_IMPORT_APPLY_OK=1 \
python -m erp_v2.importer.payables_history_cli \
  --manifest /private/manifest.json \
  --snapshot-file /private/source.dump \
  --cohort /private/cohort.json \
  --reviewed-plan /private/ap-plan.json \
  --reviewed-plan-sha256 <sha256-of-the-reviewed-plan-bytes> \
  --apply --receipt /private/ap-apply.json
```

The fixed ERP verifier rechecks actual source/destination facts; the plan hash
does not replace verification or migration authorization. Admission takes the
invoice lock and creates the obligation, historical recognition event and
permanent receipt in one owner transaction. A later cohort failure rolls the
whole transaction back. Preserve the destination and inspect its durable
receipts before retrying after any uncertain process/output failure.

Repeat the same command and reviewed plan with another new receipt path to
prove exact replay. Existing receipts must return without recreating objects or
resetting an obligation subsequently settled through legitimate operations.
Do not fabricate payments to exercise replay against historical business data;
the hosted synthetic canaries cover settlement-after-admission behavior.

Reconcile admitted invoice identities, full-face amounts, due dates, outstanding
amounts, original recognition timestamps and permanent receipts. Verify that
invoice fields and complete GL row fingerprints are unchanged. Back up and
restore the admitted result, comparing its AP evidence and ledger fingerprints.
Once historical receipts exist, schema downgrade is refused; use a forward
correction. A successful bounded cohort does not establish full AP parity or
authorize a production switch.

## Dest4 rehearsal — freeze candidate e82c89b, fresh snapshot (2026-11-13)

Freeze candidate is ERP `main` `e82c89b` (Payables a3, Billing a11),
image `sha-e82c89b` digest `sha256:2b9f806e...`. A fresh production
dump taken the same morning (`legacy-fresh-20261113T074551Z.dump`,
sha256 `9fc8fb1e...`) was restored on the test server as
`erp_legacy_fresh` and rehearsed into `erp_v2_dest4`:

- Genesis 33s, stamped 30/30 heads (`pa_0003_historical_invoice`,
  `bi_0014_opening_variance_ledger` included). Execute 14m49s,
  exit 3 by design, `complete=False`.
- Account-level GL reconciliation exact (108 accounts, 0 mismatches)
  against the fresh source. Entries 217,892; ledger 446,679.
- AP: 1,896 invoices landed. Uncaptured cohort: 1,155 of 1,212 landed
  with `supplier_document_number` NULL, 0 invented, 57 accounted
  totals-check exceptions — the same 57 as dest3. Supplier-document
  exceptions: 0.
- Identity (everyone-access ruling): fresh cohort 143 → 106 matched →
  98 eligible → 94 ready. Ready plan zero blockers; apply on dest4
  inserted 94 credentials. The dest4 app serves on the test server
  (host port 18015) for the designated real-login proof.
- Prod loopback staging was restaged to the same image from the same
  fresh snapshot: total restage 14m36s, counts identical to dest4
  (entries 217,892; ledger 446,679; AP 1,896 / 1,155 null), readiness
  database mode, tenant host 302, unknown host 400, legacy untouched.
  Staging credentials remain 0 — identity apply is a flip-window step.
- Timings for the flip window proposal: dump ~3m, restore ~4m,
  genesis <1m, execute ~15m, boot + smoke ~2m. Reconciliation and
  identity apply measured in minutes. A 2-hour window with abort if
  reconciliation is not green by T+75m is the working proposal.


## Historical AP qualification checkpoint — 2026-11-13

The retained source snapshot `327c22df...` was separately restored and qualified
with operator `e82c89b`; this is distinct from the newer Dest4 snapshot above.
The source audit verified 2,204 total invoice headers and 1,913 recognized
STANDARD invoices. Exact application/package bytes, schema heads, all ten AP
owner-table fingerprints and the 445,950-row ledger fingerprint passed. Source
RLS visibility was qualified through a restricted, read-only offline audit role;
destination admission retained its nonprivileged tenant-bound role.

The private historical AP plan requested 23 preliminary invoices and qualified
zero: 22 refused unsupported procurement evidence and one refused source amount
scale. No admission ran. Read-only diagnosis found NULL procurement references
and 64-character receipt fingerprints on those 22 imported headers, with no
source PO/receipt-line links. The source invoice table has no corresponding
receipt-fingerprint column; the generic mapper selected `sha256_row` for that
missing field. A row hash cannot supply the missing business evidence binding.

Row-hash derivations now require reviewed mapping declarations. Unsourced
business proof remains omitted when nullable or an explicit missing requirement
when mandatory. Existing source hash values, including NULL, are preserved.
The retained rehearsal and refused plan remain unchanged. The amount exception
keeps its original precision for separate review. The next historical AP attempt
requires a fresh isolated import using the corrected mapping, a newly reviewed
eligible plan, unchanged financial evidence, exact replay and recovery parity.
Full AP open-position reconciliation remains a cutover gate.

## Dest5 re-freeze rehearsal — 2026-11-13 (candidate `241b1ad`)

PR #22 invalidated the `e82c89b` freeze for AP history: the frozen
importer generated `receipt_evidence_fingerprint` values with no
source column, which the historical verifier refuses. Dest5 reran
the full import from the identical fresh snapshot
(`legacy-fresh-20261113T074551Z.dump`) with the corrected importer
(image `sha-241b1ad`, digest `sha256:2e3fabfe...`), so PR #21/#22
are the only variables against dest4.

- Genesis clean: 30/30 stamped heads match the image, cutover
  index created before execute, 344 tables.
- Execute: exit 3 by design (`complete=False`); read 1,384,806,
  written 1,339,490 — written identical to dest4. Exceptions
  70,594 (dest4: 71,253); the 659 delta is the procurement chain
  (128 purchase orders + 7 lines + 524 receipt observations) now
  named `specs_skipped_parent_not_imported` because
  `mod_procurement.bid_evaluations` is blocked on missing source
  `content_sha256`, instead of 659 per-row failures. Blocked
  specs 5 → 7 (adds bid_evaluations `content_sha256` and
  expense_policy_evaluations `fingerprint`); every unlanded row
  remains named.
- AP: 1,896 landed (741 captured document + 1,155 NULL), zero
  field mismatches, reconciliation byte-identical to dest4.
  Generated receipt fingerprints: 1,896 (dest4) → **0** (dest5).
- GL: exact — 108 accounts, 0 mismatches (ledger 446,679 lines).
- Identity re-derived on dest5 only: cohort 143 → 106 matched →
  98 source-eligible (7 password-change + 1 MFA held) → 94 ready
  (2 party + 2 employee destination mismatches held); plan 0
  blockers; 94 credentials applied on the rehearsal database.
- Runtime: dest5 app serves login 200 on the tenant host,
  unknown host 400; sessions 0 until a real staff login.
- Tax mint blocker unchanged: NTA 2025 bands unminted — legacy
  has no PAYE tax code (SD/VAT/WHT only); Track B finance item.

## Tax seed rehearsal — 2026-11-13 (candidate `92578cc`)

Ruling (Michael): tax code creation is composable in v2, so seed
from legacy taxes instead of editing legacy or the importer.
`erp_v2.tax_seed` (PR #26) creates destination codes through the
dotmac_tax ensure-service from a reviewed seed spec; band
rates/bounds/dates copy exactly from legacy `payroll.tax_band`.

- Dest5: plan clean (rolled back), apply created `PAYE`
  (INCOME_TAX, fact `income_tax`, basis `payroll`, side
  `withholding`) with a published progressive rule v1 effective
  2026-01-01 and all six NTA 2025 bands; replay from the built
  image returned the identical code/rule ids.
- Determination proof: module preview on NGN 5,000,000 gave
  NGN 690,000 (330,000 at 15% + 360,000 at 18%) with exact band
  lines.
- Prod loopback staging: same plan/apply green from image
  `sha-92578cc`; staging now carries 7 active tax codes.
- The importer execute receipt still lists the band mint
  blocker; its disposition is this post-execute seed step, which
  joins the flip sequence after identity apply.
- Policy labels are explicit in the reviewed seed spec and
  remain finance-ratifiable via rule supersession; the bands
  themselves are pure legacy evidence. Payroll `2040`
  confirmation is still owed (unchanged).

## Dest6 department-order rehearsal — 2026-11-13 (candidate `41173a3`)

Legacy carries 62 duplicate department codes. Heap-order import
landed an inactive duplicate for 9 codes, stranding 53 employees
whose canonical department then failed the FK (dest5: 513/590
employees). PR #28 adds a declared source order to the
departments pairing (active, then oldest); PR #29 forwards it
through the generic spec builder the CLI actually uses (the
first dest6 attempt proved the gap and was stopped).

Dest6 (same snapshot, image `sha-41173a3`):

- All 62 canonical departments match the HR proposal exactly.
- Employees 513 → 564 (51 of the 53 recovered; 2 exception for
  other named reasons). Written 1,344,782 (+5,292 downstream HR
  rows); exceptions 65,118 (was 70,594). One knock-on +1
  disciplinary check exception now reaches its check named.
- GL exact (108 accounts, ledger 446,679); AP reconciliation
  byte-identical to dest5 (1,896 landed, fingerprints 0).
- Identity cohort grew with the recovered employees:
  143 → 125 matched → 117 eligible → 113 ready, plan 0
  blockers, applied on dest6 only. Same 8 source-state holds
  (7 password-change + 1 MFA), same 4 destination mismatches.
- Tax seed re-applied (PAYE + 6 bands). Login surface live
  (200 tenant host / 400 unknown), sessions 0.
- HR ask is now only the four surviving department names;
  finance ask only payroll `2040` (evidence pack on hosts).

## Per-table census and the allowed-rejections gate (importer fixes 2/4)

Rulings: per-table counts in the receipt are required before a production F2 (register v3223, 2026-12-17); the
approved list and its gate were approved with "Go: build the three PRs" (register v3250).

`execute` receipts carry `table_census`, `rejection_gate`, `accepted` and `census_error`; every exception carries
`landed` and `destination_table`. Counts, table names, stable reason codes and key digests only; never a row value.

- **`table_census`.** One entry per (source table, destination table) pair that ran, one per spec that was skipped
  (`non_executable`, `unsupplied_run_constants` or `parent_not_imported`, with its snapshot row count and
  `reason_code` `spec_skipped:<reason>`), and one per snapshot table with no spec (`unpaired_tables`). CHECK 1 per
  pair: `source_rows = imported + sum(excluded) + not_applicable + distinct refused rows` (`source_rows` is its own
  `count(*)` before the first row is read; `excluded` = sub_origin, history_cutoff, straddle, unbalanced_unit;
  `not_applicable` = rows with no value in a column the spec requires, importer fix 6). CHECK 2 per destination
  table: `rows after = rows before + imported + minted` (counted by separate queries; mint steps report their own
  per-table rows). `proven` is true only on an apply where every check holds, no count was unreadable and no
  non-empty table is ambiguous. A dry run is never proven.
- **Unpaired tables.** An empty table, and the technical tables in `census.TECHNICAL_TABLES` (`alembic_version`), need
  nothing. Every other non-empty table that no spec reads is dispositioned `table_not_imported:named` (its legacy name
  points at a module that has no pairing yet) or `table_not_imported:unnamed`, and becomes a count-only gate family: it
  needs an entry with a ruling (`all_source_rows`, count = the table's rows), exactly like a refused family.
  So `accepted` can be true only when every unread table with data has a ruling, and can be true once they have.
  A declared source missing from the extract (`missing_sources`, code `source_missing`) and every mint step that was
  refused, has blockers or deliberately excluded Sub-origin rows (`mint_steps`; codes `mint_refused`, `mint_blocked`,
  `mint_excluded_sub_origin` plus `:<step>`) are gate families too.
- **Allowed rejections.** `--allowed-rejections FILE --allowed-rejections-sha256 SHA` (both or neither; the go quotes
  the sha). JSON `{version: 2, mode, purpose, snapshot_sha256, candidate_revision, history_cutoff, excluded: [...], families:
  [...]}`. A family is `{source_table, destination_table, column ("*" = any), code, rule, count, keys_sha256,
  ruling, scope}`; the ruling must read `register v<number> ...` and the scope is `rehearsal` or `production`
  (importer fix 5; see below). Rule `exact`: distinct row count and sha256 of the sorted
  keys must equal the entry. Rule `all_source_rows`: for a policy refusal, the count must equal every source row of the
  table; for a count-only family (skipped spec, unread table, missing source, mint step) the count must equal the
  entry (no digest). `excluded` lists, per pair, the non-zero excluded counts by kind, and `history_cutoff` the run's
  cutoff: both must equal the run. Anything unlisted is allowed 0. The list is checked against the manifest and the
  run mode BEFORE any write. It lives in the run packet, never in the repository.
- **`accepted`** = census `proven` and gate `passed` and `ledger_complete` and no unreadable source and a complete
  Sub-origin check. Without a list it is false. `complete` and `ledger_complete` keep their meaning.
- **Exit codes.** With a list on an `--apply` run: **0** accepted, **4** gate failed (`rejection_gate.violations`),
  **5** gate passed but not accepted (census unproven, ledger incomplete, Sub-origin incomplete, unreadable source,
  census error). Otherwise exit 3 keeps its old meaning ("incomplete"), which a run with real refusals always has: the
  packet must read the receipt's `accepted`, never infer it from the exit code.
- **A census failure never loses the receipt.** Anything that fails after the commit is named in `census_error`, the
  census is unproven and `accepted` is false.
- Every run writes `<receipt>.allowed-rejections.candidate.json` (mode 600, rulings blank, so it cannot be used as is)
  for review. Production sequence: final extract into a scratch database first, compare with the last approved list,
  approve differences and the list's sha256, then the real apply must match exactly.

### Importer fix 5: list scope, run purpose and the landed-value check

- **Scope and purpose (format version 2).** Every list entry carries `scope`: `rehearsal` (the ruling holds only for a
  rehearsal) or `production` (a permanent ruling). The list carries `purpose` (`rehearsal` or `production`); a
  `production` list cannot hold a `rehearsal` entry. The run declares its own purpose in the snapshot manifest
  (`"purpose": "rehearsal" | "production"`). With a list, a manifest that declares none is refused before any write, on
  a dry run and on an apply (fail closed). The list's purpose must equal the run's, and a production run refuses any
  `rehearsal` entry. The candidate list written for review carries the run's purpose and a blank `scope` per entry, so
  it cannot be used as is. The version 1 format is refused.
- **The importer cannot know which server is production.** The receipt shows the declared purpose at the top level
  (`purpose`, next to `accepted`; also `manifest.purpose` and `rejection_gate.purpose`). A production run whose manifest
  says `rehearsal` is accepted for a rehearsal. **The packet must check** that the manifest purpose and the receipt's
  `purpose` equal the purpose in the go, and a production packet must accept only `production`.
- **Later cutover steps.** The strict manifest readers (identity, AR opening, AP history, AP recognition, settled AP,
  claims opening: `identity_cli._manifest`; the tax seed: `tax_seed._manifest`) accept the five keys plus exactly one
  optional `purpose` (`rehearsal` or `production`); any other key, and any other purpose, is still `invalid_manifest`.
  One manifest can therefore serve the whole cutover.
- **Landed-value check.** After the specs and mints, the destination columns whose value the owning Starter module reads
  as a closed vocabulary (`landed_vocabulary.landed_vocabulary()`) are checked against the installed, locked module
  enums: project, project-task and template-task status and priority, template dependency type, ticket status and
  priority, item and valuation costing method, serial, lot and reservation status, form field type, form answer field
  type snapshot, form submission status, approval request state and decision action, agreement status. A row holding
  any other word makes `table_census.proven` false (`failures.landed_values_unreadable`; counts only, never the word,
  in `table_census.landed_values`). It is not a gate family, so no ruling can accept it. A check that could not run
  (`landed_values_check_unavailable`, including a vocabulary table that the destination metadata does not carry, or
  `landed_values_check_not_run`) is unproven too: the check is never skipped.
- **STANDARD_COST items without a cost.** Items still land (a refusal would drop their lots, serials and balances), but
  Starter refuses to receive or issue them. They are counted as the gate assumption `assumption:item_standard_cost_missing`
  (source `public.item`, destination `mod_inventory.items`), which needs a ruling. Finance fixes the cost or the method
  in v1 before the final extract; production needs 0.
- **Closed maps** (`status_maps.py`): project status and priority, ticket status and priority, item costing method,
  valuation costing method, serial status, form field type (and the answer's snapshot), form submission status.
  `REPLIED` lands as `open` (Michael, 2026-12-19: v1 uses it for "we replied" and for Sub's "in progress"; the importer
  cannot tell them apart and `waiting_on_customer` would pause the service clock). `VOIDED` form submissions and any
  serial status other than AVAILABLE/ISSUED are named refusals.
- **Dates.** Project `start_date` and `end_date` land as `starts_at` and `due_at`: date only, stored as 00:00 UTC.
  `execute` runs `SET TIME ZONE 'UTC'` on the destination connection (PostgreSQL) straight after it opens and commits
  it, so the value does not depend on the server default. Compare these as dates, never as instants.
- **Excluded counts carry no scope.** The list's `excluded` block is bound by exact count, so it cannot drift, but the scope
  rule does not cover it: the reviewer reads it for a production list.

### Importer fix 6: project tasks

- **What lands.** v1 `pm.task` lands in `mod_projects.project_tasks` next to the v1 milestones (two sources, one
  destination), and each assigned task gets one `mod_projects.project_task_assignees` row through the employee-to-person
  map. Task code, actual hours, percent done, actual start date and the ticket link stay in the v1 archive.
- **Judged as a whole before landing** (`project_task_basis`). Refused by name (`transform_queue:<code>`, one row each in the
  census and the gate): `project_task_parent_other_project`, `project_task_parent_missing`, `project_task_parent_cycle`,
  `project_task_parent_refused` (a task whose parent was refused, down the subtree), `project_task_title_unusable`,
  `project_task_hours_unusable`, `project_task_id_collides_with_milestone`, plus the closed word maps
  (`project_task_status_unmapped`, `project_task_priority_unmapped`, `project_milestone_status_unmapped`: v1 `MISSED`
  milestones, unknown, lower-case and NULL words). A task whose project did not land is refused by the foreign key guard
  on an apply. Parent links are set after every task has landed.
- **Counted conditions** (gate families `assumption:<code>`, each needs a ruling): `task_hours_fraction_kept_as_residue`
  (the whole-hour part lands; the fraction is never rounded and is kept as residue), `task_end_date_not_carried` (an actual
  end date on a task that is not COMPLETED), `task_done_without_end_date`. The census entry of the assignee pairing carries
  `not_applicable` (tasks with no assignee): `source_rows = imported + not_applicable + distinct refused rows`.
- **Reconciliation** (`project_tasks.reconcile(source, destination)`, SELECT only; ids, counts and status words): source
  tasks = landed + refused, per project and per v1 status word (landed with the mapped v2 word), assigned v1 tasks =
  assignee rows of the tasks that landed, and the exact fractional hours that were not landed. A refusal is counted from
  the judgement itself (the judged reasons, the status and priority maps, `project_not_landed`), never as source minus
  landed: a task that is absent for no reason is the finding `task_missing_without_a_reason` and `balanced` is false.
  Landed tasks are also compared on project, status word, parent link (`parent_link_differs`) and assignee through the
  v1 employee's person id (`assignee_differs`); an assignee whose person never landed as a party is refused by name
  (soft parent) and is not expected. Such tasks are counted and named by task id
  (`assignee_person_not_landed`, `assignee_person_not_landed_tasks`; small fixes 7), and an assignee row that exists for
  one of them anyway is the finding `assignee_row_for_person_not_landed`, so one lost row plus one wrong extra row can
  no longer cancel out in the totals. It is not wired into `execute`; the packet runs it over the landed destination and
  the snapshot.
- **Dates.** `starts_at`, `due_at` and `completed_at` are dates at 00:00 UTC (the UTC session pin of fix 5; `completed_at`
  is written as an explicit UTC midnight, so it does not depend on the session). Compare as dates.

### Stock history (importer PR 123, review-fixed)

Design `c0-asset-stock-design` section 2, Michael's go of 2026-12-19 (register v3334, rulings v3328: named correcting
lines). v1 `inventory_transaction` (8,702 movements) lands in `mod_inventory.stock_movements`. **Nothing is posted and no
ledger line changes.** Every movement lands or is listed by id once; nothing is dropped for an opening balance.

- **The rule** (`importer/stock_history.py`, checked against the v1 code: `wac_valuation`, `balance`, `count`).
  (1) The landed change is v1's quantity after minus before, never the stored quantity (whose sign depends on the type),
  so a break between neighbours refuses nothing. (2) Order: a row with an ERPNext name (v1 `sync_entity`, else the row's
  `erpnext_id`) goes by name, then date, creation, id; **a row without a name goes by CREATION time first** (design rule
  2), because v1 dates a count at 00:00 of its day and by date alone it would be replayed before the same day's earlier
  issue. Named rows come first. (3) A stock count (a COUNT_ADJUSTMENT, or an ADJUSTMENT whose before equals its after
  **and whose stored quantity is 0**) sets the level: it lands as counted level minus the running level, or is listed
  (`stock_count_no_change`) when that is zero; an ADJUSTMENT with before = after and a quantity is listed as
  `stock_movement_no_change`. (4) A history that starts above zero, or would go below zero before its first count, gets
  ONE named opening line. (5) If v2's end differs from v1's on-hand (`get_on_hand`, the stored quantities signed by type,
  **never plus the starting stock**), ONE named cutover line covers the difference, unless v1's figure is a known error
  (below). (6) Only a history whose v1 on-hand is itself negative, or that a count leaves below zero, is refused, whole,
  by name; both keep the census unproven and no ruling can accept them.
- **One hold rule: v1's figure must be PROVEN, or the history is held** (`_figure_is_proven`). v1 adds every RETURN to
  its on-hand and ignores the quantity of an ERPNext count, so its figure can contradict its own movements. Instead of
  listing known mistakes, the rule proves the figure: the recorded before/after steps of the imported (ERPNext) rows
  must join into one unbroken path from 0 to the figure v1 took over, v1's own rows must join from there to v1's
  figure, and where the steps alone do not fix the ends the order by name and by date must join too; or a later whole
  count (a COUNT_ADJUSTMENT with no lot, or a count line POSTED after the last imported row in
  `inventory_count`/`inventory_count_line`) exists after every imported row and v1's steps after it join. A supplier
  return, a count that disagrees, starting stock used up first, a missing row or a one-lot count all break the path. A
  held history gets **no cutover line**: v2 keeps the level the movements reach, never below zero. Where the recorded
  steps of the imported rows fix where they begin, that is the stock the history started with (an issue of 10 from 10,
  then receipts of 5 and 8, lands at 13 while v1 shows 3). When no row is recognised as imported, all rows are used. A
  path that returns to its own start needs name order and date order to agree on where it begins. Otherwise the start is
  guessed from the rows (only the part of an opening line above the stock the history started with is taken back). It is counted as
  `stock_history_needs_store_count`, one per history, a gate family a **rehearsal** can rule (scope `rehearsal`), and the
  receipt (also a dry run) gives `held_by_reason` (`lot_count`, `steps_do_not_join`, `order_unproven`, `count_not_final`)
  so the store's list can be sized. In a run whose purpose is not `rehearsal` it also keeps the census unproven
  (`failures.stock_history_needs_store_count`). The limit: when ERPNext names are out of time order, the dates are
  equal and the history holds a count or nets to zero, the data holds no proof either way. The final extract must
  include `inventory_count`, `inventory_count_line` and `sync.sync_entity`.
- **Where the code differs from the design (the stricter reading is taken).** v1 infers a sign from the stored
  quantity when a movement's before equals its after; here such a movement (other than a count) is listed, never
  guessed. v1's valuation sets the level only for before = after with a total cost and a level above zero; design test 4
  needs a COUNT_ADJUSTMENT with before not equal to after to set it too, so both are counts. Names are ordered by code
  point, not the database collation. The cutover date is the latest **creation** time of the extract (the manifest holds
  no cutover date; a mistyped movement date cannot move every line).
- **Named lines** are `adjustment` movements (never a receipt, issue or sale) with `source_ref`
  `legacy-stock-line:<opening_line|cutover_line>:<item id>:<warehouse id>`, deterministic ids (uuid5 of the step, tenant
  and reference), no lot, `created_at = updated_at = occurred_at`. The opening line is dated one microsecond before the
  history's first movement and takes the history's first recorded cost; the cutover line takes the running average. They
  are made by the mint step `stock_history_lines` (post mint, runs with `--mint`, after the movements); a reference
  already present is `existing`. Without `--mint` the receipt says `named_lines_not_made` and the run is not accepted.
- **Refused by name** (`transform_queue:<code>`, one family each in the census and gate):
  `stock_history_v1_on_hand_negative`, `stock_history_negative_after_count`, `stock_movement_no_change`,
  `stock_count_no_change`, `stock_transaction_type_unmapped`, `stock_movement_quantity_unusable`,
  `stock_movement_cost_unusable`, `stock_movement_date_unusable`. `kind` is checked after landing
  (`landed_vocabulary`, `MovementKind`: the module has no database check).
- **Counted conditions** (gate families `assumption:<code>`, each needs a ruling): `stock_count_landed_as_computed_change`,
  `stock_return_landed_as_decrease`, `stock_movement_cost_estimated`, `stock_movement_cost_capped`,
  `stock_movement_value_released_at_zero`, `stock_movement_receipt_cost_missing`, `stock_history_needs_store_count`,
  `stock_order_without_erpnext_name` (each unnamed row whose `source_document_type` is an ERPNext voucher type), and from
  the mint `stock_opening_line_minted`, `stock_cutover_line_minted`, `stock_named_line_cost_missing`,
  `stock_named_line_without_lot` (a line for a history that moves lots carries no lot), `stock_line_history_parent_not_landed`.
  A source read that fails for any reason except "undefined table/column" stops the run; it is never read as "absent".
- **Receipt.** `stock_history` holds counts only (including named and unnamed ERPNext movements and the histories needing
  a store count). The affected histories (item and warehouse codes, `v1_shown`, `movements_say`, v1's last recorded
  quantity, what each needs, every listed movement id by reason) are in the mode-600 side file
  `<receipt>.stock-histories.json` (sha256 in the receipt); a history whose last recorded quantity differs from the figure
  v1 shows is listed too. Codes never reach a log. A dry run lists them too.
- **Reconciliation** (`stock_history.reconcile(source, destination, tenant=...)`, SELECT only, ids and counts): every v1
  movement id is landed or listed with a reason once (`balanced`); per history the landed quantity (named lines included)
  equals v1's on-hand **read again by SQL** (a history needing a store count is compared with its replay), and the landed
  value ends where the replay says; a history that landed in part (a lot did not land) is `history_partly_landed`; per
  lot, v1's sum against landed. The gap to ledger account 1300 is split into named causes (`counts`, `no_journal`,
  `named_lines`, `cost_adjusted`, `posted_returns` (v1 debited a posted supplier return to stock), `ledger_without_movement`)
  and `unexplained`, which is shown and never plugged. Not wired into `execute`.
- **Stock balances are NOT rebuilt (production import blocked).** `mod_inventory.stock_balances` is a projection the
  module owns. The importer writes movements only, so after this import **stock totals are not yet rebuilt**: v2's
  stock page is empty and an issue fails as "0 available". The module's `rebuild_balance` (and every other write
  function of `dotmac_inventory.service`) imports `dotmac_kernel.db`, which the kernel refuses under the strict runtime
  binding every v2 process uses, so the rebuild cannot run until Starter's inventory package stops importing it. **The
  production import stays blocked until a rebuild command exists and works.** The command follows in its own PR;
  nothing here loosens the binding or sets a dummy URL. The block is enforced, not only written: every run whose purpose
  is not `rehearsal` and that carries stock movements has the census failure `stock_balances_not_rebuilt`, which keeps
  it unproven. The follow-up PR removes the failure together with the working command.
- **For the store and Finance.** v1 has no screen that creates a supplier return, so no new ones appear; a v1 count
  repairs the old ones. Count first the histories listed as needing a store count (supplier returns, ERPNext counts,
  histories that started above zero), the negative ones and the ones whose last recorded quantity differs; an item v1
  shows at zero or below needs a full count: **tick "full count"** (a count added by hand for such an item makes v1
  assume 0 and show a wrong figure). Finance: v1 posts every RETURN as goods coming in, so account 1300 may be too
  high by twice their cost; check whether they have journals and correct with a normal reviewed journal.
- **Open points.** (a) Named lines carry no lot, so a lot whose v1 quantity differs from v2's is reported, not fixed.
  (b) Whether the store can count every listed item before the switch is Michael's decision; the code holds a production
  run until they are counted.

#### Stock history: the packet (review rounds 2 and 3)

- **The cancelling line.** For a history needing a store count, the cutover line only takes back the importer's own
  extra opening stock, and only when no count follows (a count already absorbs it): it never takes the level below
  zero and is counted as `cutover_lines_cancelling_an_opening` in the receipt. The side file gives `settled_by` per
  history (`count_movement`, `posted_count_line` or none) and the receipt counts `settled_by_count_movement` and
  `settled_by_posted_count_line`. `movements_say` is what the movements alone reach, without the importer's own
  opening stock.
- **A count of one lot** (a `COUNT_ADJUSTMENT` with a lot) always holds the history. v1's count sheet never makes lot
  lines, and a lot line typed in has a system quantity of 0, so the difference is the whole counted quantity and v1
  adds it to the item. A later count cannot clear it safely, because the same sheet can post a whole-item line after it.
- **What the store must do.** Count the **whole warehouse, with no location chosen, and never enter a count for a single
  lot.** A count of one lot, or one shelf location, is not a count of the item: a lot row or lot line is ignored when settling, and a one-location count
  cannot be told apart in the extract, so it would settle the whole item wrongly. Inactive items that hold stock are
  settled in v1 first (re-activated, or counted to zero).
- **Order of the packet.**
  1. Run a **production** dry run first and read `failures.stock_history_needs_store_count` in the receipt census.
     Go on only at 0. Every purpose other than `rehearsal` is held by it.
  2. Run the import with `--mint`. `named_lines_not_made` is 0 only when the `stock_history_lines` step ran and was
     neither refused nor blocked; a refused step leaves the count at the planned lines and the run is not accepted.
  3. **Stop: stock totals are not yet rebuilt.** The rebuild step does not exist in this PR (see above), so a
     production import does not go on until it does and works.

### Importer fix 7: the asset register without values

- **What lands.** v1 `fa.asset` lands in `mod_assets.assets` (code, name, kind, state, condition, serial number, tag,
  site id, acquisition date) and v1 `hr.asset_assignment` in `mod_assets.asset_assignments` (who holds it, with the end
  date, the expected return date, both conditions and the transfer link). Ids are kept. **No value lands:** cost,
  depreciation, impairment, revaluation, book value, life, method, start date and currency wait for Finance's signed
  list and a Starter finance change (a held book). No book, depreciation line, accounting event, consequence or journal
  row is created, so no asset can be depreciated or posted by this step.
- **Values are accounted for, never dropped and never refused.** Every v1 asset that holds a figure (any money column
  other than zero, or a depreciation start date) is counted in `asset_values_waiting_for_signed_list`; assets with no
  cost figure at all in `asset_cost_missing_waiting_for_signed_list`. Both are counted over every source asset, a refused
  one included, because the signed list covers all of them. They are counts of assets, never an amount.
- **Refused by name** (`transform_queue:<code>`, one row each in the census and the gate): `asset_state_unmapped` (closed
  map; unknown, lower-case and NULL words), `asset_code_unusable`, `asset_name_unusable` (blank or over-long),
  `asset_assignment_status_unmapped`, `asset_assignment_condition_unmapped`,
  `asset_assignment_two_active_for_one_asset` (both assignments), `asset_assignment_active_with_end_date`. An assignment
  whose asset did not land is refused by the foreign key guard, and one whose holder never landed as a party is refused as
  `foreign key parent absent in destination parties (soft_parent:custodian_id)` (the asset still lands).
- **Counted conditions** (gate families `assumption:<code>`, each needs a ruling): `asset_serial_withheld_duplicate` and
  `asset_tag_withheld_duplicate` (shared by two landing assets, withheld from both, assets land),
  `asset_location_reference_without_site` (the site id lands, the name waits for Starter people 0.1.0a3),
  `asset_parent_link_not_carried`, `asset_holder_without_active_assignment`, `asset_holder_differs_from_active_assignment`
  (source `public.asset`), and `asset_assignment_closed_without_end_date` (source `public.asset_assignment`).
- **The vehicle entries** (`legacy-vehicle:` source references, made by the `vehicle_assets` mint after the specs) are
  outside all of this: no cost, no book. The reconciliation counts them apart (v1 assets + minted entries = v2 assets).
- **Landed-value check.** `mod_assets.assets.state` and `.condition` and `mod_assets.asset_assignments.status`,
  `.condition_on_issue` and `.condition_on_return` are on the list read from the locked dotmac-assets enums.
- **Reconciliation** (`asset_register.reconcile(source, destination, tenant_id=..., receipt=...)`, SELECT only; counts, state
  words and table names): source assets = landed + named refusals; destination assets = landed + minted vehicle entries;
  source assignments = landed + named refusals; the six finance tables (depreciation runs, books, depreciation lines,
  events, consequences, consequence lines) hold no row. Every landed asset is compared with v1 on code, name, kind,
  condition, site, acquired date, state, serial and tag; every landed assignment on asset, holder (the employee's
  person, not just some landed party), start, end and expected-return dates, both conditions and the transfer link
  (a link to an assignment that did not land is lost and named). An asset or assignment that v1 never held, or that the
  judgement refuses but the destination holds, is a finding. An asset absent for no reason is
  `asset_missing_without_a_reason`; an unreadable finance table is a finding, never zero.
- **It runs at the end of `execute`** (review R-4), over what an APPLY landed, only when the run landed the register tables.
  The result is the receipt section `asset_register_reconciliation` (`ran`, `balanced`, `reason`, `error`, `assets`,
  `assignments`, `value_rows`, `findings`). Findings are grouped as kind, scope and count, never one line per row. Its
  totals (source, landed, refused, for assets and for assignments) are compared with the receipt's own transform totals;
  a difference is the finding `receipt_total_differs`. Cases:
  - **apply, balanced:** `ran: true, balanced: true`.
  - **apply, not balanced, cannot run, raises, or only one of the two tables ran:** `balanced: false` (with `reason`
    `reconciliation_raised` or `only_one_register_table_ran` where it applies). The run is `complete: false` and
    `accepted: false`; the receipt is still written. Both the source read and the destination read are in savepoints.
  - **dry run:** nothing is written, so nothing is compared: `ran: false, balanced: null, reason: dry_run`. It is never a
    pass and never a failure, and does not affect `complete`.
  - **neither table in the run:** the section is `null`; the gate still lists the missing tables.
  Totals are compared, not reasons: after the custodian guard an assignment can carry a different name here and in the
  receipt. **The run packet must:** on an apply, stop unless `asset_register_reconciliation.balanced` is **true**
  (`false` and `null` both stop; `null` on an apply means the section is missing), and record its totals next to the
  census. For a dry run it must read `reason: dry_run` as "not checked", not as a pass. Before the final extract the
  packet must also confirm that `serial_number`, `barcode`, `custodian_employee_id` and `returned_on` exist in the
  extract (a missing column reads as blank and the check cannot see it), and, if
  `asset_serial_withheld_duplicate` is not 0, compare those serials with the vehicle chassis numbers (M-2).
- **Depreciation runs.** Every v1 depreciation run is refused by name (`depreciation_run_not_migrated`, source
  `public.depreciation_run`, destination `mod_finance.depreciation_runs`): they are evidence in the snapshot only.
- **Merged states.** FULLY_DEPRECIATED lands `in_service`, IN_STORE and NOT_IN_USE land `registered`, UNDER_REPAIR lands
  `out_of_service`; the three counts `asset_fully_depreciated_lands_in_service`, `asset_in_store_lands_registered`,
  `asset_under_repair_lands_out_of_service` keep the lost distinction visible. The book step must use v1's status
  word and the signed list, never the v2 state.
- **Not covered here.** Opening books and any value (Finance's list, Starter finance 0.3.0a1); the site name (people
  0.1.0a3); asset classes; the 266 undumped v1 tables; the other pairings that copy upper-case v1 words into lower-case
  columns (asset disposals, purchase orders, RFQs, supplier quotations, bid evaluations, expense claims: the #122
  review, section 5).

### Importer small fixes 7

- **Deleted ticket comments.** v1 deletes a comment by setting `is_active` false (NOT NULL, default true; the row stays).
  The `ticket_comment_basis` map refuses those by name, `transform_queue:comment_deleted_in_v1`, one row each in the census
  and the gate; they never land. The map reads only the two flags, never the text. Other v1 tables whose `is_active` stays
  residue are listed in the PR text; only ticket comments are changed here.
- **Asset custodian.** An asset assignment whose custodian never landed as a party is refused by name
  (`foreign key parent absent in destination parties (soft_parent:custodian_id)`), like a task assignee. The v2 asset
  has no custodian column, so the asset still lands without that holding.
- **Task reconcile.** See the reconciliation paragraph above: tasks whose person never landed are counted and named.
- **Statutory component without an abbreviation.** Its percentage rule is refused by the rule map and now gets no basis
  rows either (the statutory list is read over every component, not only those with an abbreviation).

#### Importer small fixes 7, second part (activity flags of the v1 review)

- **Customers** (`customer_status_by_active_flag`). v1 `is_active` true lands `ACTIVE`, false `SUSPENDED`; nothing lands
  `PROSPECT` and nothing is `CLOSED`. An inactive customer is never refused (the AR opening needs the account). The map
  alone does not block invoicing a `SUSPENDED` customer in v2; that is an ERP v2 follow-up to land before AR goes live.
  After the import, customers by status must equal v1's active and inactive counts and no row may be `PROSPECT`.
- **Five reference tables** (`active_retired_status_by_active_flag`): pay components, pay structures, tax jurisdictions,
  tax codes and bank institutions land `active` or `retired` from v1 `is_active`. A NULL is possible in v1 only for pay
  components and pay structures (nullable columns), and v1 treats NULL as off, so for those two a NULL lands `retired`
  (`pay_catalogue_status_by_active_flag`; a refusal would have taken the structure's assignments and payslips with it);
  for the other three a NULL is the named refusal `transform_queue:active_flag_unmapped`. Retired counts must equal v1's
  inactive counts (for pay components and structures: rows where `is_active` is not true), and this is checked before `tax_seed`, which needs exactly one `active` jurisdiction per tenant: a
  tenant whose v1 has none active, or more than one, still stops there by design.
- **Warehouses** keep their receiving and shipping switches (`allows_receipts`, `allows_issues`).
- **Deleted qualifications and vehicle incidents** are refused by name, `qualification_deleted_in_v1` and
  `incident_deleted_in_v1` (maps `qualification_basis`, `vehicle_incident_basis`; no text is read), like
  `comment_deleted_in_v1`. Each count must equal the count of inactive rows in v1. All three codes need the gate ruling at
  rehearsal.
- Out of this change: the asset assignment status and condition words (see the asset register section above), and the review's follow-ups.
