-- Create the erp_v2 database exactly as the old cluster has it
-- (UTF8, libc provider, en_US.utf8; F4). Run once as the superuser,
-- connected to `postgres`, AFTER role-closure.sql (erp_owner must
-- exist), then re-run role-closure.sql to apply the database ACL:
--   docker exec -i erp_v2_db psql -X -U postgres -d postgres \
--     -v ON_ERROR_STOP=1 < deploy/erp-v2-db/create-database.sql
-- Not idempotent by design: it fails if the database already exists.
CREATE DATABASE erp_v2 OWNER erp_owner TEMPLATE template0
    ENCODING 'UTF8' LOCALE_PROVIDER libc
    LC_COLLATE 'en_US.utf8' LC_CTYPE 'en_US.utf8';
