#!/usr/bin/env bash
# CI restore rehearsal against the REAL ERP v2 image (design 145dca24 section 4
# item 7). Hosted CI only: it needs a disposable PostgreSQL service, docker, and
# the image built from this commit. Nothing here touches an estate host and no
# value is a real credential (CI-ephemeral names and keys only).
#
# Steps: genesis-migrate with the image; create the Q-B backup login; capture with
# a CLIENT container (pg_dump | age); decrypt with the CI-ephemeral key; restore
# into a fresh database; compare table sets and stamped heads with the image.
#
# Ran green in CI run 46596823561 (head 57784a54). The job runs unconditionally on same-repo
# changes (no variable gate). The generic recovery-bundle rehearsal
# (Starter S2/S3) is a separate, later step and is NOT run here.
set -euo pipefail

IMAGE="${ERP_V2_IMAGE:?ERP_V2_IMAGE (the image built from this commit) is required}"
PG_CLIENT_IMAGE="${PG_CLIENT_IMAGE:-postgres:16}"
PGHOST_CI="${PGHOST_CI:-127.0.0.1}"
PG_ADMIN_PASSWORD="${PG_ADMIN_PASSWORD:?PG_ADMIN_PASSWORD (the CI service password) is required}"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

psql_admin() { docker run --rm -i --network host -e PGPASSWORD="${PG_ADMIN_PASSWORD}" "$PG_CLIENT_IMAGE" psql -h "$PGHOST_CI" -U postgres -v ON_ERROR_STOP=1 "$@"; }

SUFFIX="$(date +%s)"
SRC_DB="erp_v2_rehearsal_src_${SUFFIX}"
DST_DB="erp_v2_rehearsal_dst_${SUFFIX}"
OWNER="erp_owner"
BACKUP_ROLE="erp_v2_backup"
OWNER_PW="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
BACKUP_PW="$(head -c 18 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')"
echo "::add-mask::${OWNER_PW}"
echo "::add-mask::${BACKUP_PW}"

# 1. Roles as docs/deployment.md describes them, and the genesis database.
psql_admin -d postgres <<SQL
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='app_admin') THEN CREATE ROLE app_admin LOGIN BYPASSRLS; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='app_user') THEN CREATE ROLE app_user LOGIN; END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='platform_api') THEN CREATE ROLE platform_api LOGIN; END IF;
END \$\$;
CREATE ROLE ${OWNER} LOGIN BYPASSRLS CREATEROLE PASSWORD '${OWNER_PW}';
GRANT app_admin, app_user, platform_api TO ${OWNER} WITH ADMIN OPTION;
CREATE DATABASE ${SRC_DB} OWNER ${OWNER};
SQL
psql_admin -d "${SRC_DB}" -c "ALTER SCHEMA public OWNER TO app_admin; GRANT USAGE, CREATE ON SCHEMA public TO ${OWNER};"

# The disposable service uses scram-sha-256, so the passwords below are exercised.
MIG_URL="postgresql+psycopg://${OWNER}:${OWNER_PW}@${PGHOST_CI}:5432/${SRC_DB}"
docker run --rm --network host -e MIGRATION_DATABASE_URL="${MIG_URL}" "$IMAGE" \
  python -m erp_v2.migrate upgrade heads

# 2. The backup login exactly as host step H1 describes (no pg_read_all_data).
# Disposable database only: on seabone's shared erp_v2 this REVOKE would cut serving logins (docs/deployment.md H1).
psql_admin -d postgres -c "CREATE ROLE ${BACKUP_ROLE} LOGIN BYPASSRLS NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '${BACKUP_PW}';"
psql_admin -d postgres -c "REVOKE CONNECT ON DATABASE ${SRC_DB} FROM PUBLIC; GRANT CONNECT ON DATABASE ${SRC_DB} TO ${BACKUP_ROLE};"
psql_admin -d "${SRC_DB}" <<SQL
DO \$\$ DECLARE s text; BEGIN
  FOR s IN SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg\_%' AND nspname <> 'information_schema' LOOP
    EXECUTE format('GRANT USAGE ON SCHEMA %I TO ${BACKUP_ROLE}', s);
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA %I TO ${BACKUP_ROLE}', s);
    EXECUTE format('GRANT SELECT ON ALL SEQUENCES IN SCHEMA %I TO ${BACKUP_ROLE}', s);
  END LOOP;
END \$\$;
SQL
test "$(psql_admin -d postgres -Atc "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR NOT rolbypassrls FROM pg_roles WHERE rolname='${BACKUP_ROLE}'")" = "f"
test "$(psql_admin -d postgres -Atc "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member WHERE r.rolname='${BACKUP_ROLE}'")" = "0"

# 3. Capture: a CLIENT container, pg_dump piped to age with a CI-ephemeral recipient.
age-keygen -o "${WORK}/key.txt" 2>/dev/null
age-keygen -y "${WORK}/key.txt" > "${WORK}/recipients.txt"
! grep -q 'AGE-SECRET-KEY-' "${WORK}/recipients.txt"
docker run --rm --network host -e PGPASSWORD="${BACKUP_PW}" "$PG_CLIENT_IMAGE" \
  pg_dump -h "${PGHOST_CI}" -U "${BACKUP_ROLE}" -d "${SRC_DB}" --format=custom \
  | age -R "${WORK}/recipients.txt" > "${WORK}/dump.age"
test -s "${WORK}/dump.age"

# 4. Restore: decrypt with the ephemeral key into a fresh database as the owner.
psql_admin -d postgres -c "CREATE DATABASE ${DST_DB} OWNER ${OWNER};"
psql_admin -d "${DST_DB}" -c "ALTER SCHEMA public OWNER TO app_admin; GRANT USAGE, CREATE ON SCHEMA public TO ${OWNER};"
age -d -i "${WORK}/key.txt" "${WORK}/dump.age" \
  | docker run --rm -i --network host -e PGPASSWORD="${OWNER_PW}" "$PG_CLIENT_IMAGE" \
      pg_restore -h "${PGHOST_CI}" -U "${OWNER}" -d "${DST_DB}" --exit-on-error

# 5. Compare: same tables and the same stamped heads, the latter read by the image.
tables() { psql_admin -d "$1" -Atc "SELECT schemaname||'.'||tablename FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1"; }
diff <(tables "${SRC_DB}") <(tables "${DST_DB}")
rowcounts() { psql_admin -d "$1" -Atc "SELECT table_schema||'.'||table_name||'='||(xpath('/row/c/text()', query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text FROM information_schema.tables WHERE table_type='BASE TABLE' AND table_schema NOT IN ('pg_catalog','information_schema') ORDER BY 1"; }
diff <(rowcounts "${SRC_DB}") <(rowcounts "${DST_DB}")
heads() { docker run --rm --network host -e MIGRATION_DATABASE_URL="postgresql+psycopg://${OWNER}:${OWNER_PW}@${PGHOST_CI}:5432/$1" "$IMAGE" python -m erp_v2.migrate current; }
diff <(heads "${SRC_DB}") <(heads "${DST_DB}")
echo "RESTORE REHEARSAL: capture, decrypt and restore of the real image's genesis database matched."

# 6. The generic recovery-bundle rehearsal (Starter S2/S3) is NOT available yet.
if [ -n "${RECOVERY_BUNDLE_WHEEL:-}" ]; then
  echo "RECOVERY_BUNDLE_WHEEL is set but this script does not drive it yet; refusing to claim a bundle rehearsal." >&2
  exit 3
fi
echo "NOT RUN: recovery-bundle rehearsal (needs Starter S2/S3)."
