-- Creates (or refreshes) the PostgreSQL role the API, the worker and the UI connect as, with data
-- access only. It runs as the owner role, before fabguard-init, so that the tables init creates
-- already carry the grants through ALTER DEFAULT PRIVILEGES. It is idempotent: running it again
-- updates the password, re-grants on the tables that exist now and changes nothing else.
--
-- The owner role (POSTGRES_USER, a superuser in the Compose and Kubernetes PostgreSQL containers)
-- keeps DDL, extensions and migrations, and is used by fabguard-init only. The runtime role is not
-- a superuser, owns no object, and therefore cannot drop or alter a table, change a constraint,
-- create an extension or read another database's settings. What it may do:
--   SELECT, INSERT, UPDATE on every table (DELETE is not granted: nothing at runtime deletes;
--   the reference corpus is re-indexed by fabguard-init, as the owner), and USAGE on sequences.
--   CREATE on schema public, and that is a known gap: fabguard-worker calls the LangGraph
--   checkpointer's setup() at start, whose first statement is CREATE TABLE IF NOT EXISTS, and
--   PostgreSQL checks the schema's CREATE privilege before it looks for the existing table. The
--   tables already exist (fabguard-init made them), so nothing is created in practice. A process
--   that runs as this role can still add new objects to schema public, though not change existing
--   ones. Remove the GRANT CREATE below once the worker stops running DDL at start.
--
-- Connection: psql "$OWNER_URL" -f runtime_role.sql, with FABGUARD_RUNTIME_DB_USER and
-- FABGUARD_RUNTIME_DB_PASSWORD in the environment (read with \getenv, so the password is never on a
-- command line or in a log).
\set ON_ERROR_STOP on
\getenv runtime_user FABGUARD_RUNTIME_DB_USER
\getenv runtime_password FABGUARD_RUNTIME_DB_PASSWORD

-- A missing variable must fail the run (psql exits 3 on an error under ON_ERROR_STOP).
\if :{?runtime_user}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_RUNTIME_DB_USER is not set'; END $$;
\endif
\if :{?runtime_password}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_RUNTIME_DB_PASSWORD is not set'; END $$;
\endif

SELECT format('CREATE ROLE %I LOGIN', :'runtime_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'runtime_user')
\gexec

SELECT format(
  'ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS INHERIT',
  :'runtime_user', :'runtime_password')
\gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'runtime_user')
\gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'runtime_user')
\gexec
-- PostgreSQL 15 and later do not give PUBLIC CREATE on schema public; older servers do.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
SELECT format('GRANT CREATE ON SCHEMA public TO %I', :'runtime_user')
\gexec

SELECT format('GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO %I', :'runtime_user')
\gexec
SELECT format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO %I', :'runtime_user')
\gexec

-- Tables and sequences that the owner creates later (the next migration, the checkpoint tables).
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE ON TABLES TO %I',
              current_user, :'runtime_user')
\gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO %I',
              current_user, :'runtime_user')
\gexec
