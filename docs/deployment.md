# ERP v2 deployment packet (Gate 5)

Status: packet prepared 2026-11-09 after Gate 4 terminal receipt
(candidate `4a38b05`). The traffic switch itself needs Michael's
explicit flip-day confirmation after the readiness list below.

Beside-legacy staging DONE 2026-11-09, restaged 2026-11-10 at
merged main (candidate `7cc60ea`, PR #1+#2 landed; restage
receipt `restage-receipt.json` beside the original
`prod-receipt.json`, outcomes identical: written 1,342,827,
exact parity). The guarded launcher now also requires the
runtime materials in `/root/erp-v2-candidate/materials.env`
(platform DSN via a narrow `platform_api` login, root domain,
32-byte secrets, trusted hosts, seeding off). Original
staging record (candidate `0721ce9`):
`erp_v2` database and `dotmac_erp_v2_app` run on the prod host,
loopback `127.0.0.1:8013` only, imported from snapshot
`legacy-20261109T104205Z.dump` (sha256 `b5e75399...`, receipt
at `/root/erp-v2-candidate/prod-receipt.json` on the host:
written 1,342,827, exact ledger parity, JE0001/JE0002 POSTED).
nginx and legacy are untouched; the staging copy goes stale
from the snapshot moment and is discarded at the flip.
Operator files live in `/root/erp-v2-candidate/` (env files
600, compose copy, dump, logs). Prod-specific mechanics proven
there: genesis needs `erp_owner` to be a member of
`app_admin`/`app_user` (migrations ALTER ... OWNER TO them);
runtime connects as dedicated login `erp_v2_runtime`
(NOBYPASSRLS, member of `app_user`) so the shared `app_user`
password is never reused; database traffic goes over the
`dotmac_default` compose network by container name because
host-gateway to the published PG port is firewall-blocked; the
snapshot copy has RLS disabled so the least-privilege reader
role can read it (legacy RLS untouched).

## Current production topology (surveyed read-only 2026-11-09)

- Host `dotmac-erp` (149.102.158.167), nginx `erp.dotmac.io` ->
  upstream `dotmac_erp` -> `127.0.0.1:8003` -> container
  `dotmac_erp_app` (`ghcr.io/michaelayoade/dotmac_erp`, port 8002).
- Writers: `dotmac_erp_app` (web), `dotmac_erp_worker` (Celery),
  `dotmac_erp_beat` (Celery beat). Compose project at `/root/dotmac`
  (`docker-compose.yml` + override).
- Database: `dotmac_pg_local` (postgis 16) published on `9001`;
  legacy DB `dotmac_erp` (9.2GB, single DOTMAC tenant
  `00000000-0000-0000-0000-000000000001`).
- Neighbours that must not be touched: `dotmac_traccar(+_db)`,
  `dotmac_erp_redis`, `dotmac_erp_vmagent`, `promtail`, host
  postgres/mariadb/redis on loopback.

## Candidate shape

- One web service: `uvicorn erp_v2.main:app` (see repo
  `Dockerfile`). There is no Celery worker in erp_v2 today; module
  async work runs through kernel mechanisms in-process. Legacy
  Celery jobs (payroll runs, Sub/Academy sync, banking sync) have
  no erp_v2 equivalent yet — they stop at the flip and are named
  in the surface-gap list.
- Database: new database `erp_v2` in `dotmac_pg_local` (legacy
  `dotmac_erp` untouched as rollback). Roles mirror rehearsal:
  migration owner `erp_owner` (CREATEROLE+BYPASSRLS,
  non-superuser, member of `app_admin`/`app_user`) for
  genesis/import only; runtime `erp_v2_runtime` (dedicated
  login, NOBYPASSRLS, member of `app_user`; posture enforced at
  startup by `erp_v2.database`). `MIGRATION_DATABASE_URL` never
  enters the app container env.
- Tenant host: `erp.dotmac.io` resolves via a verified
  `tenant_domains` row (custom domain), proven at Gate 4 + packet
  prep. Root-domain default (`localhost`) is not relied on.
- Cutover DDL right after genesis (see `docs/rehearsal.md`):
  `ix_cutover_ledger_tenant_journal` index.

## Env inventory (names only; values via host env file, never Git)

- `DATABASE_URL` (app_user), `APP_PORT` (container 8000 default;
  compose publishes loopback only), `ERP_WEB_ENABLED=true`.
- Kernel/platform: `PLATFORM_ROOT_DOMAIN`, session/secret keys
  per kernel config, `ENVIRONMENT=production`.
- Import-time only (flip shell, never app env):
  `MIGRATION_DATABASE_URL`, `LEGACY_DATABASE_URL`,
  `ERP_IMPORT_APPROVED`, `ERP_IMPORT_APPLY_OK`,
  `ERP_ENROLMENT_ACTOR_ID`, `ERP_PAYROLL_NET_PAYABLE_ACCOUNT_REF`.
- Integration secrets (SMTP/PSP/Sub/Academy) stay unset at flip
  until their v2 surfaces are wired; outbound writers off.
- Academy completion receiver (`POST /integration/academy-sync/completions`)
  authenticates with a kernel machine credential (`X-Api-Key`), exact scope
  `academy_sync.completion:write`, `source_application`
  `dotmac_academy_app`. Names only: `ACADEMY_SYNC_TENANT_ID` (non-secret
  tenant UUID), `ACADEMY_SYNC_SOURCE_SCOPE_REF` (default `dotmac`),
  `MACHINE_CREDENTIAL_HMAC_KEY` (the kernel's held verification secret,
  >= 32 bytes, distinct from the session secrets; optional, and unset keeps
  the route closed with `not_configured`; empty is treated as unset). The
  former shared-secret `ACADEMY_SYNC_WEBHOOK_SECRET` and the HMAC
  `X-Webhook-Signature-256` path are removed. A credential whose
  `source_application` is not `dotmac_academy_app` is refused (403).
  The receiver was unconfigured at flip, so no deployed caller depends on
  the old path.

  Cut-over (nothing here is done by this change):
  1. Credential issuance needs the follow-up issuance tool. Never issue
     credentials by hand in a container shell.
  2. Switching Academy's sender to `X-Api-Key` is an Academy code change and
     needs Michael's approval under the Academy freeze.
  3. Academy's `erp_webhook_secret` also signs its webhook to the legacy ERP
     (Academy `app/services/erp_sync.py`), so do NOT delete it with this
     change. Retire it only after the legacy ERP webhook is retired.
  4. Rotating `MACHINE_CREDENTIAL_HMAC_KEY` invalidates ALL machine
     credentials (every stored digest is keyed by it); they must be
     re-issued, so rotate only with a re-issue plan.

## Flip-day sequence (ready packet + explicit flip-day go required)

22m56s measures importer execute only. Measure the full window including
fencing/draining, dump, restore, clean genesis, index, import, reconciliation,
identity/sign-in, switch and rollback allowance. Set a latest abort time.

1. Bind the image digest, candidate revision, source/scratch/destination
   database identities and tenant extent. Check the actual dump checksum
   and observed DB identities against the manifest; the manifest alone
   does not independently establish them. Verify exact stamped revisions
   against the candidate `EXPECTED_STAMPED_HEADS`, not just a head count.
2. Put ingress in maintenance, fence inbound integrations and suppress
   writer restarts. Drain in-flight web/Celery work and define queued/retry
   disposition. Stop legacy beat, worker and app; prove no remaining
   writer sessions or external writers before the final dump. Preserve
   Redis and neighbour services. Maintenance/write fencing must be tested.
3. Stop the staging candidate and preserve its evidence. Explicitly
   identify and dispose ONLY the stale staging destination and scratch
   source, never legacy `dotmac_erp`. Recreate the isolated destination
   empty; migration upgrade does not clear an already imported database.
4. Take the final read-only dump after fencing, checksum it, and create
   the manifest. Restore into the isolated scratch source and verify
   restore completion and observed source identity.
5. Genesis the clean destination from the exact image. Verify stamped
   revisions, create `ix_cutover_ledger_tenant_journal` BEFORE execute,
   and install the verified tenant-domain mapping.
6. Execute the bound import with minting and reviewed inputs. Unexpected
   exits, timeouts, or new unreviewed findings abort. Exit 3 is incomplete,
   not accepted: require a documented disposition and reconciled impact
   for every exception class, blocked/skipped spec, missing/ambiguous
   source and refused mint. Apply commits per spec/transition; failure
   can leave partial data. Preserve evidence and rebuild cleanly before
   retrying; never blindly rerun into a partially populated target.
7. Reconcile GL by account/period, debit/credit, AR/AP open positions,
   payroll run/YTD liabilities, inventory quantities/value, identities,
   grants and receipt counts. Aggregate ledger equality alone does not
   establish completeness. Unexplained differences abort.
8. Verify runtime settings without printing values: guarded
   `python -m erp_v2.runtime`, `ENVIRONMENT=production`, required
   JWT/session/CSRF materials, explicit trusted hosts/root domain,
   disabled seeding, least-privilege app/platform DSNs and no migration
   or source credentials in the app process. Compose `--env-file` alone
   does not forward unlisted variables. First prove on the test server.
9. Prove identity/credential/grant enrolment and real existing-staff login
   against the rebuilt destination. Party import and login redirects
   are insufficient. Exercise authorized workspaces, unauthorized denial,
   unknown-host rejection and readiness in database mode.
10. While public access and business writes remain fenced, test nginx
    config, switch upstream, reload and perform operator-only HTTPS smoke.
11. Record the go/no-go and only then explicitly open public access and
    business writes. Preserve the final receipt, manifest, digest and times.

### Rollback boundary

Before any v2 business write: fence/stop v2, restore and test the legacy
nginx upstream, prove legacy DB unchanged, restart legacy app/worker/beat
under the recorded queue policy, smoke and reopen ingress.

After any v2 business write (including leave/integration writes): fence v2
and preserve its DB, receipt and audit facts. Never drop it or simply
restart legacy, which would lose accepted facts. Reconcile/replay writes
through supported contracts or forward-fix before reopening writers.
Rehearse this post-write recovery procedure before enabling writes.

## Surface gaps accepted at flip (read before confirming)

erp_v2 serves read workspaces (People, Finance, Payroll,
Inventory) plus leave write flows and the Academy completion
receiver. It does NOT yet serve: legacy operational writes for
invoicing/AR collections, AP payments, procurement execution,
payroll run execution, banking sync (Mono), Sub staff sync,
ERPNext sync, FCM — their data is imported and visible, their
write workflows land in later waves. Flipping means staff work
in v2 for reads/leave while those writes pause or return via
rollback. This is the deliberate replace-not-adapt consequence;
it must be a conscious operations decision, not a surprise.

## Gate 5 readiness still owed

- Rulings: `approval_reference` provenance decided 2026-11-09
  (migrated journals post with legacy journal ID + posting
  date as the source; stamps stay receipt-counted);
  14,265 APPROVED/SUBMITTED journals held in DRAFT; 1,208
  supplier invoices without supplier document numbers; 7 fintech
  bank institutions (Paystack/Flutterwave/TAJ) enrolment;
  attendance `MANUAL` source mapping; 5 blocked specs
  (tax_returns regenerate-vs-archive, expense
  actor_reference/needed_by, inventory `value_after` costing
  replay, HR document sensitivity/handling).
- Inputs: real enrolment actor UUID, payroll-payable account
  ref, tax rule policy + band binding JSONs.
- Gate 1 reproducibility: DONE 2026-11-09. `FORGEJO_READ_TOKEN`
  set, `uv.lock` committed (80 packages, exact Forgejo wheel
  hashes), CI green with `uv sync --locked` (119 tests).
  Candidate image builds from the same lock
  (`ghcr.io/michaelayoade/dotmac_erp_v2:sha-0721ce9`,
  digest `sha256:dc09acf0...`); the GHCR package is public
  (anonymous pull verified on test-server and prod).
- Billing command import stays Sub-M1-gated (no execution).

## Cleanup after a successful flip

- Remove `/root/dotmac_erp_g4.dump` (Gate 4 rehearsal dump) from
  the production host.
- Archive the flip receipt + manifest outside Git with the
  Gate 4 rehearsal receipt.

## Readiness reconciliation — 2026-11-09

**NO-GO for traffic switch.** Ordinary migration mechanics do not require
new accounting approval. Missing evidence and new accounting treatments do.
Michael requested parallel development of invoicing/AR, AP payments,
payroll execution and banking sync. Acceptance of a pause is not established.

- Latest reviewed CI: `011a1dde4a63b87cbbcdee6f3f556855893a771f`, run
  42608622488, released-wheel sync/lint/tests passed. Image run 42600697261
  passed at `0721ce9b47855c5cc2cf77b481e7daaeed17d07b`.
- Baseline source/lock/Python version/Dockerfile were identical between
  those revisions (only compose/docs differed). Recorded image digest:
  `sha256:dc09acf0b12fbf7bc29908b9a6cb047e23cb33e9fbc7679f5105ea40516432c9`.
  A fresh anonymous `sha-0721ce9` registry verification returned HTTP 404;
  GitHub package metadata returned 403, missing `read:packages`. Earlier
  pull evidence is historical; re-establish pullability/digest. No access
  expansion was made.
- This change fixes the image launcher and production env forwarding.
  A NEW image/build and dedicated-test-server boot proof are required;
  existing staging is not claimed to use these fixes.
- Saved staging evidence: 10:42Z snapshot; 1,342,827 written rows;
  84,034 exceptions; 446,020 ledger rows and exact debit/credit equality
  of 11,235,151,209.31. This session has not reobserved the host.
  Aggregate parity does not accept the exceptions.
- Attendance MANUAL mapping already preserves its method label as residue
  with unknown actor NULL; fintech enrolment code exists. Reconcile fresh
  receipts rather than treating these as unimplemented code.
- Open technical gates: guarded image boot/effective production settings,
  credential/grant migration + real staff login, verified writer fencing,
  exact exception dispositions and post-write recovery rehearsal.
- Required inputs: real enrolment actor UUID; evidenced confirmation of
  payroll payable account 2040; tax policy/band JSONs; a proper PAYE
  code/rule for NTA-2025 bands. Do not substitute arbitrary defaults.

## Approved migration treatments — Michael, 2026-11-09

These are control recommendations, not IFRS-mandated software statuses.
Confirm the entity's reporting framework before applying IFRS policies.
Preserve original IDs/statuses, mapping versions and exception evidence.

| Issue | Recommended treatment | Acceptance evidence |
|---|---|---|
| APPROVED/SUBMITTED but unposted journals | Preserve original status/provenance; keep target DRAFT outside posted ledger. Approval is not evidence of posting. | By-account/period reconciliation and owned unposted queue; no duplicates or omissions. |
| 1,208 supplier invoices without document numbers | Preserve liabilities/evidence in a controlled migration register; recover originals or use a separately labelled migration reference ONLY if supported by the released contract. Never fabricate supplier-issued numbers. | AP control/open-position reconciliation and supported import route; no silent exclusion. |
| Three journals unbalanced by 0.000001 | Preserve amounts; quarantine rejects and quantify aggregate impact. Assess materiality; any correction must be separately traceable and balanced. | Explicit rounding/error policy and reconciled effect. No automatic suspense plug or silent rounding. |
| Genuine prior-period errors | Correct separately from migration using the applicable error policy; material prior-period errors require retrospective correction where practicable under IAS 8. | Period/materiality analysis and correction audit trail; no balancing through current profit merely to complete migration. |
| Inventory value_after absent | Replay the existing evidenced costing policy and reconcile quantities/value; assess net realisable value separately. | Reproducible costing replay and reconciled control accounts; no new cost method chosen for importer convenience. |
| Duplicate departments / missing asset condition | Merge only on evidenced identity equivalence; retain mappings. Preserve unknown condition for review. | Reconciled employee/asset links; duplicate-code winner is the declared source-side rule (active, then oldest, then lowest id; named losers), never an arbitrary one; no guessed condition. |
| Tax returns / PAYE mapping gaps | Preserve filed history; regenerate only with validated period-specific rules. Never attach PAYE bands to an unrelated tax code. | Actual configuration and period reconciliation; filed evidence retained. |
| Missing expense actor/date / HR handling | Preserve unknown facts; do not invent actors/dates. Restrict HR evidence until classification/handling is implemented. | Supported target representation or preserved exception route; no silent loss. |

IAS 8 requires retrospective correction of material prior-period errors
unless impracticable. IAS 2 measures inventory at the lower of cost and
net realisable value and prescribes appropriate cost formulas. Neither
standard mandates fabrication of source evidence to satisfy a database.
Queue/reference treatments above are implementation recommendations.

Sources checked 2026-11-09:
- [IAS 8](https://www.ifrs.org/issued-standards/list-of-standards/ias-8-basis-of-preparation-of-financial-statements/)
- [IAS 2](https://www.ifrs.org/issued-standards/list-of-standards/ias-2-inventories/)

## Parallel business workflow implementation

Michael approved the migration policy in this packet on 2026-11-09;
this does not authorize adjusting balances or switching traffic.

- Supplier invoice draft capture/submission and AP evidence are the first
  payables slice. Approval, posting and outbound supplier execution are
  still outstanding: payments a3 does not provide an outbound executor.
- Receivables views expose owner documents and confirmed receipt evidence,
  not inferred outstanding/available balances. Native invoice issuance
  still needs rated tax, commercial and verified due-date evidence;
  billing command-import remains Sub-M1-gated.
- Payroll first slice creates draft runs and calculates individual employees
  using released a2 typed inputs and existing assignments. Batch salary
  generation, approval/finalization, GL handoff and payout remain separate.
- Banking adds a trusted-binding/dedupe service and read workspace. The HTTP
  observation adapter remains unmounted until destination tenant resolution,
  scoped service auth and descriptor trust are established. Account mappings
  and imported provider-transaction overlap must be reconciled before live
  polling. Provider HTTP/secrets remain Integrator-owned.
- Financial writes require admin-only dedicated permissions, not the broad
  staff portal permission. Reprovision the versioned role-grant profile on
  an isolated test destination and verify denial/CSRF before host adoption.
- New lineage head is `e2_0015_payee_bank_instructions` (B8, `docs/payee-bank-instructions.md`;
  after `e2_0014_manual_journals`, B2 maker-checker state; additive); the old staging receipts at
  `e2_0012_academy_sync`, `e2_0013_banking_observations` and `e2_0014_manual_journals` are not proof of
  this schema. Fresh exact-wheel
  CI, image build and test-server genesis/runtime proof remain mandatory.
- Bank reconciliation (B7, `docs/bank-reconciliation.md`) adds the head `e2_0017_bank_reconciliation`
  (after `e2_0016_legacy_invoice_refs`; additive, four tables, no foreign key into accounting). The e2 head
  in this section moves to it; the same exact-wheel CI, image and genesis proof applies.

- Supplier payments (B3, `docs/supplier-payments.md`) add the head `e2_0018_disbursement_receipts`
  (after `e2_0017_bank_reconciliation`; additive, one insert-only receipt table, RLS forced). The e2 head
  in this section moves to it; the same exact-wheel CI, image and genesis proof applies. File generation
  is default OFF behind a typed tenant setting and no new environment variable is required.

- Payroll payouts (B5, `docs/payroll-payouts.md`) add the head `e2_0019_payroll_payouts` (after
  `e2_0018_disbursement_receipts`; additive, two tables, RLS forced, lifecycle-column UPDATE only). The e2
  head in this section moves to it; the same exact-wheel CI, image and genesis proof applies. No new
  environment variable. Routes are dormant until roles are granted; file generation stays default OFF.

- Cash GL split (`docs/cash-gl-split.md`) adds the head `e2_0020_cash_account_repoints` (after
  `e2_0019_payroll_payouts`; additive, one table, RLS forced, decision-column UPDATE only) and the
  role profile `erp.web` version 5 (three permissions for the existing finance_preparer and
  finance_approver roles). The e2 head in this section moves to it. No new environment variable;
  the page is dormant until roles are granted.

- Returned salary (payroll a5; `docs/payroll-payouts.md`) pins `dotmac-payroll` 0.1.0a5 (head
  `py_0003_settlement_reversal`) and adds the head `e2_0021_payroll_payout_returns` (after
  `e2_0020_cash_account_repoints`; additive: ten nullable columns, two partial unique indexes, one CHECK
  and a guard trigger on `erp_payroll_payout_lines`). The e2 head in this section moves to it. No new
  permission, no role profile bump, no new environment variable.

- Dual-control policy (D-9; `docs/dual-control-policy.md`) adds the head `e2_0022_dual_control_policy` (after
  `e2_0021_payroll_payout_returns`): one table `erp_governance_policies` (RLS forced, runtime SELECT only) and a
  `dual_control boolean NOT NULL DEFAULT true` column on six tables with database separation CHECKs, whose CHECKs
  are rewritten as `NOT dual_control OR (...)`. Rows that exist before the migration stay strict. The e2 head in
  this section moves to it. No new permission, role profile bump or environment variable; the policy is set only
  by `python -m erp_v2.governance.cli`.

- Held drafts (B-2; `docs/held-drafts.md`) adds the head `e2_0027_held_draft_decisions` (chained after
  `e2_0026_admission_reviews` on main; B-9 chains after it): one table
  `erp_held_draft_decisions` (RLS forced, runtime SELECT only, a trigger refuses UPDATE and DELETE; the downgrade
  refuses while rows exist). Written only by `python -m erp_v2.held_drafts.cli`. No new permission, role profile
  bump or environment variable for the serving runtime.
- Migration ledger (B-9; `docs/migration-ledger.md`) adds the head `e2_0028_migration_ledger` (chained after
  `e2_0027_held_draft_decisions`): three tables, `erp_migration_exceptions`, `erp_bridge_versions` and
  `erp_opening_journals` (RLS forced, runtime SELECT only; triggers hold the invariants: no deletes, a signed
  bridge version is immutable, opening provenance is insert-only; the downgrade refuses while any row exists).
  Written only by the operator CLIs `opening_cli`, `bridge_report` and `exceptions_register`. No new permission,
  role profile bump or environment variable for the serving runtime. The operator switch
  `ERP_MIGRATION_LEDGER_APPLY=1` is read by the CLIs only.
- AR opening admissions (`docs/mapping-billing.md`) adds the head `e2_0029_ar_opening_admissions` (chained after
  `e2_0028_migration_ledger`; `e2_0030` is reserved for B-14 holdings): `erp_ar_opening_admissions` (RLS forced,
  runtime SELECT only, immutable rows, downgrade refuses with rows) and the NOLOGIN role
  `erp_billing_opening_writer` with exactly the billing R5 grants. The migration grants NO membership of that role
  (not to the pipeline migrator): Michael grants the operator `WITH SET TRUE, INHERIT FALSE` for the window only and
  revokes it after the seal. It refuses an existing role with login, superuser, bypassrls, createrole, createdb,
  replication or any membership, and PostgreSQL below 15. The migration role needs CREATEROLE only if the role does
  not exist yet (migrations are run by an operator as `erp_owner`, never by the deploy pipeline); production and rehearsal use runbook R1 (a superuser pre-creates the role; `docs/mapping-billing.md`),
  because `app_admin` reaches `erp_owner`'s would-be ADMIN row. Membership is cluster-global: confirm the ERP cluster is not the CP cluster first.
- Kernel 0.1.0a112 (CONTRACT CHANGE; wheel sha256 `7d909cf4...bf1d3`) adds kernel migration `0037_definer_search_path_pg_temp`,
  which re-creates the outbox and relay SECURITY DEFINER functions with `SET search_path = pg_catalog, pg_temp`. The
  kernel head moves from `0036_typed_claim_grant` to `0037`, and the assembly `outbox_relay.v1` binding
  (`src/erp_v2/migration_bindings.py`) moves to `0037_definer_search_path_pg_temp`. A database at 0036 fails the
  `outbox_relay.v1` verifier until 0037 is applied. The operator migrates (never the deploy pipeline), before the app
  starts. Because every relay consumer depends on 0037, a fresh genesis absorbs it from the stamped set (it is in
  `_ABSORBED_HEADS`, like `pe_0001` and `bk_0001`). A database stamped at a111 is regenerated from genesis on the a112
  image (Michael's ruling, 2026-12-16). Never delete `alembic_version` rows to work around an "overlaps" refusal: that
  would skip the 0037 fix. No ERP migration, grant or setting changes.
- Approvals 0.1.0a10 and durable-timers 0.1.0a5 (2026-12-20; wheel sha256 `43f5c2f5...6f835` and `435c3996...e7de1`) add
  `ap_0004_definer_pg_temp` and `dt_0004_definer_pg_temp`, which pin `search_path = pg_catalog, pg_temp` on the seven
  approvals and three timers functions (no owner, grant or body change; `dt_0004` must run as `app_admin`, a role
  inheriting it, or a superuser, and `erp_owner` inherits `app_admin`). The heads move to `ap_0004` and `dt_0004`; timers
  dt_0001 to dt_0003 are unchanged from a4. Kernel migration 0037 now also carries the `outbox_typed_claim.v1` binding
  (`dt_0003` requires it). Proven as `erp_owner` built from `deploy/erp-v2-db/role-closure.sql`: a fresh database and a
  database built at main `8a668a13` both reach the same 30 stamped heads, and every function in `mod_timers` and
  `mod_approvals` has the pinned path. A database stamped at kernel a111 is refused by Alembic ("overlaps"); it is
  regenerated from genesis, never upgraded. Admin gains `durable_timers.jobs.read`, `.run` and `.manage` (tenant-wide
  job control); no route or runner uses them yet. FastAPI stays at the locked 0.140.13 (timers a5 allows `<0.141`).
  Known and not changed here: tenant withdrawals fail with 42501 (`check_tenant_withdrawn_transition` requires
  `app_admin`); it is fixed in a later Starter approvals release.
- Importer fix 3 (disciplinary severity) adds the head `e2_0042_case_severity_moderate` (after `e2_0041`): it widens
  `ck_hr_cases_severity` to include `moderate` so v1 MODERATE cases import exactly. Additive; no grant, trigger or setting;
  the downgrade refuses while any case holds `moderate`.
- Held-balance evidence (`docs/mapping-billing.md`, items C1-C6) adds the head `e2_0041_ar_hold_admissions` (after
  `e2_0039_ar_opening_writer_a17`; `e2_0040` stays reserved for the separate writer grant): one additive table
  `erp_ar_opening_hold_admissions` (FORCE RLS; `REVOKE ALL FROM PUBLIC, app_user, platform_api`; `GRANT SELECT TO app_user`;
  trigger refuses UPDATE and DELETE for every role; the downgrade refuses while any row exists). It grants NOTHING to
  `erp_billing_opening_writer` and does not touch that role. Written only by `ar_opening_cli admit-holds` as the operator
  session after `RESET ROLE`. No new permission, role profile bump, setting or environment variable.
- AR producer (B-16; `docs/ar-producer.md`) adds the head `e2_0032_ar_producer` (follows `e2_0031`): four tables, `erp_ar_drafts`, `erp_ar_draft_lines`,
  `erp_ar_line_accounts` and `erp_ar_receipts` (RLS forced; W5: runtime column-limited UPDATE on drafts, DML on draft
  lines bounded by a trigger, SELECT and INSERT only on the other two; append-only triggers; the downgrade refuses while
  any row exists), and three permissions (`erp.finance.receivables.prepare` for finance_preparer, `...post` for
  finance_approver, `...read` for both so a poster can review a draft; admin and staff hold none) with the role
  profile `erp.web` version 6. Needs the billing a13 command surface (unreleased; S9). Off by
  default: `ar.producer.enabled` is set in the UI at F10 together with `billing_gl.enabled`. No environment variable.
- Customer screen (F-F; `docs/customers.md`) adds the head `e2_0035_customer_finance` (chained after `e2_0033`; `e2_0034`
  stays reserved for WHT): one table,
  `erp_customer_finance` (RLS forced; W10: runtime SELECT, INSERT and a column-limited UPDATE, no DELETE; a trigger
  makes the identity columns immutable and refuses DELETE even for the owner; the downgrade refuses while any row
  exists), and one permission (`erp.finance.customers.manage` for finance_preparer; admin and staff hold none) with the
  role profile `erp.web` version 7. Routes under `/finance/customers`. Settings entered in the UI:
  `customers.series.account_number`. No environment variable.
- R8 PR-4a (holdings late-item permission, not wired): role profile `erp.web` version 8. Reprovision the profile: it adds
  one empty role per tenant, `opening_late_item_recorder` (no holders, none to admin or staff), and one role-permission
  row, `erp.holdings.opening_late_item.record`. No route, no migration, no environment variable, no setting. The holdings
  `release` command now requires `--actor-party-id`. 1400 still refuses (`ar_release_requires_r8_vat`) until PR-4b.
- R8 PR-4b (opening late items on, with VAT; W6b, needs Michael's own go at merge) adds the heads `e2_0036_billing_r8_vat`
  and `e2_0037_billing_v7_dispositions` (the e2 head moves from `e2_0035_customer_finance`; `e2_0034` stays reserved).
  e2_0036: three tables `erp_billing_vat_late_basis_loads`, `erp_billing_vat_late_bases`, `erp_billing_late_item_vat`
  (FORCE RLS; `REVOKE ALL FROM PUBLIC, app_user, platform_api`; `GRANT SELECT TO app_user`; insert only by a BYPASSRLS
  session role, UPDATE and DELETE refused) and the origin CHECK of `erp_billing_vat_positions` also allows `late`. e2_0037:
  the postings guard allows a V7 debit or credit SKIP only behind its evidence row (one SKIP fragment; the downgrade
  refuses while a V7 SKIP row exists). The runtime role gains NO write anywhere. Operator steps, in order, at F7 and only
  when an R8 late item is planned: `vat-extract ... --late-out LATE.json`, then `vat-late-bases plan|apply` (migration
  role, `ERP_BILLING_GL_VAT_LATE_APPLY=1`), then per item `holding release --actor-party-id <opening_late_item_recorder
  holder>`; `vat-tie` proves the deferral tie. Grant the role to a named person only when the first 1400 release is planned.
- R8 G2c (carried VAT bases) adds the head `e2_0038_billing_carried_bases` (after `e2_0037`): one additive table
  `erp_billing_vat_carried_bases` with the e2_0036 posture (FORCE RLS, `REVOKE ALL FROM PUBLIC, app_user, platform_api`,
  `GRANT SELECT TO app_user`, insert only by a BYPASSRLS session role, UPDATE and DELETE refused; the downgrade refuses
  while rows exist). Written once by `vat-late-bases apply` (generation 1); LATE.json is now version 2. F7 order: T2
  `vat-opening` before T4 `vat-late-bases` (a vat-opening after the late-bases load is refused).
- Statutory payees (PR-4b; `docs/payee-bank-instructions.md`) adds the head `e2_0024_statutory_payees` (after
  `e2_0023_staff_loan_entries`): one CHECK on `payee_bank_instructions` widened to allow kind `statutory`. The e2
  head in this section moves to it. Before the first statutory remittance Finance proposes and approves one
  instruction per authority. No new permission, role profile bump or environment variable.

- Reviewed admission (B-1; `docs/reviewed-admission.md`) adds the head `e2_0026_admission_reviews` (after
  `e2_0023_staff_loan_entries` until the coordinator re-chains it behind e2_0024/e2_0025): one table
  `erp_admission_reviews` (RLS forced, runtime SELECT only, append-only trigger). Written only by
  `python -m erp_v2.legacy_ap.review_cli`. No new permission, role profile bump or environment variable
  (apply uses the existing `ERP_IMPORT_APPROVED=1` and `ERP_IMPORT_APPLY_OK=1`).

Compose adds `127.0.0.1` to the explicitly declared trusted hosts so the
container liveness probe passes host filtering. The e2 banking revision
depends on `bk_0001_banking`; its stamped head is absorbed by that lineage.

Mounted browser tests exposed and fixed two existing prerequisites: the
locked runtime now includes python-multipart for form/CSRF parsing, and
ERP declares browser display/branding SettingSpecs through the public
kernel registry without seeding runtime settings rows.

The first exact-image clean PostgreSQL proof caught an invalid composite
credential FK: the released kernel exposes only the credential's global
primary key. The draft migration now references that supported key; trusted
principal tenant/credential matching remains mandatory in the banking
service, and bank-account/statement relationships retain composite tenant
FKs. Explicit app_user SELECT plus UPDATE(updated_at) (binding lock), and SELECT/INSERT
(receipt append) grants are part of genesis; runtime cannot create bindings.

## Freeze addendum — 2026-11-13

Supersedes the candidate/readiness state above where they differ; the
flip-day sequence and rollback boundary still apply verbatim.

- Freeze candidate: ERP `main` `e82c89b`, image
  `ghcr.io/michaelayoade/dotmac_erp_v2:sha-e82c89b`
  (digest `sha256:2b9f806e...`, Payables a3, Billing a11).
  Rehearsed on a fresh same-day prod snapshot (dest4, see
  `docs/rehearsal.md`) with exact GL parity, and restaged onto the
  prod loopback (`127.0.0.1:8013`) from the same snapshot with
  counts identical to dest4. Legacy and nginx untouched.
- Supplier-document ruling is landed (Payables a2/a3): uncaptured
  numbers persist NULL, 1,155/1,212 on the fresh snapshot, 57 named
  totals exceptions, zero invented numbers.
- Identity: everyone-access ruling (2026-11-11). The 94-person ready
  cohort is applied on the dest4 rehearsal database only; prod
  staging still has zero credentials. Identity apply on the flip
  destination is a flip-window step with reviewed digests.
- Measured timings (prod hardware): dump ~3m, restore ~4m,
  genesis <1m, execute ~15m, full restage 14m36s. Working window
  proposal: 2 hours; abort if reconciliation is not green by T+75m.
- Fencing mechanics verified read-only on prod: writers are
  compose services `app`/`worker`/`beat` with
  `restart=unless-stopped` (manual `docker compose stop` holds);
  `nginx -t` clean; the traffic switch is one line in
  `sites-enabled/erp.dotmac.io` (upstream `127.0.0.1:8003` ->
  `127.0.0.1:8013`). A maintenance page/snippet is prepared but
  NOT enabled (`/var/www/erp-maintenance/`,
  `sites-available/erp-maintenance.snippet`).
- Still owed before flip: historical AP qualification and full open-position
  reconciliation, including a fresh import after the receipt-hash mapping
  correction (see the historical AP checkpoint in `docs/rehearsal.md`);
  finance PAYE legacy code + policy fields and payroll `2040` confirmation;
  HR department canonical confirmation; a real staff login on this frozen
  candidate; and Michael's explicit flip-day go with a chosen window. The
  full reconciliation gates in the flip-day sequence remain required.

Re-freeze 2026-11-13 (later same day): PR #21 (materials gate) and
PR #22 (no generated proof hashes) landed on main after `e82c89b`.
PR #22 invalidated the `e82c89b` freeze for AP history, so the
freeze candidate is now main `241b1ad`, image
`ghcr.io/michaelayoade/dotmac_erp_v2:sha-241b1ad`
(digest `sha256:2e3fabfe...`), fully rehearsed as dest5 (see
`docs/rehearsal.md`: GL exact, written identical to dest4,
generated AP receipt fingerprints 0, procurement chain named
skipped under a blocked parent). The prod loopback staging is
restaged to this image; identity (94) is applied on the dest5
rehearsal database only. The still-owed list above is unchanged,
with the staff login now owed on `241b1ad` and the fresh-import
half of the AP qualification item satisfied by dest5 (full
open-position reconciliation still owed).

Freeze moved to main `3c751a5` later the same day: PR #23
(materials-gate case-insensitive hardening, `9088cc8`) and docs
PR #24 landed after `241b1ad`. The importer package tree is
byte-identical between images `sha-241b1ad` and `sha-3c751a5`
(tree sha256 `d9030ae4...`; only `materials.py` differs), so the
dest5 rehearsal and prod restage data evidence carries over with
no re-import. Freeze image is now
`ghcr.io/michaelayoade/dotmac_erp_v2:sha-3c751a5`
(digest `sha256:73cf6657...`): boot-verified against dest5
(login 200, unknown host 400) and on the prod loopback
(ready 200, tenant root 302). The staff login is owed on this
image. Any further code landing on main re-opens the freeze.

Freeze moved again the same day to main `92578cc` for PR #26
(tax seed CLI, see the tax seed rehearsal in `docs/rehearsal.md`).
Importer tree still byte-identical (`d9030ae4...`); freeze image
`sha-92578cc` (digest `sha256:c041f623...`) boot-verified on
dest5 and prod loopback. The PAYE legacy-code finance item is
closed by the seed ruling: flip step 9 now also runs
`erp_v2.tax_seed` apply with the reviewed PAYE spec after
identity enrolment. Still owed: payroll `2040` confirmation, HR
department canonicals, staff login on `sha-92578cc`, flip
go/no-go + window.

Freeze moved the same day to main `41173a3` for PR #28/#29
(deterministic department source order; see the dest6 rehearsal
in `docs/rehearsal.md`). Freeze image `sha-41173a3` is
boot-verified on dest6 and restaged on the prod loopback with
counts matching dest6 (written 1,344,782). The HR department
item is reduced to confirming four surviving names (any change
is a post-flip rename). Still owed: payroll `2040`
confirmation, staff login on `sha-41173a3`, flip go/no-go +
window.

## First tenant and first admin: `erp_v2.bootstrap_cli` (slice A)

A fresh ERP v2 database has no tenant and no login. This one-off command creates exactly one tenant, its `admin` and
`staff` roles, one person, one `admin` grant and one credential, through the kernel's offline bootstrap
(`dotmac_kernel.identity_provisioning`). It is deployment plumbing: no table, migration, grant, role, permission or
setting is added. Design: `c0-bootstrap-design.md`.

### Rule H4: never on a flip or import destination

The Dotmac production tenant arrives from the importer (`mint_kernel_tenants`, UUID-preserving). The import
`destination_guard` counts business rows, not tenants, so a bootstrap run before the import would leave **two**
tenants. After an import the command refuses (`tenant_exists`, exit 3) and writes nothing. Therefore:

- run it only on a database that is meant to start empty: a local review instance, a throwaway rehearsal, a new
  non-imported deployment;
- never on the flip candidate, the import target or production Dotmac;
- run `check` first when unsure. It is read-only, needs no password, and prints the tenant count and slugs.

This does not make the command part of the Dotmac flip: the imported tenant's first admin and the host mapping are
separate follow-ups (staff enrolment grants only `staff`; `access_cli` refuses `admin`; nothing writes
`tenant_domains` yet).

### What the first admin can do

The grant is `admin` and nothing else. Runtime authorization is each permission's `default_roles`, and the kernel
default is `("admin",)`, so `admin` also holds every composed Starter permission that names it. That list is pinned
in `tests/test_bootstrap_admin_census.py` (`ADMIN_HELD_PERMISSIONS`); a module bump that widens it fails CI and is
reviewed. No finance approve, post, treasury or payroll-finalize power comes with `admin`; those stay with the named
roles `access_cli` grants.

### Materials and refusals

- The database login is `erp_v2_platform` (a member of `platform_api`, NOBYPASSRLS). The DSN goes in one variable,
  `ERP_BOOTSTRAP_DATABASE_URL`, in a mode-600 env file that holds only that name. The command pops it on read.
- The process must not carry `DATABASE_URL`, `PLATFORM_DATABASE_URL`, `MIGRATION_DATABASE_URL` or
  `LEGACY_DATABASE_URL`; it refuses if any is present. So it never runs inside the serving container.
- The password is never argv and never env: `--password-file` (a regular file you own, mode 600 or tighter, not a
  symlink, at most 1 KiB, one line) or `--password-stdin` (prompted twice on a terminal). Length 12 to 256.
- Refused with exit 2: bad input, bad materials, a database role that can bypass RLS (BYPASSRLS, superuser, CREATEROLE,
  REPLICATION or a member of such a role: the kernel itself does not check BYPASSRLS), a kernel census failure.
  Exit 3: a tenant already exists (`already_bootstrapped` for the same slug, `tenant_exists` otherwise); nothing is
  written. Exit 4: the failure came after the kernel returned, at commit; run `check` to learn the truth.
- The receipt (mode 600, created exclusively before any database work) holds ids and codes only: never the email,
  password, hash or DSN. `created` is recorded and printed only after the transaction has committed.

### Run it locally (Docker on a Mac, UI review)

Local Postgres 16 with the nine-role closure (`deploy/erp-v2-db/role-closure.sql`) including `erp_v2_platform`, and
genesis already at heads, are preconditions. Then, with the image pinned by digest:

```sh
umask 077
mkdir -p ~/erp-v2-local && cd ~/erp-v2-local
# bootstrap.env holds ONLY the name ERP_BOOTSTRAP_DATABASE_URL (the erp_v2_platform DSN); type the value yourself.
docker run --rm -it --network <db-network> --env-file ./bootstrap.env \
  -v "$PWD/out:/out" <image@digest> \
  python -m erp_v2.bootstrap_cli tenant --slug dotmac --name "Dotmac Technologies" \
    --admin-email you@example.test --admin-first-name Ada --admin-last-name Admin \
    --password-stdin --receipt /out/bootstrap-receipt.json --operator-ref <who>
```

Delete `bootstrap.env` as soon as the run ends and never pass it to the serving container: the DSN stays visible
in the container's initial environment (`/proc/1/environ`, `docker inspect`) for as long as the container lives, and
`--rm` bounds that.

`-it` gives the command a terminal so the password is prompted twice and never echoed. Afterwards:

```sh
docker run --rm --network <db-network> --env-file ./bootstrap.env -v "$PWD/out:/out" <image@digest> \
  python -m erp_v2.bootstrap_cli check --receipt /out/bootstrap-receipt.json   # status=already_bootstrapped
```

Open `http://dotmac.localhost:8088/login` (with `PLATFORM_ROOT_DOMAIN=localhost`; and `dotmac.localhost` in
`TRUSTED_HOSTS` if that is set). `127.0.0.1` and plain `localhost` give 404 by design: the tenant resolver maps a
host to a tenant by custom domain or `<slug>.<PLATFORM_ROOT_DOMAIN>` only. Chrome, Firefox and curl resolve
`*.localhost`; for Safari add an `/etc/hosts` line yourself. To start over locally, drop the local database.

To use `--password-file` instead of the prompt, create the file with `umask 077`, mount it read-only, and run the
container with `--user "$(id -u)"` so the owner check passes. Hosted or shared runs need their own go and run packet.
