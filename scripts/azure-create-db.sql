-- Studio 3 tačke's database on Positive Vibes' Azure Flexible Server.
--
-- One server, two apps: Studio 3 tačke gets its own database AND its own login,
-- so its DATABASE_URL can't reach Positive Vibes' data and PV's admin password
-- never goes into a second Render service.
--
-- Run once, as the server admin, connected to the `postgres` database:
--
--   export S3T_DB_PASSWORD="$(openssl rand -hex 24)"
--   psql "host=positivevibesdb.postgres.database.azure.com port=5432 dbname=postgres user=<admin> sslmode=require" \
--        -v app_password="$S3T_DB_PASSWORD" -f scripts/azure-create-db.sql
--
-- Then DATABASE_URL for Render is:
--   postgresql://studio3tacke:$S3T_DB_PASSWORD@positivevibesdb.postgres.database.azure.com:5432/studio3tacke?sslmode=require
-- (hex, so nothing in it needs URL-escaping — cf. the `%` PV tripped over).

\set ON_ERROR_STOP on

CREATE ROLE studio3tacke LOGIN PASSWORD :'app_password';

-- Postgres 16+ only lets you hand a database to a role you are a member of.
GRANT studio3tacke TO CURRENT_USER;

CREATE DATABASE studio3tacke OWNER studio3tacke;

-- Only its own login connects to it (the admin still can, as admin).
REVOKE CONNECT ON DATABASE studio3tacke FROM PUBLIC;
GRANT CONNECT ON DATABASE studio3tacke TO studio3tacke;

-- On Azure the new database's `public` schema belongs to azure_pg_admin, not
-- to the database owner as in stock Postgres 15+, so Alembic got "permission
-- denied for schema public" (2026-12-03). Hand the schema over explicitly.
\connect studio3tacke
ALTER SCHEMA public OWNER TO studio3tacke;
