-- Create the erp_v2 database exactly as the old cluster has it
-- (UTF8, libc provider, en_US.utf8; F4). Run once as the superuser,
-- connected to `postgres`, AFTER role-closure.sql (erp_owner must
-- exist), then re-run role-closure.sql to apply the database ACL:
--   docker exec -i erp_v2_db psql -X -U postgres -d postgres \
--     -v ON_ERROR_STOP=1 < deploy/erp-v2-db/create-database.sql
-- CREATE DATABASE is not idempotent by design (it fails if the database
-- exists); the schema block after it is idempotent and equals what a dump
-- restore carries, so it is also safe to re-run after a restore.
CREATE DATABASE erp_v2 OWNER erp_owner TEMPLATE template0
    ENCODING 'UTF8' LOCALE_PROVIDER libc
    LC_COLLATE 'en_US.utf8' LC_CTYPE 'en_US.utf8';

-- A fresh genesis needs the public schema owned by app_admin (v1 shape;
-- migrations and the restage DR step rely on it) and usable by the
-- migration identity. A dump restore already carries both.
\connect erp_v2
ALTER SCHEMA public OWNER TO app_admin;
GRANT CREATE, USAGE ON SCHEMA public TO erp_owner;
