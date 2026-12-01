#!/usr/bin/env bash
# Host-side read-back for the dedicated ERP v2 cluster (D1, PR-1 (d)).
# Read-only. Runs scripts/verify_db_separation.sql through the container
# socket, then the Docker checks SQL cannot see:
#   - erp_v2_db publishes NO ports            (PortBindings == {})
#   - erp_v2_db is on erp_v2_internal only
#   - the app is on exactly erp_v2_edge + erp_v2_internal (not
#     dotmac_default)
# Usage: verify_db_separation.sh [--no-app]   (--no-app: app not started yet)
# Settings: ERP_V2_DB_CONTAINER (erp_v2_db), ERP_V2_APP_CONTAINER
# (dotmac_erp_v2_app), ERP_V2_DB_EXEC ("docker exec -i <db container>").
set -Eeuo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DBC="${ERP_V2_DB_CONTAINER:-erp_v2_db}"
APPC="${ERP_V2_APP_CONTAINER:-dotmac_erp_v2_app}"
DBEXEC="${ERP_V2_DB_EXEC:-docker exec -i $DBC}"
CHECK_APP=1
[[ "${1:-}" == "--no-app" ]] && CHECK_APP=0

fail=0
bad() { echo "FAIL: $*" >&2; fail=1; }

# shellcheck disable=SC2086  # DBEXEC is a deliberate word-split command prefix
$DBEXEC psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 < "$HERE/verify_db_separation.sql" || bad "SQL verifier"

ports=$(docker inspect "$DBC" --format '{{json .HostConfig.PortBindings}}')
[[ "$ports" == "{}" ]] || bad "$DBC publishes ports: $ports"

dbnets=$(docker inspect "$DBC" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}')
[[ "$dbnets" == "erp_v2_internal " ]] || bad "$DBC networks are [$dbnets], want exactly [erp_v2_internal ]"

if [[ $CHECK_APP -eq 1 ]]; then
  appnets=$(docker inspect "$APPC" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}')
  [[ "$appnets" == "erp_v2_edge erp_v2_internal " ]] || bad "$APPC networks are [$appnets], want exactly [erp_v2_edge erp_v2_internal ]"
fi

if [[ $fail -ne 0 ]]; then echo "verify_db_separation: FAILED" >&2; exit 1; fi
echo "verify_db_separation: OK"
