"""State helpers over PostgreSQL: append-only events, versioned records, edges, leases."""
from __future__ import annotations

from .store import jsonb

RELATIONS = (
    "supports", "contradicts", "derived_from", "refines", "depends_on",
    "satisfies", "verifies", "invalidates",
)


def event(conn, run: dict, kind: str, payload: dict, submission: str | None = None) -> int:
    row = conn.execute(
        "INSERT INTO events(run_id, revision, kind, payload, submission_id) "
        "VALUES (%s,%s,%s,%s,%s) RETURNING sequence",
        (run["id"], run["revision"], kind, jsonb(payload), submission),
    ).fetchone()
    return row["sequence"]


def advance(conn, run: dict, **changes) -> int:
    from psycopg import sql

    allowed = {"mode", "lifecycle", "form", "confirmed", "outcome", "budget", "workdir"}
    if not set(changes) <= allowed:
        raise ValueError("Attempted to change a column the runtime role cannot write")
    run.update(changes)
    run["revision"] += 1
    pairs = [sql.SQL("{} = %s").format(sql.Identifier(key)) for key in changes]
    values = [jsonb(value) if isinstance(value, dict) else value for value in changes.values()]
    tail = sql.SQL(", ").join(pairs) if pairs else sql.SQL("")
    setting = (sql.SQL(", ") + tail) if pairs else sql.SQL("")
    conn.execute(
        sql.SQL("UPDATE runs SET revision = %s, updated_at = clock_timestamp(){} WHERE id = %s").format(setting),
        (run["revision"], *values, run["id"]),
    )
    return run["revision"]


def count_budget(conn, run: dict, key: str, amount: float = 1, **absolute) -> None:
    budget = dict(run["budget"])
    budget[key] = round(budget.get(key, 0) + amount, 6)
    for name, value in absolute.items():
        budget[name] = value
    advance(conn, run, budget=budget)


def record(
    conn, run: dict, key: str, kind: str, origin: str, payload: dict, seq: int,
    verification: str, *, scope: str | None = None, premises=(), alias: str | None = None,
) -> int:
    """Append a new version; a current version of the same ID is superseded, never edited."""
    if alias is not None:
        payload = dict(payload, alias=alias)
    row = conn.execute(
        "SELECT version FROM records WHERE run_id=%s AND id=%s AND valid FOR UPDATE",
        (run["id"], key),
    ).fetchone()
    previous = row["version"] if row else 0
    if row:
        invalidate_dependents(conn, run, key, previous)
    version = conn.execute(
        "SELECT coalesce(max(version), 0) + 1 AS v FROM records WHERE run_id=%s AND id=%s",
        (run["id"], key),
    ).fetchone()["v"]
    conn.execute(
        "INSERT INTO records(run_id,id,version,kind,origin,scope,payload,verification,event_sequence) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (run["id"], key, version, kind, origin, scope or key, jsonb(payload), verification, seq),
    )
    for premise, premise_version in premises:
        conn.execute(
            "INSERT INTO edges VALUES (%s,%s,%s,%s,%s,'derived_from',%s) ON CONFLICT DO NOTHING",
            (run["id"], key, version, premise, premise_version, seq),
        )
    return version


def invalidate_dependents(conn, run: dict, key: str, version: int) -> list[dict]:
    """Invalidate everything derived from a record version, transitively; keep history."""
    affected = conn.execute(
        """
        WITH RECURSIVE affected(id, version) AS (
            VALUES (%s::text, %s::integer)
            UNION
            SELECT e.source_id, e.source_version
            FROM edges AS e JOIN affected AS a
              ON (e.target_id, e.target_version) = (a.id, a.version)
            WHERE e.run_id = %s AND e.relation IN ('derived_from','depends_on','refines','verifies')
        )
        UPDATE records AS r SET valid = false
        FROM affected AS a
        WHERE r.run_id = %s AND r.valid AND (r.id, r.version) = (a.id, a.version)
        RETURNING r.id, r.version
        """,
        (key, version, run["id"], run["id"]),
    ).fetchall()
    if not affected:
        return []
    conn.execute(
        """
        UPDATE jobs AS j SET status='INVALIDATED', batch_id=NULL, lease_until=NULL
        WHERE run_id=%s AND status <> 'INVALIDATED'
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(%s) AS premise(ref)
            WHERE j.inputs->'input_record_ids' @> jsonb_build_array(premise.ref)
          )
        """,
        (run["id"], jsonb([[r["id"], r["version"]] for r in affected])),
    )
    return [dict(r) for r in affected]


def current_records(conn, run_id: str) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT id, version, kind, origin, scope, payload, verification, event_sequence FROM records "
        "WHERE run_id=%s AND valid ORDER BY id",
        (run_id,),
    ).fetchall()
    return {row["id"]: dict(row) for row in rows}


def lock_run(conn, run_id: str, *, write: bool) -> dict | None:
    row = conn.execute(
        "SELECT * FROM runs WHERE id = %s" + (" FOR UPDATE" if write else ""), (run_id,)
    ).fetchone()
    return dict(row) if row else None


def rounds(conn, run_id: str) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM events WHERE run_id=%s AND kind='LEASED'", (run_id,)
    ).fetchone()["n"]


def prior_submission(conn, run_id: str, submission_id: str | None):
    if not submission_id:
        return None
    return conn.execute(
        "SELECT kind, payload FROM events WHERE run_id=%s AND submission_id=%s",
        (run_id, submission_id),
    ).fetchone()


def add_edge(conn, run: dict, source: tuple, target: tuple, relation: str, seq: int) -> None:
    if relation not in RELATIONS:
        raise ValueError("Unknown edge relation")
    conn.execute(
        "INSERT INTO edges VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        (run["id"], source[0], source[1], target[0], target[1], relation, seq),
    )
