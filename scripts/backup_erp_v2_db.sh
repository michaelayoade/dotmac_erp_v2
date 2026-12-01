#!/usr/bin/env bash
# Scheduled, verified backup of the dedicated ERP v2 cluster (D1, PR-1 (e)).
#
# A NEW job. It deliberately does NOT extend backup_erp_db.sh (v1): that
# script's header forbids extension, and v1's retention has refused to run
# 26 times without anyone noticing. This job fails loudly instead.
#
# Usage:
#   backup_erp_v2_db.sh            dry run: validate settings, change nothing
#   backup_erp_v2_db.sh --apply    take, verify, ship and record a backup
#
# What --apply does, in order (any failure stops the job, exits non-zero,
# writes <dir>/last-failure, and leaves last-success untouched):
#   1. custom-format pg_dump of the database, via the container socket;
#   2. pg_dumpall --roles-only --no-role-passwords (no password hashes;
#      the output is scanned and refused if one appears);
#   3. read-through: pg_restore -l AND pg_restore -f /dev/null over the
#      whole dump (a restore that merely exits 0 is not the proof; the
#      real proof is the R0/L4 restore into the pinned image);
#   4. sha256 of both artefacts, all files mode 600;
#   5. off-host copy, then FETCH IT BACK and compare the sha256;
#   6. only then write the last-success marker (timestamp + artefact sha,
#      mode 600), then prune this job's OWN local files (keep newest N).
#
# Settings (environment; typed at ship time into a root-only EnvironmentFile
# on the host, never committed). Defaults are non-secret.
#   ERP_V2_BACKUP_DIR              /root/erp-v2-db/backups
#   ERP_V2_BACKUP_KEEP             14      local sets kept (own files only)
#   ERP_V2_DB_EXEC                 "docker exec -i erp_v2_db"
#   ERP_V2_DB_NAME                 erp_v2
#   ERP_V2_DB_SUPERUSER            postgres
#   ERP_V2_BACKUP_OFFHOST_TARGET   REQUIRED, no default: rclone "remote:dir".
#                                  A `local` remote type is refused (it is
#                                  not off-host).
#   ERP_V2_BACKUP_RCLONE_CONFIG    /root/erp-v2-db/rclone.conf  (dedicated,
#                                  mode 600, owned by the running user; v1's
#                                  default rclone config path is refused)
#
# Off-host credential rule (design R2-5): the target must NOT reuse the
# delete-capable credential v1's `Backup:` remote uses. This script only
# ever copies (copyto/fetch-back); it never deletes or syncs off-host, so
# the remote credential should be append/write-only. It refuses a target
# named `Backup:`; it cannot prove the credential's scope, so the choice of
# target is a recorded decision for Michael (docs/erp-v2-db.md).
set -Eeuo pipefail
umask 077

MODE=dry-run
case "${1:-}" in
  "") ;;
  --apply) MODE=apply ;;
  *) echo "usage: $0 [--apply]" >&2; exit 2 ;;
esac

DIR="${ERP_V2_BACKUP_DIR:-/root/erp-v2-db/backups}"
KEEP="${ERP_V2_BACKUP_KEEP:-14}"
DBEXEC="${ERP_V2_DB_EXEC:-docker exec -i erp_v2_db}"
DBNAME="${ERP_V2_DB_NAME:-erp_v2}"
DBSU="${ERP_V2_DB_SUPERUSER:-postgres}"
TARGET="${ERP_V2_BACKUP_OFFHOST_TARGET:-}"
RCCONF="${ERP_V2_BACKUP_RCLONE_CONFIG:-/root/erp-v2-db/rclone.conf}"

STEP=settings
FETCH=""
DUMP=""
ROLES=""
SUMS=""

die() { echo "backup_erp_v2_db: $*" >&2; exit 1; }

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

cleanup() {
  rc=$?
  [[ -n "$FETCH" ]] && rm -rf "$FETCH"
  if [[ $rc -ne 0 && "$MODE" == apply && -d "$DIR" ]]; then
    [[ -n "$DUMP" ]] && rm -f "$DUMP.partial" "$ROLES.partial" "$SUMS.partial"
    printf '{"timestamp":"%s","failed_step":"%s","exit":%s}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$STEP" "$rc" >| "$DIR/last-failure.tmp"
    chmod 600 "$DIR/last-failure.tmp"
    mv -f "$DIR/last-failure.tmp" "$DIR/last-failure"
    echo "backup_erp_v2_db: FAILED at step '$STEP' (see $DIR/last-failure)" >&2
  fi
}
trap cleanup EXIT

# In --apply the failure marker is armed BEFORE validation, so a bad
# setting, a held lock or a missing flock is visible too.
if [[ "$MODE" == apply && "$DIR" = /* ]]; then
  mkdir -p "$DIR"
  chmod 700 "$DIR"
fi

# --- settings validation (always) ---------------------------------------
[[ "$KEEP" =~ ^[0-9]+$ && "$KEEP" -ge 2 ]] || die "ERP_V2_BACKUP_KEEP must be an integer >= 2"
[[ "$DBNAME" =~ ^[A-Za-z0-9_]+$ ]] || die "ERP_V2_DB_NAME must be [A-Za-z0-9_]+"
[[ "$DIR" = /* ]] || die "ERP_V2_BACKUP_DIR must be an absolute path"
[[ -n "$TARGET" ]] || die "ERP_V2_BACKUP_OFFHOST_TARGET is not set: the off-host target is a deploy-time setting with no default"
[[ "$TARGET" == *:* ]] || die "target must look like remote:path (rclone)"
REMOTE="${TARGET%%:*}"
[[ "$REMOTE" != "Backup" ]] \
  || die "refusing target 'Backup:' (v1's delete-capable remote); use a dedicated remote and credential"
command -v rclone >/dev/null 2>&1 || die "rclone not installed"
[[ -f "$RCCONF" ]] || die "rclone config $RCCONF not found (dedicated config required)"
real_conf=$(realpath "$RCCONF")
for v1 in /root/.config/rclone/rclone.conf "${HOME:-/nonexistent}/.config/rclone/rclone.conf"; do
  if [[ -e "$v1" && "$real_conf" == "$(realpath "$v1")" ]]; then
    die "refusing the default rclone config path ($v1 is v1's); use a dedicated file"
  fi
done
perm=$(stat -c '%a' "$RCCONF" 2>/dev/null || stat -f '%Lp' "$RCCONF")
[[ "$perm" == 600 ]] || die "rclone config must be mode 600 (is $perm)"
owner=$(stat -c '%u' "$RCCONF" 2>/dev/null || stat -f '%u' "$RCCONF")
[[ "$owner" == "$(id -u)" ]] || die "rclone config must be owned by the user running the job"
# A `local` remote is not off-host. The remote's type comes from the
# dedicated config only.
rtype=$(rclone --config "$RCCONF" config dump | python3 -c '
import json, sys
remote = sys.argv[1]
print(json.load(sys.stdin).get(remote, {}).get("type", ""))' "$REMOTE") || die "cannot read rclone config"
[[ -n "$rtype" ]] || die "remote '$REMOTE' is not defined in $RCCONF"
[[ "$rtype" != "local" && "$rtype" != "alias" && "$rtype" != "union" ]] \
  || die "remote '$REMOTE' has type '$rtype': not an off-host target"

if [[ "$MODE" == dry-run ]]; then
  echo "dry run: settings valid; dir=$DIR keep=$KEEP remote=$REMOTE($rtype) db=$DBNAME. Nothing written. Re-run with --apply."
  exit 0
fi

# --- apply --------------------------------------------------------------
STEP=lock
command -v flock >/dev/null 2>&1 || die "flock not installed"
exec 9>"$DIR/.lock"
flock -n 9 || die "another run holds the lock"

TS=$(date -u +%Y%m%dT%H%M%SZ)
DUMP="$DIR/erp_v2-$TS.dump"
ROLES="$DIR/erp_v2-roles-$TS.sql"
SUMS="$DIR/erp_v2-$TS.sha256"
FETCH=$(mktemp -d "$DIR/.fetch.XXXXXX")

# shellcheck disable=SC2086  # DBEXEC is a deliberate word-split command prefix
run_db() { $DBEXEC "$@"; }
rc() { rclone --config "$RCCONF" "$@"; }

set -C   # noclobber: never overwrite an existing artefact
STEP=dump
run_db pg_dump -U "$DBSU" -Fc -d "$DBNAME" > "$DUMP.partial"
[[ -s "$DUMP.partial" ]] || die "dump is empty"

STEP=roles
run_db pg_dumpall -U "$DBSU" --roles-only --no-role-passwords > "$ROLES.partial"
[[ -s "$ROLES.partial" ]] || die "roles dump is empty"
if grep -q -i -E "PASSWORD[[:space:]]+'" "$ROLES.partial"; then
  die "roles dump contains a password hash; refusing"
fi

STEP=read-through
run_db pg_restore -l < "$DUMP.partial" > /dev/null
run_db pg_restore -f /dev/null < "$DUMP.partial"
set +C

STEP=checksum
chmod 600 "$DUMP.partial" "$ROLES.partial"
DUMP_SHA=$(sha256_of "$DUMP.partial")
ROLES_SHA=$(sha256_of "$ROLES.partial")
mv "$DUMP.partial" "$DUMP"
mv "$ROLES.partial" "$ROLES"
printf '%s  %s\n%s  %s\n' "$DUMP_SHA" "$(basename "$DUMP")" "$ROLES_SHA" "$(basename "$ROLES")" > "$SUMS"
chmod 600 "$SUMS"

STEP=offhost-copy
for f in "$DUMP" "$ROLES" "$SUMS"; do
  rc copyto --immutable "$f" "${TARGET%/}/$(basename "$f")"
done

STEP=offhost-fetch-back
for f in "$DUMP" "$ROLES"; do
  b=$(basename "$f")
  rc copyto "${TARGET%/}/$b" "$FETCH/$b"
done
[[ "$(sha256_of "$FETCH/$(basename "$DUMP")")" == "$DUMP_SHA" ]] || die "off-host dump sha256 mismatch"
[[ "$(sha256_of "$FETCH/$(basename "$ROLES")")" == "$ROLES_SHA" ]] || die "off-host roles sha256 mismatch"

STEP=prune
# Own files only (exact name patterns), newest KEEP sets kept, local only.
# Runs BEFORE the marker: a failure here must not leave a fresh-looking
# success. Errors are fatal.
{ ls -1 "$DIR"/erp_v2-2*.dump 2>/dev/null || true; } | sort -r | tail -n +"$((KEEP + 1))" | while read -r old; do
  ts=${old##*/erp_v2-}; ts=${ts%.dump}
  rm -f "$old" "$DIR/erp_v2-roles-$ts.sql" "$DIR/erp_v2-$ts.sha256"
done

STEP=marker
printf '{"timestamp":"%s","artefact":"%s","sha256":"%s","roles_artefact":"%s","roles_sha256":"%s","offhost_verified":true}\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(basename "$DUMP")" "$DUMP_SHA" \
  "$(basename "$ROLES")" "$ROLES_SHA" > "$DIR/last-success.tmp"
chmod 600 "$DIR/last-success.tmp"
mv -f "$DIR/last-success.tmp" "$DIR/last-success"
rm -f "$DIR/last-failure"

STEP=done
echo "backup_erp_v2_db: ok $(basename "$DUMP") sha256=$DUMP_SHA (off-host copy fetched back and verified)"
