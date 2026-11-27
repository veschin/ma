"""Session work: orders for the agent, typed results, artifacts and executed checks.

The session agent acts only on leased work orders. What it reports is validated and
stored as relayed; what the runner reads or executes itself is stored as observed.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from . import adapters, engine, yamlx
from .engine import MA, Rejected, now
from .store import Unavailable
from .state import advance, current_records, event, record

MAX_FILE = 64 * 1024 * 1024
MAX_SOURCE_BYTES = 256 * 1024
MAX_LINES = 5000
MAX_PER_SEARCH = 3
PROBE_TIMEOUT = 120
TEST_TIMEOUT = 300
BOUNDARY = "OMP_ASK_RELAY"
INSTRUCTION = {
    "SEARCH": "Run the web_search tool with exactly this query, then submit the result on stdin.",
    "READ": "Read this document with the read tool, then submit its text on stdin.",
    "INSPECT": "Record this local file through the runner so its text counts as observed.",
    "PROBE": "Run one read-only command through the runner; its output is recorded as observed.",
    "IMPLEMENT": "Create or modify only the authorized artifacts, then record every changed file through the runner.",
    "TEST": "Execute one command that checks the listed acceptance rows through the runner.",
    "QUESTION": "Ask the owner this question with the ask tool, then submit the answer on stdin.",
    "JUDGE": "Run this exact pipeline in the session shell; Jev is a command mounted there.",
}


def digest_now(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return None


def fresh(rec: dict) -> bool:
    body = rec["payload"]
    artifacts = body.get("artifacts")
    return body.get("state") == "PASS" and bool(artifacts) and all(
        a["sha256"] is not None and digest_now(a["path"]) == a["sha256"] for a in artifacts
    )


def covered_rows(current: dict) -> set[str]:
    latest = {}
    for rec in current.values():
        body = rec["payload"]
        if rec["kind"] != "verification" or body.get("role") != "executed_test":
            continue
        for row in body.get("criteria", ()):
            if row not in latest or latest[row]["event_sequence"] < rec["event_sequence"]:
                latest[row] = rec
    return {row for row, rec in latest.items() if fresh(rec)}


def uncovered_rows(run: dict, current: dict) -> list[str]:
    wanted = [row["id"] for row in run["confirmed"]["form"]["rows"] if row["id"][0] == "A"]
    done = covered_rows(current)
    return [row for row in wanted if row not in done]


def source_id(uri: str) -> str:
    return "source/" + sha256(uri.encode("utf-8")).hexdigest()[:16]


def tool_call() -> str | None:
    return os.environ.get("PI_TOOL_CALL_ID") or None


def judgment_tool(item: dict) -> dict:
    payload = item["payload"]
    excerpt = (payload.get("locator") or {}).get("excerpt", "")
    return {
        "purpose": "claim_support", "claim": item["id"], "claim_alias": payload.get("id"),
        "params": {
            "mode": "boolean",
            "question": "Does the quoted excerpt state or directly support the claim as worded?",
            "context": "A claim was extracted from one retrieved document. Judge only whether the excerpt "
                       "supports the wording and the scope of the claim. Claim: " + str(payload.get("text", ""))[:1200],
            "trueMeaning": "The excerpt states the claim or directly supports it within the scope the claim states.",
            "falseMeaning": "The excerpt does not state the claim, states something different, or supports it only outside the stated scope.",
            "evidence": [{"kind": "documentation", "quote": excerpt[:1500]}],
        },
    }


def resolve_in(workdir: str, value: str) -> tuple[Path, Path]:
    root = Path(workdir).resolve(strict=True)
    path = Path(value).resolve(strict=True) if os.path.isabs(value) else (root / value).resolve(strict=True)
    if not path.is_relative_to(root):
        raise Rejected("The path lies outside the confirmed working directory")
    return root, path


def implement_material(run: dict, current: dict) -> list[dict]:
    kinds = ("requirement", "decision", "invariant", "obligation", "scenario", "obstacle",
             "verification", "alternative", "tradeoff", "preference")
    return [engine.view(r) for r in sorted(current.values(), key=lambda r: r["id"])
            if r["kind"] in kinds and r["payload"].get("role") != "planned_search"][:80]


def order_of(run: dict, job: dict, current: dict | None = None) -> dict:
    tool = dict(job["inputs"].get("tool_input") or {})
    operation, target, batch = job["inputs"]["operation_kind"], run["id"], job["batch_id"]
    order = {
        "run_id": target, "job_id": job["id"], "batch_id": batch, "method_id": job["method_id"],
        "method_version": job["method_version"], "subject_id": job["subject_id"],
        "base_revision": run["revision"], "input_fingerprint": job["fingerprint"],
        "input_record_ids": job["inputs"]["input_record_ids"],
        "required_check_ids": job["inputs"].get("required_check_ids", []),
        "output_schema_id": job["inputs"].get("output_schema_id"),
        "operation": operation, "instruction": INSTRUCTION[operation], "tool_input": tool,
        "lease_until": job["lease_until"].isoformat() if job.get("lease_until") else None,
    }
    sink = f"{MA} submit {target} --job {job['id']} --batch {batch}"
    if operation == "JUDGE":
        order["command"] = f"{adapters.jev_command(tool['params'])} | {MA} jev {target} --job {job['id']} --batch {batch}"
    elif operation == "SEARCH":
        order.update(submit=sink, result_template={"result": {"kind": "search", "status": "FOUND|ZERO_RESULTS|ERROR", "error": None,
                                                              "sources": [{"title": "...", "url": "https://..."}]}})
    elif operation == "READ":
        order.update(submit=sink, result_template={"result": {"kind": "read", "url": tool.get("target", ""),
                                                              "title": "...", "text": "..."}},
                     observe=f"{MA} observe {target} --job {job['id']} --batch {batch} --path FILE")
    elif operation == "INSPECT":
        order.update(observe=f"{MA} observe {target} --job {job['id']} --batch {batch} --path FILE")
    elif operation == "PROBE":
        order.update(observe=f"{MA} observe {target} --job {job['id']} --batch {batch} --run -- COMMAND",
                     submit=sink, result_template={"result": {"kind": "probe", "action": "...", "output": "...", "exit": 0}})
    elif operation == "IMPLEMENT":
        order.update(observe=f"{MA} observe {target} --job {job['id']} --batch {batch} --artifact FILE [FILE ...]",
                     material=implement_material(run, current or {}))
    elif operation == "TEST":
        order.update(test=f"{MA} test {target} --job {job['id']} --batch {batch} "
                         f"--criteria {','.join(tool.get('criteria', []))} -- COMMAND",
                     material=implement_material(run, current or {}))
    elif operation == "QUESTION":
        answer = {"resolution": "...", "applicable": "yes|no", "authorize": "yes|no", "note": "..."}
        if tool.get("purpose") == "frontier_choice":
            answer = {"resolution": "option-N"}
        order.update(submit=sink, result_template={"result": {"kind": "answer", "answer": answer}})
    return order


def load_job(conn, run_id: str, job_id: str, batch_id: str | None) -> tuple[dict, dict]:
    run = conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
    if run is None:
        raise LookupError("Unknown run")
    job = conn.execute("SELECT * FROM jobs WHERE run_id=%s AND id=%s", (run_id, job_id)).fetchone()
    if job is None:
        raise Rejected("Unknown job for this run")
    job = dict(job)
    if (
        job["kind"] != "SESSION" or job["status"] != "LEASED" or job["lease_until"] <= now()
        or (batch_id and job["batch_id"] != batch_id)
    ):
        raise Rejected("The job is not leased in this batch; run `ma next` again")
    return dict(run), job


def finish(conn, run_id: str, job_id: str, status: str, seq: int) -> None:
    conn.execute(
        "UPDATE jobs SET status=%s, result_event=%s, batch_id=NULL, lease_until=NULL WHERE run_id=%s AND id=%s",
        (status, seq, run_id, job_id),
    )


def execute(command: list[str], workdir: str, timeout: int) -> dict:
    started = time.monotonic_ns()
    env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": workdir}
    try:
        done = subprocess.run(command, cwd=workdir, capture_output=True, text=True, timeout=timeout,
                              env=env, stdin=subprocess.DEVNULL, shell=False)
    except subprocess.TimeoutExpired:
        return {"exit": None, "timed_out": True, "error": None, "output": "", "elapsed_ns": time.monotonic_ns() - started}
    except OSError as exc:
        return {"exit": None, "timed_out": False, "error": str(exc)[:300], "output": "", "elapsed_ns": time.monotonic_ns() - started}
    output = (done.stdout or "") + (("\n[stderr]\n" + done.stderr) if done.stderr else "")
    return {"exit": done.returncode, "timed_out": False, "error": None, "output": output,
            "elapsed_ns": time.monotonic_ns() - started}


# --- typed results submitted by the session ---------------------------------------------

def prepare_search(run: dict, job: dict, result: dict, current: dict) -> dict:
    tool = job["inputs"].get("tool_input") or {}
    status = result.get("status")
    if status == "ERROR" and not (result.get("error") or "").strip():
        raise Rejected("An error status needs the provider's error text")
    if status != "FOUND" and result.get("sources"):
        raise Rejected("Only a found search carries sources")
    if status == "FOUND" and not result.get("sources"):
        raise Rejected("A found search needs at least one reported candidate")
    room = run["policy"]["max_source_retrievals"] - run["budget"].get("source_retrievals", 0)
    candidates, seen, queued = [], set(), 0
    for source in result.get("sources") or []:
        entry = {"title": source["title"][:300], "uri": source["url"]}
        try:
            entry["uri"] = adapters.source_uri(source["url"])
        except ValueError:
            entry.update(disposition="REJECTED", reason="Not a public web URL without credentials")
            candidates.append(entry)
            continue
        if entry["uri"] in seen:
            entry.update(disposition="DUPLICATE", reason="Listed twice in this search")
        else:
            seen.add(entry["uri"])
            existing = current.get(source_id(entry["uri"]))
            if existing is not None and existing["payload"].get("disposition") == "RETRIEVED":
                entry.update(disposition="DUPLICATE", source=existing["id"], reason="Already retrieved in this run")
            elif queued >= min(room, MAX_PER_SEARCH):
                entry.update(disposition="NOT_FETCHED", reason="Retrieval budget or per-search limit reached")
            else:
                queued += 1
                entry.update(disposition="CANDIDATE")
        candidates.append(entry)
    return {"kind": "search", "job_id": job["id"], "method_id": job["method_id"], "status": status,
            "error": result.get("error"), "search_record": tool.get("search_record"), "query": tool.get("query"),
            "question": tool.get("question"), "route": tool.get("route"), "candidates": candidates,
            "fetch": [c for c in candidates if c["disposition"] == "CANDIDATE"],
            "summary": {"status": status, "candidates": len(candidates)}}


def prepare_read(run: dict, job: dict, result: dict, current: dict) -> dict:
    uri = adapters.source_uri(result["url"])
    return {"kind": "read", "job_id": job["id"], "method_id": job["method_id"], "uri": uri, "title": result.get("title", ""),
            "text": result["text"], "search_record": (job["inputs"].get("tool_input") or {}).get("search_record"),
            "summary": {"uri": uri, "bytes": len(result["text"].encode("utf-8"))}}


def prepare_relay(run: dict, job: dict, result: dict, current: dict) -> dict:
    if not str(result.get("action", "")).strip():
        raise Rejected("An observed claim needs the action that produced it")
    return {"kind": "relay", "job_id": job["id"], "method_id": job["method_id"], "action": result["action"],
            "output": result.get("output", ""), "exit": result.get("exit"),
            "search_record": (job["inputs"].get("tool_input") or {}).get("search_record"),
            "summary": {"action": result["action"][:200], "exit": result.get("exit")}}


def frontier_choice(conn, run, job, label):
    from .engine import plan

    tool = job["inputs"]["tool_input"]
    selection = plan(conn, run, persist=False)["selection"]
    chosen = tool["choices"].get(label)
    if (
        not selection.get("open")
        or selection.get("instance") != tool["instance"]
        or chosen not in selection.get("options", ())
    ):
        raise Rejected("The answer is not a choice from the current feasible frontier")
    return chosen


def prepare_answer(run: dict, job: dict, result: dict, current: dict) -> dict:
    tool, answer = job["inputs"].get("tool_input") or {}, result.get("answer") or {}
    text = " ".join(str(v) for v in answer.values() if isinstance(v, (str, int, float)) and str(v).strip())
    if not text.strip():
        raise Rejected("The answer is empty")
    if tool.get("purpose") == "frontier_choice" and answer.get("resolution") not in tool["choices"]:
        raise Rejected("Choose one of the stated option labels")
    return {"kind": "answer", "job_id": job["id"], "method_id": job["method_id"], "question": tool.get("question"),
            "rule": tool.get("rule"), "method": tool.get("method"), "between": tool.get("between", []),
            "answer": answer, "summary": {"answer": text[:300]}}


def prepare_result(run: dict, job: dict, result: dict, current: dict) -> dict:
    operation, kind = job["inputs"]["operation_kind"], result["kind"]
    table = {("QUESTION", "answer"): prepare_answer, ("SEARCH", "search"): prepare_search,
             ("READ", "read"): prepare_read, ("PROBE", "probe"): prepare_relay}
    function = table.get((operation, kind))
    if function is None:
        raise Rejected(f"A {operation} order does not take a {kind} result")
    return function(run, job, result, current)


def _retrieve(target: dict) -> dict:
    started = time.monotonic_ns()
    try:
        outcome = adapters.omp_read(target["uri"])
    except (Unavailable, ValueError) as exc:
        outcome = {"ok": False, "uri": target["uri"], "error": str(exc), "tool": "omp read"}
    outcome.update(started_ns=started, ended_ns=time.monotonic_ns(), title=target.get("title"))
    return outcome


def fetch(targets: list[dict], workers: int) -> list[dict]:
    if not targets:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(targets)))) as pool:
        return list(pool.map(_retrieve, targets))


def source_payload(uri: str, tool: str, text: str, search: str | None) -> dict:
    lines = text.splitlines()
    return {"alias": None, "uri": uri, "tool": tool, "retrieved_at": now().isoformat(), "title": None,
            "content_sha256": sha256(text.encode("utf-8")).hexdigest(), "bytes": len(text.encode("utf-8")),
            "lines": lines[:MAX_LINES], "line_count": len(lines), "disposition": "RETRIEVED", "error": None,
            "search": search}


def commit_search(conn, run: dict, plan: dict, seq: int, current: dict) -> list[str]:
    search_id, tool = plan["search_record"], now().isoformat()
    executed = {"at": tool, "tool": "web_search", "boundary": BOUNDARY, "tool_call_id": tool_call()}
    if search_id and search_id in current:
        payload = dict(current[search_id]["payload"])
        payload.update(status=plan["status"], executed=executed, error=plan["error"])
    else:
        search_id = f"{plan['method_id']}/ad_hoc_search/{plan['job_id']}"
        payload = {"alias": None, "role": "ad_hoc_search", "status": plan["status"], "query": plan["query"],
                   "question": plan.get("question"), "route": "web-search", "rationale": "Requested during the run",
                   "error": plan["error"], "executed": executed}
    candidates = [{k: c.get(k) for k in ("title", "uri", "disposition", "source", "reason")} for c in plan["candidates"]]
    payload["sources"] = candidates
    digests = {
        rec["payload"]["content_sha256"]: rec["id"]
        for rec in current.values()
        if rec["kind"] == "source" and rec["payload"].get("disposition") == "RETRIEVED"
    }
    retrieved = []
    for got in plan.get("fetched", []):
        sid = source_id(got["uri"])
        entry = next(c for c in candidates if c["uri"] == got["uri"] and c["disposition"] == "CANDIDATE")
        entry["fetch_interval"] = {"started_ns": got["started_ns"], "ended_ns": got["ended_ns"]}
        if got.get("ok"):
            body = source_payload(got["uri"], got["tool"], got["text"], search_id)
            digest = body["content_sha256"]
            if digest in digests:
                entry.update(disposition="DUPLICATE", source=digests[digest], reason="Identical retrieved content")
                continue
            digests[digest] = sid
            body["title"] = got.get("title")
            entry.update(disposition="RETRIEVED", source=sid)
        else:
            body = source_payload(got["uri"], got.get("tool", "omp read"), "", search_id)
            body.update(disposition="ERROR", error=(got.get("error") or "Retrieval failed")[:300], line_count=0)
            entry.update(disposition="FETCH_ERROR", source=sid, reason=body["error"])
        body["fetch_interval"] = entry["fetch_interval"]
        retrieved.append((sid, body))
    version = record(conn, run, search_id, "source_search", "HYPOTHESIS", payload, seq, "RELAYED",
                     premises=[("contract", current["contract"]["version"])])
    for sid, body in retrieved:
        record(conn, run, sid, "source", "OBSERVED", body, seq, "OBSERVED", premises=[(search_id, version)])
    return [sid for sid, _ in retrieved]


def commit_read(conn, run: dict, plan: dict, seq: int, current: dict) -> list[str]:
    sid = source_id(plan["uri"])
    body = source_payload(plan["uri"], "session read", plan["text"], plan.get("search_record"))
    body["title"] = plan["title"][:300]
    body["note"] = "Relayed by the session; not retrieved by the runner"
    record(conn, run, sid, "source", "HYPOTHESIS", body, seq, "RELAYED")
    return [sid]


def commit_relay(conn, run: dict, plan: dict, seq: int, current: dict) -> list[str]:
    rid, alias = f"evidence/relay/{plan['job_id']}", "obs-" + plan["job_id"][4:14]
    body = {"alias": alias, "role": "observation", "id": alias, "kind": "OBSERVED", "action": plan["action"],
            "output": plan["output"][-4000:], "exit": plan["exit"], "material": False, "scope": "relayed by the session",
            "relayed": True, "boundary": BOUNDARY, "tool_call_id": tool_call()}
    record(conn, run, rid, "evidence", "HYPOTHESIS", body, seq, "RELAYED",
           premises=[("contract", current["contract"]["version"])], alias=alias)
    return [rid]


def commit_answer(conn, run: dict, plan: dict, seq: int, current: dict) -> list[str]:
    rid = f"answer/{plan['job_id']}"
    body = {"alias": None, "role": "owner_answer", "question": plan["question"], "answer": plan["answer"],
            "boundary": BOUNDARY, "attested": False, "tool_call_id": tool_call()}
    version = record(conn, run, rid, "decision", "USER_CONFIRMED", body, seq, "RELAYED",
                     premises=[("contract", current["contract"]["version"])])
    made = [rid]
    if plan.get("selected"):
        from .engine import SELECTION, record_selection

        record_selection(conn, run, seq, plan["instance"], plan["selected"], "OWNER", receipt=(rid, version))
        made.append(SELECTION)
    if plan.get("rule"):
        choice = str(plan["answer"].get("applicable", "")).strip().lower()
        value = {"yes": "TRUE", "true": "TRUE", "no": "FALSE", "false": "FALSE"}.get(choice)
        if value:
            record(conn, run, f"fact/{plan['rule']}", "applicability", "USER_CONFIRMED",
                   {"alias": None, "rule": plan["rule"], "value": value, "basis": "owner answer"}, seq, "DECLARED",
                   premises=[(rid, version)])
            conn.execute("UPDATE records SET valid=false WHERE run_id=%s AND id=%s", (run["id"], f"deferral/{plan['rule']}"))
    if plan.get("method") and str(plan["answer"].get("authorize", "")).strip().lower() in {"yes", "true"}:
        made.append(f"decision/limitation/{plan['method']}")
        record(conn, run, made[-1], "decision", "USER_CONFIRMED",
               {"alias": None, "role": "limitation_authorized", "method": plan["method"], "answer": plan["answer"],
                "boundary": BOUNDARY, "attested": False}, seq, "RELAYED", premises=[(rid, version)])
    return made


COMMITTERS = {"search": commit_search, "read": commit_read, "relay": commit_relay, "answer": commit_answer}


def submit(store, run_id: str, payload: dict, *, dry_run: bool = False) -> dict:
    """Validate typed session results against one leased batch; commit valid ones together."""
    yamlx.validate("submission", payload)
    prepared, problems, seen = [], [], set()
    with store.transaction(read_only=True) as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone())
        prior = conn.execute("SELECT kind FROM events WHERE run_id=%s AND submission_id=%s",
                             (run_id, payload["submission_id"])).fetchone()
        if prior:
            return {"code": "DUPLICATE_SUBMISSION", "duplicate": True, "original": prior["kind"]}
        if payload["base_revision"] != run["revision"]:
            raise Rejected("Submission base revision is stale")
        jobs = {row["id"]: dict(row) for row in conn.execute(
            "SELECT * FROM jobs WHERE run_id=%s AND batch_id=%s AND status='LEASED'", (run_id, payload["batch_id"])).fetchall()}
        if not jobs:
            raise Rejected("No leased job belongs to this batch")
        current = current_records(conn, run_id)
        for item in payload["results"]:
            job = jobs.get(item["job_id"])
            if job is None or job["fingerprint"] != item["input_fingerprint"] or job["id"] in seen:
                problems.append({"job_id": item["job_id"], "outcome": "REJECTED",
                                 "reason": "Stale lease, wrong batch or input fingerprint mismatch"})
                continue
            seen.add(job["id"])
            try:
                prepared.append(prepare_result(run, job, item["result"], current))
            except (Rejected, yamlx.Invalid, KeyError, TypeError, ValueError) as exc:
                problems.append({"job_id": job["id"], "outcome": "REJECTED", "reason": str(exc)[:400]})
    for plan in prepared:
        plan["fetched"] = [] if dry_run else fetch(plan.pop("fetch", []), run["policy"]["max_workers"])
    if dry_run:
        return {"code": "DRY_RUN", "mutated": False, "prepared": [{k: v for k, v in p.items() if k != "fetched"} for p in prepared],
                "rejected": problems}
    with store.transaction() as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        if payload["base_revision"] != run["revision"]:
            event(conn, run, "REJECTED", {"command": "submit", "submission_id": payload["submission_id"],
                                          "reason": "The run changed before the results could be applied"},
                  payload["submission_id"])
            return {"code": "STALE", "reason": "The run changed before the results could be applied", "rejected": problems}
        advance(conn, run)
        for plan in prepared:
            job = jobs[plan["job_id"]]
            tool = job["inputs"]["tool_input"]
            if tool.get("purpose") == "frontier_choice":
                plan["selected"] = frontier_choice(conn, run, job, plan["answer"]["resolution"])
                plan["instance"] = tool["instance"]
        current = current_records(conn, run_id)
        seq = event(conn, run, "SESSION_RESULT", {
            "submission_id": payload["submission_id"], "batch_id": payload["batch_id"],
            "results": [{"job_id": p["job_id"], "kind": p["kind"], "summary": p["summary"]} for p in prepared],
            "rejected": problems}, payload["submission_id"])
        created = {}
        for plan in prepared:
            created[plan["job_id"]] = COMMITTERS[plan["kind"]](conn, run, plan, seq, current)
            finish(conn, run_id, plan["job_id"], "ACCEPTED", seq)
        budget = dict(run["budget"])
        budget["source_retrievals"] = budget.get("source_retrievals", 0) + sum(len(p.get("fetched", [])) for p in prepared)
        budget["business_questions"] = budget.get("business_questions", 0) + sum(p["kind"] == "answer" for p in prepared)
        for problem in problems:
            event(conn, run, "RESULT_REJECTED", problem)
        advance(conn, run, budget=budget)
        return {"code": "MERGED", "batch_id": payload["batch_id"], "revision": run["revision"],
                "results": [{"job_id": p["job_id"], "outcome": "ACCEPTED", "summary": dict(p["summary"], created=created[p["job_id"]])}
                            for p in prepared],
                "rejected": problems}


# --- observations made by the runner itself --------------------------------------------

def observe(store, run_id: str, job_id: str, batch_id: str | None, *, path: str | None = None,
            lines: str | None = None, command: list[str] | None = None, artifacts: list[str] | None = None,
            dry_run: bool = False) -> dict:
    with store.transaction(read_only=True) as conn:
        run, job = load_job(conn, run_id, job_id, batch_id)
        operation, tool = job["inputs"]["operation_kind"], job["inputs"].get("tool_input") or {}
        current = current_records(conn, run_id)
        if artifacts is not None:
            if operation != "IMPLEMENT":
                raise Rejected("This order does not record artifacts")
            plan = {"kind": "artifact", "job_id": job_id, "items": [], "operation": "IMPLEMENT"}
            for value in artifacts:
                root, target = resolve_in(run["workdir"], value)
                if not target.is_file() or target.stat().st_size > MAX_FILE:
                    raise Rejected(f"Not a regular file within the size limit: {value}")
                plan["items"].append({"path": str(target), "relative": str(target.relative_to(root)),
                                      "sha256": digest_now(str(target)), "bytes": target.stat().st_size})
        elif command is not None:
            if operation not in {"PROBE", "INSPECT"}:
                raise Rejected("This order does not execute a command")
            plan = {"kind": "probe_run", "job_id": job_id, "operation": "PROBE", "command": command,
                    "search_record": tool.get("search_record")}
        elif path is not None:
            if operation not in {"INSPECT", "READ", "PROBE"}:
                raise Rejected("This order does not read a file")
            root, target = resolve_in(run["workdir"], path)
            data = target.read_bytes() if target.is_file() else b""
            if not data or len(data) > MAX_SOURCE_BYTES:
                raise Rejected("The file is empty or exceeds the retrieval limit")
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise Rejected("The file is not UTF-8 text") from exc
            body = text.splitlines()
            if lines:
                first, _, last = lines.partition("-")
                if not (first.isdigit() and int(first) >= 1) or (last and not last.isdigit()):
                    raise Rejected("Expected a line range such as 10-40")
                a, b = int(first), int(last or first)
                if b < a or b > len(body):
                    raise Rejected("The line range lies outside the file")
                body = body[a - 1 : b]
            sid = "source/local/" + sha256(str(target.relative_to(root)).encode("utf-8")).hexdigest()[:16]
            plan = {"kind": "local", "job_id": job_id, "operation": operation, "source_id": sid, "uri": str(target),
                    "title": str(target.relative_to(root)), "lines": body, "search_record": tool.get("search_record"),
                    "search_kind": "INSPECT" if operation == "INSPECT" else "READ"}
        else:
            raise Rejected("Nothing to observe: give --path, --run or --artifact")
        plan["workdir"] = run["workdir"]
        plan["base_revision"] = run["revision"]
    if plan["kind"] == "probe_run" and not dry_run:
        plan["execution"] = execute(command, run["workdir"], PROBE_TIMEOUT)
    if dry_run:
        return {"code": "DRY_RUN", "mutated": False, "plan": {k: v for k, v in plan.items() if k not in {"lines"}}}
    with store.transaction() as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        load_job(conn, run_id, job_id, job["batch_id"])
        if run["revision"] != plan["base_revision"]:
            raise Rejected("The observation lease's snapshot changed; inspect actual state before retrying")
        current = current_records(conn, run_id)
        advance(conn, run)
        seq = event(conn, run, "OBSERVATION", {"job_id": job_id, "kind": plan["kind"], "executor": "runner",
                                               "tool_call_id": tool_call()})
        contract_ref = [("contract", current["contract"]["version"])]
        budget = dict(run["budget"])
        if plan["kind"] == "artifact":
            for item in plan["items"]:
                rid = "artifact/" + sha256(item["relative"].encode("utf-8")).hexdigest()[:16]
                record(conn, run, rid, "artifact", "OBSERVED", dict(item, alias=None, role="artifact", job_id=job_id,
                                                                    recorded_at=now().isoformat()), seq, "OBSERVED",
                       premises=contract_ref)
                fact = current.get("fact/persistent-mutation")
                if run["mode"] != "DEVELOPMENT" and (fact is None or fact["payload"]["value"] != "FALSE"):
                    record(conn, run, "fact/persistent-mutation", "applicability", "DERIVED",
                           {"alias": None, "rule": "persistent-mutation", "value": "TRUE", "basis": "artifact recorded"},
                           seq, "DERIVED", premises=[(rid, current_records(conn, run_id)[rid]["version"])])
            finish(conn, run_id, job_id, "ACCEPTED", seq)
        elif plan["kind"] == "probe_run":
            done = plan["execution"]
            alias = "obs-" + job_id[4:14]
            record(conn, run, f"evidence/probe/{job_id}", "evidence", "OBSERVED", {
                "alias": alias, "role": "observation", "id": alias, "kind": "OBSERVED", "action": " ".join(plan["command"]),
                "command": plan["command"], "exit": done["exit"], "output": done["output"][-8000:], "timed_out": done["timed_out"],
                "error": done["error"], "material": False, "scope": "executed by the runner in the working directory",
                "elapsed_ns": done["elapsed_ns"]}, seq, "OBSERVED", premises=contract_ref, alias=alias)
            mark_search(conn, run, plan, current, seq, "observed by the runner")
            finish(conn, run_id, job_id, "ACCEPTED", seq)
        else:
            body = source_payload("file://" + plan["uri"], "local file", "\n".join(plan["lines"]), plan["search_record"])
            body.update(title=plan["title"], path=plan["uri"])
            record(conn, run, plan["source_id"], "source", "OBSERVED", body, seq, "OBSERVED", premises=contract_ref)
            mark_search(conn, run, plan, current, seq, "local file read by the runner")
            budget["source_retrievals"] = budget.get("source_retrievals", 0) + 1
            finish(conn, run_id, job_id, "ACCEPTED", seq)
        advance(conn, run, budget=budget)
        return {"code": "OBSERVED", "kind": plan["kind"], "job_id": job_id, "revision": run["revision"],
                **({"execution": {k: plan["execution"][k] for k in ("exit", "timed_out", "error", "elapsed_ns")}} if plan["kind"] == "probe_run" else {})}


def mark_search(conn, run: dict, plan: dict, current: dict, seq: int, note: str) -> None:
    search = plan.get("search_record")
    if not search or search not in current:
        return
    payload = dict(current[search]["payload"])
    payload.update(status="FOUND", executed={"at": now().isoformat(), "note": note},
                   sources=[{"source": plan.get("source_id") or f"evidence/probe/{plan['job_id']}", "disposition": note}])
    record(conn, run, search, "source_search", "OBSERVED", payload, seq, "OBSERVED",
           premises=[("contract", current["contract"]["version"])])


def run_test(store, run_id: str, job_id: str, batch_id: str | None, criteria: list[str], command: list[str], *,
             dry_run: bool = False) -> dict:
    """Execute one acceptance check in the confirmed working directory and record it."""
    with store.transaction(read_only=True) as conn:
        run, job = load_job(conn, run_id, job_id, batch_id)
        if job["inputs"]["operation_kind"] != "TEST":
            raise Rejected("This order does not execute acceptance checks")
        allowed = set(job["inputs"]["tool_input"]["criteria"])
        if not criteria or not set(criteria) <= allowed:
            raise Rejected("The check must name acceptance rows from this work order")
        before = {r["id"]: {"path": r["payload"]["path"], "sha256": r["payload"]["sha256"],
                            "version": r["version"]}
                  for r in current_records(conn, run_id).values() if r["kind"] == "artifact"}
        if not before or any(digest_now(a["path"]) != a["sha256"] for a in before.values()):
            raise Rejected("Record the actual artifact bytes before executing acceptance checks")
        base_revision = run["revision"]
    started = time.monotonic_ns()
    if dry_run:
        return {"code": "DRY_RUN", "mutated": False, "command": command, "criteria": criteria, "workdir": run["workdir"]}
    done = execute(command, run["workdir"], TEST_TIMEOUT)
    ended = time.monotonic_ns()
    changed = any(digest_now(item["path"]) != item["sha256"] for item in before.values())
    state = "INVALID" if changed or done["exit"] is None else "PASS" if done["exit"] == 0 else "FAIL"
    with store.transaction() as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        load_job(conn, run_id, job_id, job["batch_id"])
        if run["revision"] != base_revision:
            raise Rejected("The test lease's snapshot changed; the execution does not establish acceptance")
        current = current_records(conn, run_id)
        advance(conn, run)
        rid = "test/" + uuid4().hex[:12]
        seq = event(conn, run, "TEST_EXECUTED", {"job_id": job_id, "verification": rid, "state": state,
                                                 "criteria": criteria, "command": command, "exit": done["exit"]})
        record(conn, run, rid, "verification", "OBSERVED", {
            "alias": None, "role": "executed_test", "state": state, "command": command, "command_text": " ".join(command)[:2000],
            "criteria": criteria, "exit": done["exit"], "timed_out": done["timed_out"], "error": done["error"],
            "output_sha256": sha256(done["output"].encode("utf-8")).hexdigest(), "output_tail": done["output"][-3000:],
            "artifacts": list(before.values()),
            "interval": {"started_ns": started, "ended_ns": ended}, "job_id": job_id, "boundary": "OMP_BASH_TOOL"}, seq, "OBSERVED",
            premises=[("contract", current["contract"]["version"])] + [(k, v["version"]) for k, v in before.items()])
        if not uncovered_rows(run, current_records(conn, run_id)):
            finish(conn, run_id, job_id, "ACCEPTED", seq)
        return {"code": "TEST_EXECUTED", "verification": rid, "state": state, "exit": done["exit"], "criteria": criteria,
                "revision": run["revision"], "elapsed_ns": ended - started}


def judgment_job(conn, run_id, job_id, batch_id):
    from .engine import now

    job = conn.execute("SELECT * FROM jobs WHERE run_id=%s AND id=%s", (run_id, job_id)).fetchone()
    if (
        job is None or job["kind"] != "JEV" or job["status"] != "LEASED"
        or job["batch_id"] != batch_id or job["lease_until"] <= now()
    ):
        raise Rejected("The job is not a current leased judgment order in this batch")
    return job


def judge(store, run_id: str, job_id: str, batch_id: str | None, text: str, *, dry_run: bool = False) -> dict:
    """Store the raw output of the mounted ``jev_consult`` command for one leased order."""
    with store.transaction(read_only=True) as conn:
        run = conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
        if run is None:
            raise LookupError("Unknown run")
        job = judgment_job(conn, run_id, job_id, batch_id)
        tool = dict(job["inputs"]["tool_input"])
        params = tool["params"]
        parsed = adapters.parse_jev(text, mode=params["mode"],
                                    alternatives=[a["label"] for a in params.get("alternatives", [])] or None)
    if dry_run:
        return {"code": "DRY_RUN", "mutated": False, "parsed": {k: v for k, v in parsed.items() if k != "raw"}}
    with store.transaction() as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        judgment_job(conn, run_id, job_id, batch_id)
        selected = None
        if tool["purpose"] == "frontier_choice" and parsed["ok"]:
            selected = frontier_choice(conn, run, job, parsed["answer"])
        advance(conn, run)
        key = job["subject_id"].split(":")[-1]
        rid = f"jev/{tool['purpose']}/{key}"
        seq = event(conn, run, "JEV_RESULT", {"job_id": job_id, "record": rid, "purpose": tool["purpose"],
                                              "class": parsed["class"], "answer": parsed.get("answer")})
        version = record(
            conn, run, rid, "semantic_judgment", "HYPOTHESIS",
            dict(parsed, alias=None, role=tool["purpose"], subject=tool.get("claim") or key,
                 tool="jev_consult", tool_version=None, tool_call_id=tool_call(),
                 boundary="SESSION_PIPELINE", input=params),
            seq, "RELAYED", premises=[tuple(ref) for ref in job["inputs"].get("input_record_ids", ())],
        )
        if selected is not None:
            from .engine import record_selection

            record_selection(conn, run, seq, tool["instance"], selected, "JEV", receipt=(rid, version))
        budget = dict(run["budget"])
        budget["jev_orders"] = budget.get("jev_orders", 0) + 1
        advance(conn, run, budget=budget)
        if parsed["ok"] or (parsed["class"] == "inconclusive" and tool["purpose"] != "frontier_choice"):
            finish(conn, run_id, job_id, "ACCEPTED", seq)
        else:
            retry = job["attempts"] < run["policy"]["max_job_attempts"]
            event(conn, run, "JOB_ATTEMPT_FAILED", {"job_id": job_id, "attempt": job["attempts"],
                                                    "reason": "Jev output could not be used: " + str(parsed["class"])})
            finish(conn, run_id, job_id, "QUEUED" if retry else "FAILED", seq)
        return {"code": "JEV_RECORDED", "record": rid, "class": parsed["class"], "answer": parsed.get("answer"),
                "result_id": parsed.get("result_id"), "ok": parsed["ok"], "revision": run["revision"]}
