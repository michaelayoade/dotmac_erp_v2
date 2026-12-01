# ERP v2 dedicated PostgreSQL cluster (D1 role separation, PR-1)

This PR ships the files only. It changes no running service:
`deploy/docker-compose.candidate.yml` is untouched, so main stays
deployable against today's shared cluster. Every live step (L1 to L4)
is a separate go from Michael.

## Topology after the move

```
host 127.0.0.1:8013 --> erp_v2_app --- erp_v2_edge     (bridge, not dotmac_default)
                            |
                            +--------- erp_v2_internal (internal: true)
                                            |
                                        erp_v2_db      (no published port)
```

- `erp_v2_db`: `postgres:16.x-alpine` pinned by digest, own volume
  `erp_v2_db_data`, on `erp_v2_internal` only, no `ports:`. Debian/glibc
  images are not allowed (text ordering would change under the sha-bound
  importer and F7 receipts).
- The app override uses `networks: !override` and `ports: !override`
  (Compose >= 2.24.4; a plain override would merge, leaving the app on
  `dotmac_default`). It also drops `dotmac_default` from the project.
- One-off migrate and access CLIs join `erp_v2_internal`. The importer and
  F7 vat-extract also join `dotmac_default` for the run only, because
  `erp_legacy_snapshot` stays on the old cluster.
- Correction: earlier notes say the old cluster's published port is
  "firewall-blocked". That is false (register v2465: :9001 is reachable);
  `ssl=off` there too. This is why the old cluster's credentials are the
  only boundary, and why L3 revokes and sets NOLOGIN.

## Files

| File | Purpose |
|---|---|
| `deploy/docker-compose.erp-v2-db.yml` | the DB service |
| `deploy/docker-compose.candidate.separated.yml` | app override (L2) |
| `deploy/erp-v2-db/postgresql.conf`, `pg_hba.conf` | `log_connections=on`, 256 MB buffers; socket trust for `postgres` only, then per-pair scram on `samenet`, then reject |
| `deploy/erp-v2-db/role-closure.sql` | the 9 roles, memberships, DB ACL. No passwords. Idempotent |
| `deploy/erp-v2-db/create-database.sql` | `CREATE DATABASE erp_v2 ... TEMPLATE template0 LOCALE_PROVIDER libc en_US.utf8` |
| `scripts/verify_db_separation.sql` / `.sh` | read-only verifier (closure, LOGIN set, memberships, DB ACL, encoding/collation/provider; host: no ports, exact networks) |
| `scripts/backup_erp_v2_db.sh` + `deploy/erp-v2-db/erp-v2-db-backup.{service,timer}` | scheduled verified backup |

Compose command (all three files, from `deploy/`):

```
docker compose -f docker-compose.candidate.yml -f docker-compose.erp-v2-db.yml \
  -f docker-compose.candidate.separated.yml up -d
```

## Settings entered at ship time (never in Git)

| Setting | Default | Notes |
|---|---|---|
| `ERP_V2_DB_PASSWORD_FILE` | `/root/erp-v2-db/superuser.password` | root-only file (mode 600) holding the new superuser password |
| `ERP_V2_DB_IMAGE` | the digest-pinned Alpine image | change only by editing the pin deliberately |
| `ERP_V2_DATABASE_URL` | none (operator env file) | host `erp_v2_db`, new passwords |
| backup settings | see the header of `scripts/backup_erp_v2_db.sh` | in `/root/erp-v2-db/backup.env`, root-only |

Passwords for `erp_owner`, `erp_v2_runtime`, `erp_v2_platform` are set with
`\password` at L1: new values, never the ones that crossed :9001. No
password is written to any file in this repository.

## Bring-up (L1/L2 order; each is Michael's go)

1. Create the superuser password file; `docker compose ... up -d`.
2. `role-closure.sql` (roles; the DB ACL is skipped with a notice), then
   `create-database.sql`, then `role-closure.sql` again (applies the DB ACL).
3. `\password` for the three login roles.
4. Restore the dump (`--single-transaction --exit-on-error`, ACLs kept),
   then re-apply `role-closure.sql` (the dump carries no DB ACL).
5. `scripts/verify_db_separation.sh` (add `--no-app` before the app starts).
6. Start the app with the separated override; run the verifier again.

Expected host read-back: `docker inspect dotmac_erp_v2_app --format
'{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'` prints exactly
`erp_v2_edge erp_v2_internal `; `docker inspect erp_v2_db --format
'{{json .HostConfig.PortBindings}}'` prints `{}`.

## Enabling a dispatcher (own go, not part of this PR)

`outbox_dispatcher` and `platform_outbox_dispatcher` are NOLOGIN. To enable
one: `ALTER ROLE <name> LOGIN` and `\password`, add a per-pair `host erp_v2
<role> samenet scram-sha-256` line to `pg_hba.conf` before the reject lines,
reload, and update the verifier's expected LOGIN set in the same change.

## Backup

`scripts/backup_erp_v2_db.sh` (a new job; it does not extend
`backup_erp_db.sh`). Without `--apply` it only validates settings. With
`--apply`: custom dump, roles-only dump with no password hashes, full
`pg_restore` read-through, sha256, mode 600, off-host copy that is fetched
back and compared, then the last-success marker
(`<backup dir>/last-success`: timestamp + artefact sha256, mode 600). On any
failure it exits non-zero, writes `last-failure`, and leaves the marker
alone. Local retention prunes only this job's own files; it never touches
the off-host copy.

Install at L1 (timer disabled until L2): copy the script to
`/root/erp-v2-db/`, the unit files to `/etc/systemd/system/`, create
`/root/erp-v2-db/backup.env` (mode 600), then `systemctl enable --now
erp-v2-db-backup.timer` at L2. The L4 precondition reads `last-success`.

### Decision for Michael: the off-host target

No target is chosen here. The job needs `ERP_V2_BACKUP_OFFHOST_TARGET`
(rclone `remote:dir`, or a filesystem path) and, for rclone, a dedicated
`ERP_V2_BACKUP_RCLONE_CONFIG`. Per the review (R2-5) it must not reuse the
delete-capable credential behind v1's `Backup:` remote: the script refuses
`Backup:` by name, only ever copies (never syncs or deletes off-host), and
cannot verify the credential's scope. Choose a target with an append-only
or write-only credential, or record the shared-credential case as an
accepted residual. Until then the timer must not be enabled.

## Out of scope

The boot guard (`ERP_V2_DEDICATED_CLUSTER_REQUIRED`) is PR-2 and merges only
after L2/L3. The old-cluster revokes (L3) and drops (L4) are live steps.
