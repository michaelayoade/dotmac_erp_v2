-- Read-only verifier for the ERP v2 dedicated cluster (D1, PR-1 (d)).
-- Run as the superuser, connected to `postgres`:
--   docker exec -i erp_v2_db psql -X -U postgres -d postgres \
--     -v ON_ERROR_STOP=1 < scripts/verify_db_separation.sql
-- Exits non-zero (ERROR) on any mismatch and lists every failed
-- check. It cannot see Docker networks or ports: run
-- scripts/verify_db_separation.sh for those host read-backs.
BEGIN READ ONLY;

DO $verify$
DECLARE
    bad record;
    failed int := 0;
    total int := 0;
BEGIN
    FOR bad IN
        WITH chk(name, expected, actual) AS (
-- 1. Non-pg_ role set is exactly the closure plus the superuser.
            SELECT 'role set',
              'app_admin,app_user,erp_billing_opening_writer,erp_owner,erp_v2_platform,erp_v2_runtime,outbox_dispatcher,platform_api,platform_outbox_dispatcher,postgres',
              (SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolname NOT LIKE 'pg\_%')
            
            UNION ALL
            
            -- 2. LOGIN set.
            SELECT 'LOGIN set',
              'erp_owner,erp_v2_platform,erp_v2_runtime,postgres',
              (SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles
                WHERE rolcanlogin AND rolname NOT LIKE 'pg\_%')
            
            UNION ALL
            
            -- 3. Attributes: only postgres is superuser; BYPASSRLS only app_admin
            --    and erp_owner; nobody but postgres has CREATEROLE/CREATEDB/REPLICATION.
            SELECT 'superuser set', 'postgres',
              (SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles WHERE rolsuper)
            
            UNION ALL
            SELECT 'BYPASSRLS set (non-superuser)', 'app_admin,erp_owner',
              (SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles
                WHERE rolbypassrls AND NOT rolsuper)
            
            UNION ALL
            SELECT 'CREATEROLE/CREATEDB/REPLICATION (non-superuser)', '',
              coalesce((SELECT string_agg(rolname, ',' ORDER BY rolname) FROM pg_roles
                WHERE (rolcreaterole OR rolcreatedb OR rolreplication) AND NOT rolsuper), '')
            
            UNION ALL
            
            -- 4. Memberships and their options. The pg_monitor family (pg_* members) is ignored; any
            --    non-pg_ member of anything, including a pg_* group, is listed.
            SELECT 'memberships (admin_option=f, inherit=t, set=t)',
              'app_admin<-erp_owner(false,true,true),app_user<-erp_owner(false,true,true),app_user<-erp_v2_runtime(false,true,true),platform_api<-erp_v2_platform(false,true,true)',
              (SELECT string_agg(g.rolname || '<-' || m.rolname || '(' || am.admin_option::text
                                 || ',' || am.inherit_option::text || ',' || am.set_option::text || ')',
                                 ',' ORDER BY g.rolname, m.rolname)
                 FROM pg_auth_members am
                 JOIN pg_roles g ON g.oid = am.roleid
                 JOIN pg_roles m ON m.oid = am.member
                WHERE m.rolname NOT LIKE 'pg\_%')

            UNION ALL
            
            -- 5. Database list: only erp_v2 and the postgres/template DBs.
            SELECT 'databases', 'erp_v2,postgres,template0,template1',
              (SELECT string_agg(datname, ',' ORDER BY datname) FROM pg_database)
            
            UNION ALL
            
            -- 6. erp_v2 shape: owner, encoding, collation, provider.
            SELECT 'erp_v2 owner/encoding/collate/ctype/provider',
              'erp_owner|UTF8|en_US.utf8|en_US.utf8|c',
              (SELECT pg_get_userbyid(datdba) || '|' || pg_encoding_to_char(encoding) || '|'
                      || datcollate || '|' || datctype || '|' || datlocprovider::text
                 FROM pg_database WHERE datname = 'erp_v2')
            
            UNION ALL
            
            -- 7. erp_v2 ACL: PUBLIC has no CONNECT/TEMP; runtime and platform
            --    CONNECT; every other role has no CONNECT/TEMP/CREATE through the
            --    ACL (owner and superuser excluded).
            SELECT 'PUBLIC grantee in erp_v2 ACL', 'false',
              (SELECT (EXISTS (SELECT 1 FROM aclexplode(coalesce(datacl, acldefault('d', datdba))) a
                               WHERE a.grantee = 0))::text
                 FROM pg_database WHERE datname = 'erp_v2')
            
            UNION ALL
            SELECT 'erp_v2 CONNECT grantees (non-owner)', 'erp_v2_platform,erp_v2_runtime',
              (SELECT coalesce(string_agg(pg_get_userbyid(a.grantee), ',' ORDER BY pg_get_userbyid(a.grantee)), '')
                 FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
                WHERE d.datname = 'erp_v2' AND a.privilege_type = 'CONNECT' AND a.grantee <> d.datdba)
            
            UNION ALL
            SELECT 'erp_v2 non-CONNECT privileges to non-owner', '',
              (SELECT coalesce(string_agg(pg_get_userbyid(a.grantee) || ':' || a.privilege_type, ',' ORDER BY pg_get_userbyid(a.grantee), a.privilege_type), '')
                 FROM pg_database d, aclexplode(coalesce(d.datacl, acldefault('d', d.datdba))) a
                WHERE d.datname = 'erp_v2' AND a.privilege_type <> 'CONNECT' AND a.grantee <> d.datdba)

            UNION ALL
            SELECT 'server setting ' || e.k, e.v, (SELECT current_setting(e.k))
              FROM (VALUES
                ('timezone', 'UTC'), ('log_timezone', 'UTC'),
                ('default_text_search_config', 'pg_catalog.english'),
                ('lc_messages', 'en_US.utf8'), ('lc_monetary', 'en_US.utf8'),
                ('lc_numeric', 'en_US.utf8'), ('lc_time', 'en_US.utf8'),
                ('datestyle', 'ISO, MDY'), ('dynamic_shared_memory_type', 'posix'),
                ('password_encryption', 'scram-sha-256'), ('log_connections', 'on')
              ) AS e(k, v)
        )
        SELECT * FROM chk ORDER BY name
    LOOP
        total := total + 1;
        IF bad.expected IS DISTINCT FROM bad.actual THEN
            failed := failed + 1;
            RAISE WARNING 'FAIL %: expected [%] actual [%]', bad.name, bad.expected, bad.actual;
        END IF;
    END LOOP;
    IF failed > 0 THEN
        RAISE EXCEPTION 'verify_db_separation: % of % check(s) failed', failed, total;
    END IF;
    RAISE NOTICE 'verify_db_separation: all % checks passed', total;
END
$verify$;

ROLLBACK;

-- Inside erp_v2: public schema owner and the migration identity's access.
\connect erp_v2
BEGIN READ ONLY;
DO $schema$
BEGIN
    IF (SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = 'public')
       IS DISTINCT FROM 'app_admin' THEN
        RAISE EXCEPTION 'verify_db_separation: schema public is not owned by app_admin';
    END IF;
    IF NOT (has_schema_privilege('erp_owner', 'public', 'CREATE')
            AND has_schema_privilege('erp_owner', 'public', 'USAGE')) THEN
        RAISE EXCEPTION 'verify_db_separation: erp_owner lacks access to schema public';
    END IF;
    RAISE NOTICE 'verify_db_separation: schema public owner/grants ok';
END
$schema$;
ROLLBACK;
