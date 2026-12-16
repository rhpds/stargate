-- Read-only Postgres role for reviewing StarGate data from outside the app.
--
-- Idempotent: safe to re-run after a migration to pick up new tables.
--
--   oc exec -i -n stargate deploy/stargate-postgres -- \
--       psql -U stargate -d stargate -v ro_role=stargate_ro -v ro_password=... -f -
--
-- Expects two psql variables:
--   ro_role      role name (default stargate_ro; scripts/grant-readonly-db.sh sets it)
--   ro_password  password for a newly created role, or to reset an existing one
--
-- The grant is an allowlist, not a blocklist. A new table is unreadable until
-- somebody adds it here, which is the intended default: the failure mode of a
-- blocklist is that the next migration quietly publishes whatever it writes.
-- tests/test_readonly_role_sql.py fails when db/models.py grows a table that is
-- neither granted nor explicitly excluded.

\set ON_ERROR_STOP on
SET client_min_messages = warning;

\if :{?ro_role}
\else
  \echo 'error: pass -v ro_role=<name> (or use scripts/grant-readonly-db.sh)'
  \quit 1
\endif
\if :{?ro_password}
\else
  \echo 'error: pass -v ro_password=<password> (or use scripts/grant-readonly-db.sh)'
  \quit 1
\endif

-- ── role ───────────────────────────────────────────────────────────────────
SELECT format('CREATE ROLE %I LOGIN', :'ro_role')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'ro_role')
\gexec

SELECT format('ALTER ROLE %I LOGIN PASSWORD %L', :'ro_role', :'ro_password')
\gexec

-- Defensive: never inherit a login role into a superuser or another group.
SELECT format('ALTER ROLE %I NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS', :'ro_role')
\gexec

-- Session defaults. These are guard rails, not the enforcement — enforcement is
-- the absence of INSERT/UPDATE/DELETE grants below. A reviewer can SET
-- default_transaction_read_only back to off and still cannot write.
SELECT format('ALTER ROLE %I SET default_transaction_read_only = on', :'ro_role')
\gexec
SELECT format('ALTER ROLE %I SET statement_timeout = %L', :'ro_role', '60s')
\gexec
SELECT format('ALTER ROLE %I SET idle_in_transaction_session_timeout = %L', :'ro_role', '60s')
\gexec
-- Keep an ad-hoc query from spilling gigabytes of sort/join data into the
-- volume the app also writes to.
SELECT format('ALTER ROLE %I SET work_mem = %L', :'ro_role', '16MB')
\gexec
SELECT format('ALTER ROLE %I SET temp_file_limit = %L', :'ro_role', '2GB')
\gexec

SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'ro_role')
\gexec
SELECT format('GRANT USAGE ON SCHEMA public TO %I', :'ro_role')
\gexec

-- ── allowlist ──────────────────────────────────────────────────────────────
CREATE TEMP TABLE _ro_grant(tbl text PRIMARY KEY);
INSERT INTO _ro_grant(tbl) VALUES
    ('aap_job_metrics'),
    ('adjudications'),
    ('alembic_version'),
    ('capacity_forecasts'),
    ('constraint_violations'),
    ('evaluations'),
    ('event_log'),
    ('glx_audit_events'),
    ('glx_classifications'),
    ('glx_constraint_definitions'),
    ('glx_hypotheses'),
    ('glx_launchpad_intelligence'),
    ('glx_learned_patterns'),
    ('glx_llm_stability_records'),
    ('glx_mpc_cycles'),
    ('glx_nano_obs_records'),
    ('glx_routing_decisions'),
    ('investigation_source_events'),
    ('investigations'),
    ('knowledge_entries'),
    ('known_issues'),
    ('lab_identities'),
    ('lab_mappings'),
    ('lab_placements'),
    ('llm_feedback'),
    ('llm_metrics'),
    ('mv_cluster_summary'),
    ('mv_evaluation_trends'),
    ('mv_lab_eval_summary'),
    ('mv_mttr_by_class'),
    ('mv_overview_snapshot'),
    ('mv_pipeline_stages'),
    ('pool_snapshots'),
    ('precision_digests'),
    ('proposed_classifications'),
    ('provisioning_snapshots'),
    ('receipts'),
    ('remediations'),
    ('resolution_records'),
    ('runs'),
    ('sandbox_api_metrics'),
    ('scan_snapshots'),
    ('source_events'),
    ('stages'),
    ('trend_signals');

-- Anything not on the allowlist, for the record. reasons are printed at the end
-- so a reviewer sees what they are missing and why, rather than guessing.
CREATE TEMP TABLE _ro_exclude(tbl text PRIMARY KEY, reason text);
INSERT INTO _ro_exclude(tbl, reason) VALUES
    ('audit_log', 'approved/executed action payloads and results'),
    ('evidence', '59 GB / 146M rows, no index on timestamp — any scan hurts the app'),
    ('external_tickets', 'Jira payloads, not failure data'),
    ('lab_remediation_config', 'remediation action config'),
    ('mcp_calls', 'API key ids and request paths'),
    ('notification_deliveries', 'Slack delivery payloads and dedup keys'),
    ('pending_actions', 'queued writes with payloads'),
    ('rotation_credentials', 'credential inventory'),
    ('rotation_snapshots', 'credential rotation state'),
    ('rotation_tickets', 'credential rotation tickets'),
    ('runs_ns_backfill_20261123', 'one-off repair table, kept only as an undo path');

-- Fail loudly rather than silently granting nothing when a table is renamed.
DO $$
DECLARE missing text;
BEGIN
    SELECT string_agg(g.tbl, ', ') INTO missing
    FROM _ro_grant g
    LEFT JOIN pg_class c
           ON c.relname = g.tbl AND c.relnamespace = 'public'::regnamespace
    WHERE c.oid IS NULL;

    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'readonly_role.sql: no such table(s) in public: %', missing;
    END IF;
END $$;

-- Take back anything a previous run (or a manual grant) left behind.
SELECT format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', :'ro_role')
\gexec

SELECT format('GRANT SELECT ON %I TO %I', g.tbl, :'ro_role')
FROM _ro_grant g
\gexec

-- ── report ─────────────────────────────────────────────────────────────────
\echo '--- granted'
SELECT g.tbl, pg_size_pretty(pg_total_relation_size(c.oid)) AS size
FROM _ro_grant g
JOIN pg_class c ON c.relname = g.tbl AND c.relnamespace = 'public'::regnamespace
ORDER BY pg_total_relation_size(c.oid) DESC;

\echo '--- not granted'
SELECT e.tbl, pg_size_pretty(pg_total_relation_size(c.oid)) AS size, e.reason
FROM _ro_exclude e
JOIN pg_class c ON c.relname = e.tbl AND c.relnamespace = 'public'::regnamespace
ORDER BY pg_total_relation_size(c.oid) DESC;

\echo '--- in public but on neither list (unreadable until somebody decides)'
SELECT c.relname
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND c.relname NOT LIKE '\_%'
  AND c.relname NOT IN (SELECT tbl FROM _ro_grant)
  AND c.relname NOT IN (SELECT tbl FROM _ro_exclude)
ORDER BY c.relname;
