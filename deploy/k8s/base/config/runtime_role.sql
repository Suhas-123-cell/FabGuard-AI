-- Creates (or refreshes) the three PostgreSQL roles the application processes connect as, each with
-- the table privileges that process needs and nothing else. It runs as the owner role, AFTER
-- fabguard-init has created the tables, and is idempotent: it resets every grant of the three roles
-- to exactly what is listed below, so running it again re-applies the passwords, repairs drift and
-- narrows the grants of an older version of this script.
--
-- The owner role (POSTGRES_USER, a superuser in the Compose and Kubernetes PostgreSQL containers, the
-- RDS master user on AWS) keeps DDL, extensions and migrations, and is used by fabguard-init and by
-- this script only. None of the runtime roles is a superuser, owns an object or has CREATE on schema
-- public, so none can drop or alter a table, change a constraint, create an extension or add an
-- object. fabguard-init creates every table, including the LangGraph checkpoint tables, and no runtime
-- process runs DDL.
--
-- Roles (one per kind of process, so a compromise of one does not hold the others' privileges):
--   api     FABGUARD_RUNTIME_DB_USER (fabguard_app). Authenticates callers and is the ONLY role that can
--           write approvals and tickets (INSERT only: there is no UPDATE and no DELETE, so an approval
--           or a ticket can be created through the API's reviewer check but never rewritten).
--           Ingests events (incidents, revisions, deliveries) and requests re-investigations.
--   worker  FABGUARD_WORKER_DB_USER (fabguard_worker). Claims deliveries, runs investigations and saves
--           reports and the LangGraph checkpoints. It reads approvals and tickets and cannot write
--           them, so a compromised worker (it handles LLM output) cannot forge or alter an approval.
--   ui      FABGUARD_UI_DB_USER (fabguard_ui). The Streamlit UI (no login), fabguard-replay and
--           fabguard-monitor. It can read, and register evidence artifacts (INSERT on
--           artifact_references); it cannot touch incidents, reports, approvals or tickets.
-- DELETE and TRUNCATE are not granted to anyone: nothing at runtime deletes (the reference corpus is
-- re-indexed by fabguard-init, as the owner). Every role may SELECT every table. A table added by a
-- later migration is therefore readable but not writable until it is listed here: a new write path
-- fails closed with "permission denied" and needs a line below.
-- SELECT ... FOR UPDATE needs UPDATE privilege, which is why `api` has UPDATE on reports (it locks the
-- report row while approving) although it never changes one.
--
-- The three roles are separate identities in PostgreSQL but each is still shared by every replica of
-- its process type, and the three processes of one role (the UI, replay and monitor) are not
-- separated from each other.
--
-- Connection: psql -f runtime_role.sql with PGHOST, PGUSER, PGPASSWORD and PGDATABASE (the owner) in
-- the environment, and FABGUARD_RUNTIME_DB_USER/_PASSWORD, FABGUARD_WORKER_DB_USER/_PASSWORD and
-- FABGUARD_UI_DB_USER/_PASSWORD, all read with \getenv, so no password is ever on a command line.
\set ON_ERROR_STOP on
\getenv api_user FABGUARD_RUNTIME_DB_USER
\getenv api_password FABGUARD_RUNTIME_DB_PASSWORD
\getenv worker_user FABGUARD_WORKER_DB_USER
\getenv worker_password FABGUARD_WORKER_DB_PASSWORD
\getenv ui_user FABGUARD_UI_DB_USER
\getenv ui_password FABGUARD_UI_DB_PASSWORD

-- A missing variable must fail the run (psql exits 3 on an error under ON_ERROR_STOP).
\if :{?api_user}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_RUNTIME_DB_USER is not set'; END $$;
\endif
\if :{?api_password}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_RUNTIME_DB_PASSWORD is not set'; END $$;
\endif
\if :{?worker_user}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_WORKER_DB_USER is not set'; END $$;
\endif
\if :{?worker_password}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_WORKER_DB_PASSWORD is not set'; END $$;
\endif
\if :{?ui_user}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_UI_DB_USER is not set'; END $$;
\endif
\if :{?ui_password}
\else
  DO $$ BEGIN RAISE EXCEPTION 'FABGUARD_UI_DB_PASSWORD is not set'; END $$;
\endif

-- Three different names, none of them the owner: a shared name would silently merge two roles.
SELECT count(DISTINCT n) = 3 AND NOT bool_or(n = current_user) AS names_ok
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gset
\if :names_ok
\else
  DO $$ BEGIN RAISE EXCEPTION 'the three runtime role names must be different from each other and from the owner'; END $$;
\endif

-- The tables must exist: this script runs after fabguard-init, not before.
SELECT bool_and(to_regclass('public.' || t) IS NOT NULL) AS tables_ok
FROM unnest(ARRAY['incidents', 'event_deliveries', 'investigation_revisions', 'reports', 'approvals',
                  'tickets', 'artifact_references', 'reference_passages', 'schema_migrations',
                  'checkpoints', 'checkpoint_blobs', 'checkpoint_writes', 'checkpoint_migrations']) AS t
\gset
\if :tables_ok
\else
  DO $$ BEGIN RAISE EXCEPTION 'application tables are missing: run fabguard-init before this script'; END $$;
\endif

-- Create the roles and set their passwords and attributes.
SELECT format('CREATE ROLE %I LOGIN', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = n)
\gexec

-- SUPERUSER, REPLICATION and BYPASSRLS are deliberately not named here. Only a superuser may even
-- mention those attributes (NOSUPERUSER included), and on AWS the owner is the RDS master user, which
-- is not one: a statement that named them would fail there. CREATE ROLE already yields the safe
-- default for all three, and the check below fails the run if an existing role has gained one.
SELECT format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOCREATEDB NOCREATEROLE INHERIT', n, p)
FROM (VALUES (:'api_user', :'api_password'),
             (:'worker_user', :'worker_password'),
             (:'ui_user', :'ui_password')) AS v(n, p)
\gexec

SELECT count(*) = 0 AS attributes_ok
FROM pg_roles
WHERE rolname IN (:'api_user', :'worker_user', :'ui_user')
  AND (rolsuper OR rolreplication OR rolbypassrls OR rolcreaterole OR rolcreatedb)
\gset
\if :attributes_ok
\else
  DO $$ BEGIN RAISE EXCEPTION 'a runtime role is a superuser or has REPLICATION, BYPASSRLS, CREATEROLE or CREATEDB: remove the attribute as a superuser, or drop the role'; END $$;
\endif

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec
-- PostgreSQL 15 and later do not give PUBLIC CREATE on schema public; older servers do.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
-- Also removes a CREATE that an earlier version of this script granted to an existing role.
SELECT format('REVOKE CREATE ON SCHEMA public FROM %I', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec

-- Start from nothing, then grant exactly the list below. This also removes the table-wide
-- SELECT, INSERT, UPDATE that an earlier version gave one shared role on every table, and the default
-- privileges it set on tables the owner creates later.
SELECT format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec
SELECT format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON TABLES FROM %I', current_user, n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec
SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I', current_user, n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec

SELECT format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', n)
FROM (VALUES (:'api_user'), (:'worker_user'), (:'ui_user')) AS v(n)
\gexec

SELECT format('GRANT %s ON TABLE public.%I TO %I', g.privs, g.tbl, g.who)
FROM (VALUES
  -- api: ingest and re-investigation requests, and the only writer of approvals and tickets
  (:'api_user', 'INSERT, UPDATE', 'incidents'),
  (:'api_user', 'INSERT, UPDATE', 'investigation_revisions'),
  (:'api_user', 'INSERT, UPDATE', 'event_deliveries'),
  (:'api_user', 'UPDATE', 'reports'),
  (:'api_user', 'INSERT', 'approvals'),
  (:'api_user', 'INSERT', 'tickets'),
  -- worker: the investigation pipeline and its LangGraph checkpoints
  (:'worker_user', 'INSERT, UPDATE', 'incidents'),
  (:'worker_user', 'INSERT, UPDATE', 'investigation_revisions'),
  (:'worker_user', 'INSERT, UPDATE', 'event_deliveries'),
  (:'worker_user', 'INSERT, UPDATE', 'reports'),
  (:'worker_user', 'INSERT, UPDATE', 'checkpoints'),
  (:'worker_user', 'INSERT, UPDATE', 'checkpoint_blobs'),
  (:'worker_user', 'INSERT, UPDATE', 'checkpoint_writes'),
  -- ui, replay, monitor: register evidence artifacts
  (:'ui_user', 'INSERT', 'artifact_references')
) AS g(who, privs, tbl)
\gexec
