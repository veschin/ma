"""Readiness: the runner alone computes the outcome, the obligation ledger and the gates."""
from __future__ import annotations

from .engine import budget_state, instance_id, plan
from .session import fresh


def _useful(run: dict, st: dict, current: dict) -> bool:
    if run["mode"] == "DEVELOPMENT":
        tests = [r for r in current.values() if r["kind"] == "verification" and r["payload"].get("state") == "PASS" and fresh(r)]
        return bool(tests) or bool(st["done"].get("problem-framing") and st["done"].get("constraint-preference-analysis"))
    return bool(st["done"].get("research-synthesis"))


def compute(conn, run: dict) -> dict:
    """Outcome, reasons, ledger and gate matrix for the state that exists right now."""
    base = {
        "mode": run["mode"], "grade": run["grade"], "lifecycle": run["lifecycle"], "revision": run["revision"],
        "contract_digest": ((run["confirmed"] or {}).get("form") or run["form"] or {}).get("digest"),
    }
    if run["outcome"]:
        return base | {
            "outcome": run["outcome"]["outcome"], "reasons": run["outcome"]["reasons"],
            "limitations": run["outcome"].get("limitations", []), "obligations": [], "activation": [], "gates": [],
        }
    if not run["confirmed"]:
        from .intake import intake_state

        return base | intake_state(conn, run)
    st = plan(conn, run, persist=False)
    budget = budget_state(conn, run)
    current, methods = st["current"], st["methods"]
    deferred = {r["payload"]["rule"] for r in current.values() if r["kind"] == "deferral"}
    obligations, stale = [], []
    for derived in st["inferred"]["obligations"]:
        mid = derived["method"]
        check = next(c for c in methods[mid]["checks"] if c["id"] == derived["check"])
        for subject in st["subjects"][mid] or ["missing-source"]:
            rec = current.get(instance_id(mid, subject)) if st["done"][mid] else None
            states = rec["payload"]["checks"] if rec else {}
            state = states.get(check["id"]) or {}
            value = state.get("state", "OPEN")
            if rec and check["id"] == "acceptance-executed":
                cited = [current.get(t["verification"]) for t in rec["payload"]["output"].get("tests", [])]
                if not cited or any(c is None or c["kind"] != "verification" or not fresh(c) for c in cited):
                    value, _ = "STALE", stale.append(instance_id(mid, subject))
            obligations.append({
                "method": mid, "subject": subject, "check": check["id"], "state": value,
                "rule": derived["rule"], "premises": derived["premises"], "validator": check["validator"],
                "problems": state.get("problems") or st["blockers"].get(instance_id(mid, subject), []),
                "rationale": state.get("rationale"),
            })
    selection = st["selection"]
    if selection["open"]:
        obligations.append({
            "method": "alternative-tradeoff-analysis", "subject": "run", "check": "required-choice",
            "state": "OPEN", "rule": "finite-frontier-v1", "premises": [selection["instance"]],
            "validator": "constraint-matrix-v1", "problems": [selection["reason"]], "rationale": None,
        })
    activation = [dict(row, deferred=row["rule"] in deferred) for row in st["inferred"]["matrix"]]
    pending = [row["method"] for row in activation if row["disposition"] == "PENDING_CHECK" and not row["deferred"]]
    gaps = sorted({
        q for rec in current.values() if rec["kind"] == "method_instance"
        for q in (rec["payload"].get("effects") or {}).get("material_gaps", [])
    })
    conflicts = sorted(r["id"] for r in current.values()
                       if r["kind"] == "conflict" and r["payload"].get("status") == "UNRESOLVED")
    judged = {r["payload"].get("subject") for r in current.values()
              if r["kind"] == "semantic_judgment" and r["payload"].get("role") == "claim_support"}
    unjudged = [r["id"] for r in current.values()
                if r["kind"] == "evidence" and r["payload"].get("role") == "claim"
                and r["payload"].get("material") and r["id"] not in judged]
    jev_intake = next((r for r in current.values() if r["kind"] == "semantic_judgment"
                       and r["payload"].get("role") == "intake_mode"), None)
    asking = conn.execute(
        "SELECT count(*) AS n FROM jobs WHERE run_id=%s AND kind='SESSION' "
        "AND inputs->>'operation_kind'='QUESTION' AND status IN ('QUEUED','LEASED')", (run["id"],)
    ).fetchone()["n"]
    exported = conn.execute(
        "SELECT 1 FROM events WHERE run_id=%s AND kind='EXPORTED' AND revision=%s LIMIT 1",
        (run["id"], run["revision"]),
    ).fetchone()
    limitations = []
    if run["grade"] == "PROTOTYPE":
        limitations.append("Catalogue approval is absent: the run is a PROTOTYPE and cannot be READY")
    for item in current.values():
        if item["kind"] != "source_search":
            continue
        search = item["payload"]
        if search["status"] == "ERROR":
            limitations.append(f"Search failed: {search['query']} ({search['error']})")
        elif search["status"] == "ZERO_RESULTS":
            limitations.append(f"Search returned no results: {search['query']}")
        elif (
            search["status"] == "DEFERRED"
            and search["prerequisite"] == "owner-permission"
        ):
            limitations.append(
                f"Not executed; requires separate owner permission: {search['query']}"
            )
    for rule in sorted(deferred):
        item = current.get(f"deferral/{rule}")
        if item:
            limitations.append(f"Deferred unknown applicability, {rule}: {item['payload']['reason']} "
                               f"(reopen when: {item['payload']['reopen_condition']})")
    have_jev_intake = jev_intake is not None and jev_intake["payload"].get("ok")
    if not have_jev_intake:
        limitations.append("Jev gave no usable mode classification at intake")
    if unjudged:
        limitations.append(f"{len(unjudged)} material claims have no semantic review by Jev")
    for conflict in conflicts:
        limitations.append(f"Unresolved conflict: {conflict}")
    if st["inferred"]["priority_cycles"]:
        limitations.append("Priority comparisons form a cycle: " + ", ".join(st["inferred"]["priority_cycles"]))
    open_items = [o for o in obligations if o["state"] != "SATISFIED"]
    useful = _useful(run, st, current)
    reasons = []
    if open_items:
        reasons.append(f"{len(open_items)} obligations are not satisfied: " + ", ".join(
            sorted({f"{o['method']}/{o['check']}" for o in open_items}))[:600])
    if pending:
        reasons.append("Unresolved material applicability: " + ", ".join(pending))
    if gaps:
        reasons.append("Material questions remain gaps: " + ", ".join(gaps))
    if st["failed"]:
        reasons.append("Methods that failed without an authorization to skip them: " + ", ".join(st["failed"]))
    if budget["exhausted"]:
        reasons.append("Budget exhausted: " + ", ".join(budget["exhausted"]))
    for key, why in st["blockers"].items():
        reasons.append(f"{key}: " + "; ".join(why))
    mechanical = not (open_items or pending or gaps or st["failed"] or conflicts or st["inferred"]["priority_cycles"])
    if mechanical and run["grade"] == "APPROVED" and have_jev_intake:
        outcome = "READY"
    elif mechanical:
        outcome = "PARTIAL"
        if run["grade"] != "APPROVED":
            reasons.append("Catalogue approval is absent (PROTOTYPE)")
        if not have_jev_intake:
            reasons.append("Required live intake judgment is absent")
    elif useful:
        outcome = "PARTIAL"
    elif asking:
        outcome = "WAITING_USER"
    else:
        outcome = "BLOCKED"
    stages = st["stage_closed"]

    def stage_gate(stage: str) -> str:
        """A stage with no active method in this mode is skipped, never vacuously passed."""
        if not any(methods[m]["stage"] == stage for m in st["active"]):
            return "SKIPPED"
        return "PASSED" if stages[stage] else "OPEN"

    def open_in(stage: str) -> list[str]:
        return [o["method"] for o in open_items if methods[o["method"]]["stage"] == stage]

    gates = [
        {"gate": "G0", "name": "Bootstrap", "state": "PASSED", "evidence": {"grade": run["grade"]}},
        {"gate": "G1", "name": "Intake", "state": "PASSED", "evidence": {"contract_digest": base["contract_digest"]}},
        {"gate": "G2", "name": "Compose", "state": "OPEN" if pending else "PASSED", "evidence": {"pending": pending}},
        {"gate": "G3", "name": "Acquire", "state": stage_gate("G3"), "evidence": {"open": open_in("G3")}},
        {"gate": "G4", "name": "Derive", "state": stage_gate("G4"), "evidence": {"open": open_in("G4")}},
        {"gate": "G5", "name": "Analyze", "state": "SKIPPED" if run["mode"] == "RESEARCH" else stage_gate("G5"),
         "evidence": {"open": open_in("G5")}},
        {"gate": "G6", "name": "Materialize", "state": "SKIPPED" if run["mode"] != "DEVELOPMENT"
         else "FAILED" if stale else "PASSED" if st["done"].get("implementation-validation") else "OPEN",
         "evidence": {"stale": stale}},
        {"gate": "G7", "name": "Verify", "state": "FAILED" if stale else "PASSED" if mechanical else "OPEN",
         "evidence": {"unsatisfied": len(open_items), "pending_applicability": pending}},
        {"gate": "G8", "name": "Deliver", "state": "PASSED" if exported and outcome in {"READY", "PARTIAL"} else "OPEN",
         "evidence": {"outcome": outcome}},
    ]
    return base | {
        "outcome": outcome, "mechanical": mechanical, "useful": useful, "reasons": reasons,
        "limitations": limitations, "obligations": obligations, "activation": activation,
        "order": st["inferred"]["order"], "gates": gates, "budget": budget,
        "jobs": {status: sum(1 for j in st["jobs"].values() if j["status"] == status)
                 for status in ("QUEUED", "LEASED", "ACCEPTED", "FAILED")},
        "material_gaps": gaps, "unjudged_claims": unjudged,
        "selection": selection,
    }


def verify(store, run_id: str, *, dry_run: bool = False) -> dict:
    """Recompute readiness from the state that exists now and record that it was computed."""
    from .state import advance, event

    with store.transaction(commit=not dry_run) as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        state = compute(conn, run)
        advance(conn, run)
        seq = event(conn, run, "VERIFY", {"outcome": state["outcome"], "reasons": state["reasons"]})
        if state["outcome"] == "READY":
            advance(conn, run, lifecycle="FINISHED", outcome={
                "outcome": "READY", "reasons": [], "limitations": state["limitations"], "gates": state["gates"]})
        return dict(state, code="VERIFIED", verification_event=seq, revision=run["revision"])
