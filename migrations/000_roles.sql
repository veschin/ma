-- 000_roles.sql: least-privileged login role for the runner.
-- Applied by scripts/pg-up (or the test harness) with the psql variable runtime_pw
-- set from stdin; it is never passed on a command line. Safe to re-run.
DO
$role$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'metacognitive_runtime') THEN
        CREATE ROLE metacognitive_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
    ALTER ROLE metacognitive_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
END
$role$;
-- The password is set by a separate statement so that psql interpolates the variable.
ALTER ROLE metacognitive_runtime WITH LOGIN PASSWORD :'runtime_pw';
