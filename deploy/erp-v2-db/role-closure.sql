-- ERP v2 dedicated cluster: the Dotmac role closure (no passwords).
-- Run as the cluster superuser, connected to database `postgres`:
--   docker exec -i erp_v2_db psql -X -U postgres -d postgres \
--     -v ON_ERROR_STOP=1 < deploy/erp-v2-db/role-closure.sql
-- Idempotent. Apply at L1 (roles), again after CREATE DATABASE and
-- after any restore (the dump carries no database ACL, and
-- `pg_dumpall --roles-only --no-role-passwords` carries no passwords).
-- Login passwords are set separately with `\password`, never here.
--
-- Names are the unchanged Starter kernel constants. Nine roles:
--   NOLOGIN groups : app_admin (BYPASSRLS), app_user, platform_api,
--                    outbox_dispatcher, platform_outbox_dispatcher,
--                    erp_billing_opening_writer
--   LOGIN          : erp_owner (BYPASSRLS, no CREATEROLE),
--                    erp_v2_runtime, erp_v2_platform
-- Dispatchers stay NOLOGIN. Enabling one needs LOGIN, a password and a
-- pg_hba line under its own go (docs/erp-v2-db.md).
BEGIN;

DO $closure$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT * FROM (VALUES
            ('app_admin',                  false, true),
            ('app_user',                   false, false),
            ('platform_api',               false, false),
            ('outbox_dispatcher',          false, false),
            ('platform_outbox_dispatcher', false, false),
            ('erp_billing_opening_writer', false, false),
            ('erp_owner',                  true,  true),
            ('erp_v2_runtime',             true,  false),
            ('erp_v2_platform',            true,  false)
        ) AS t(rolname, can_login, bypass_rls)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r.rolname) THEN
            EXECUTE format('CREATE ROLE %I', r.rolname);
        END IF;
        EXECUTE format(
            'ALTER ROLE %I NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION %s %s INHERIT',
            r.rolname,
            CASE WHEN r.can_login THEN 'LOGIN' ELSE 'NOLOGIN' END,
            CASE WHEN r.bypass_rls THEN 'BYPASSRLS' ELSE 'NOBYPASSRLS' END);
    END LOOP;
END
$closure$;

-- Memberships (grantor postgres, no ADMIN option). erp_owner is the
-- migration identity: it needs app_admin/app_user with SET so that
-- migrations can ALTER ... OWNER TO them and `SET LOCAL ROLE app_admin`.
-- Inside this cluster app_admin owns nothing of v1, so that is harmless.
GRANT app_admin    TO erp_owner       WITH INHERIT TRUE, SET TRUE;
GRANT app_user     TO erp_owner       WITH INHERIT TRUE, SET TRUE;
GRANT app_user     TO erp_v2_runtime  WITH INHERIT TRUE, SET TRUE;
GRANT platform_api TO erp_v2_platform WITH INHERIT TRUE, SET TRUE;

-- Database ACL (F10). Skipped with a notice until the database exists
-- (see create-database.sql); re-apply after CREATE DATABASE / restore.
DO $acl$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_database WHERE datname = 'erp_v2') THEN
        REVOKE ALL ON DATABASE erp_v2 FROM PUBLIC;
        GRANT CONNECT ON DATABASE erp_v2 TO erp_v2_runtime, erp_v2_platform;
    ELSE
        RAISE NOTICE 'database erp_v2 does not exist yet: DB ACL not applied; re-run after create-database.sql';
    END IF;
END
$acl$;

COMMIT;
