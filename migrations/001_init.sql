-- 001_init.sql: state of the metacognitive-autonomy runner in schema metacognitive_autonomy.
-- Idempotent DDL applied in one transaction by `ma migrate`. The runtime role can append
-- audit rows and change only scheduler-owned columns; it can never rewrite a request,
-- a pinned catalogue, a grade, a payload version or an event, and it can never delete.
CREATE TABLE IF NOT EXISTS runs (
    id text PRIMARY KEY,
    request text NOT NULL,
    locale text NOT NULL DEFAULT 'en',
    mode text CHECK (mode IN ('RESEARCH', 'ANALYSIS', 'DEVELOPMENT')),
    revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
    grade text NOT NULL CHECK (grade IN ('PROTOTYPE', 'APPROVED')),
    lifecycle text NOT NULL DEFAULT 'INTAKE'
        CHECK (lifecycle IN ('INTAKE', 'RUNNING', 'WAITING_USER', 'FINISHED')),
    catalogue jsonb NOT NULL,
    policy jsonb NOT NULL,
    form jsonb,
    confirmed jsonb,
    workdir text,
    session_id text,
    outcome jsonb,
    budget jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs(id),
    revision integer NOT NULL,
    kind text NOT NULL,
    submission_id text,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (run_id, submission_id),
    UNIQUE (run_id, sequence)
);

CREATE TABLE IF NOT EXISTS jobs (
    run_id text NOT NULL REFERENCES runs(id),
    id text NOT NULL,
    method_id text NOT NULL,
    method_version text NOT NULL,
    subject_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('DETERMINISTIC', 'MODEL', 'SESSION', 'JEV')),
    fingerprint text NOT NULL,
    inputs jsonb NOT NULL,
    dependencies text[] NOT NULL DEFAULT '{}',
    status text NOT NULL
        CHECK (status IN ('QUEUED', 'LEASED', 'ACCEPTED', 'FAILED', 'INVALIDATED')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    batch_id text,
    lease_until timestamptz,
    result_event bigint,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, id),
    UNIQUE (run_id, method_id, method_version, subject_id, fingerprint),
    FOREIGN KEY (run_id, result_event) REFERENCES events(run_id, sequence)
);

CREATE TABLE IF NOT EXISTS records (
    run_id text NOT NULL REFERENCES runs(id),
    id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    kind text NOT NULL CHECK (kind IN (
        'contract', 'goal', 'requirement', 'preference', 'domain_claim', 'assumption',
        'hypothesis', 'evidence', 'research_question', 'source_search', 'source',
        'method_instance', 'applicability', 'obligation', 'obstacle', 'alternative',
        'tradeoff', 'decision', 'invariant', 'scenario', 'counterexample',
        'verification', 'artifact', 'unknown', 'semantic_judgment', 'calculation',
        'deferral', 'conflict', 'candidate_method')),
    origin text NOT NULL CHECK (origin IN (
        'USER_CONFIRMED', 'SOURCE_EXTRACT', 'OBSERVED', 'DERIVED', 'HYPOTHESIS')),
    scope text NOT NULL,
    payload jsonb NOT NULL,
    verification text NOT NULL CHECK (verification IN (
        'DECLARED', 'EXACT_MATCH', 'OBSERVED', 'RELAYED', 'DERIVED',
        'STRUCTURE_VALIDATED', 'ATTRIBUTED')),
    valid boolean NOT NULL DEFAULT true,
    event_sequence bigint NOT NULL,
    PRIMARY KEY (run_id, id, version),
    FOREIGN KEY (run_id, event_sequence) REFERENCES events(run_id, sequence)
);
CREATE UNIQUE INDEX IF NOT EXISTS records_current ON records(run_id, id) WHERE valid;
CREATE INDEX IF NOT EXISTS records_kind ON records(run_id, kind) WHERE valid;

CREATE TABLE IF NOT EXISTS edges (
    run_id text NOT NULL,
    source_id text NOT NULL,
    source_version integer NOT NULL,
    target_id text NOT NULL,
    target_version integer NOT NULL,
    relation text NOT NULL CHECK (relation IN (
        'supports', 'contradicts', 'derived_from', 'refines', 'depends_on',
        'satisfies', 'verifies', 'invalidates')),
    event_sequence bigint NOT NULL,
    PRIMARY KEY (run_id, source_id, source_version, target_id, target_version, relation),
    FOREIGN KEY (run_id, source_id, source_version) REFERENCES records(run_id, id, version),
    FOREIGN KEY (run_id, target_id, target_version) REFERENCES records(run_id, id, version),
    FOREIGN KEY (run_id, event_sequence) REFERENCES events(run_id, sequence)
);
CREATE INDEX IF NOT EXISTS edges_target ON edges(run_id, target_id, target_version);

-- Least-privileged runtime role. __RUNTIME_ROLE__ and __SCHEMA__ are replaced by the migrator
-- with validated identifiers; the statement is skipped when the role does not exist.
DO
$priv$
DECLARE
    role_name text := '__RUNTIME_ROLE__';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = role_name) THEN
        EXECUTE format('REVOKE ALL ON SCHEMA __SCHEMA__ FROM %I', role_name);
        EXECUTE format('GRANT USAGE ON SCHEMA __SCHEMA__ TO %I', role_name);
        EXECUTE format('GRANT INSERT, SELECT ON ALL TABLES IN SCHEMA __SCHEMA__ TO %I', role_name);
        EXECUTE format('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA __SCHEMA__ TO %I', role_name);
        EXECUTE format('GRANT UPDATE (revision, mode, lifecycle, form, confirmed, outcome, budget, workdir, updated_at) ON runs TO %I', role_name);
        EXECUTE format('GRANT UPDATE (status, attempts, batch_id, lease_until, result_event) ON jobs TO %I', role_name);
        EXECUTE format('GRANT UPDATE (valid) ON records TO %I', role_name);
        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA __SCHEMA__ GRANT INSERT, SELECT ON TABLES TO %I', role_name);
    END IF;
END
$priv$;
