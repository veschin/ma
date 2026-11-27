"""Export: render the state the runner accepted. The outcome is computed here, never quoted."""
from __future__ import annotations

import json
import os
import tempfile
from hashlib import sha256

from .readiness import compute
from .state import advance, current_records, event


def _cell(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str).replace("|", "\\|")[:200]


def render(run: dict, current: dict, state: dict) -> str:
    form = run["confirmed"]["form"] if run["confirmed"] else (run["form"] or {})
    out = [f"# {state.get('mode') or 'Task'} - {state['outcome']}", ""]
    out.append(f"Run `{run['id']}`, revision {run['revision']}, grade {run['grade']}.")
    out.append(f"Catalogue revision `{run['catalogue']['content_hash'][:16]}`."
               + (f" Contract digest `{state['contract_digest'][:16]}`." if state.get("contract_digest") else ""))
    out += ["", "## Status", "", f"- Outcome: **{state['outcome']}**"
            + (" (every applicable check satisfied)" if state.get("mechanical") else "")]
    out += [f"- {reason}" for reason in state["reasons"]] or ["- No open reason."]
    out += ["", "## Limitations", ""] + ([f"- {item}" for item in state["limitations"]] or ["- None recorded."])
    if state.get("budget"):
        spent = state["budget"]["spent"]
        out.append(f"- Spent: {spent['rounds']} rounds, {spent['model_calls']} model calls, "
                   f"{spent['model_cost_usd']} USD, {spent['source_retrievals']} retrievals, {spent['jev_orders']} Jev orders.")
    if state.get("gates"):
        out += ["", "## Gates", "", "| Gate | Name | State | Evidence |", "|---|---|---|---|"]
        out += [f"| {g['gate']} | {g['name']} | {g['state']} | {_cell(g['evidence'])} |" for g in state["gates"]]
    if state.get("activation"):
        out += ["", "## Activation matrix", "", "| Method | Disposition | Rule | Premises |", "|---|---|---|---|"]
        out += [f"| {m['method']} | {m['disposition']}{' (deferred unknown)' if m.get('deferred') else ''} | {m['rule']} | "
                f"{', '.join(p.split('/')[-1] for p in m['premises'])} |" for m in state["activation"]]
    if state.get("obligations"):
        out += ["", "## Obligations", "", "| Method | Check | State | Open problems |", "|---|---|---|---|"]
        out += [f"| {o['method']} | {o['check']} | {o['state']} | {'; '.join(str(p['code'] if isinstance(p, dict) else p) for p in o['problems'])[:160]} |"
                for o in state["obligations"]]
    if form.get("markdown"):
        out += ["", "## Contract", "", form["markdown"].rstrip()]
    instances = sorted((r for r in current.values() if r["kind"] == "method_instance" and r["payload"].get("complete")),
                       key=lambda r: r["id"])
    for rec in instances:
        payload = rec["payload"]
        subject = "" if payload["subject"] == "run" else f" · {payload['subject']}"
        out += ["", f"## {payload['method_id']}{subject}", ""]
        out += [f"- `{check}`: {c['state']} ({c['validator']}) - {c['rationale']}" for check, c in payload["checks"].items()]
        effects = payload.get("effects", {})
        if "frontier" in effects:
            out += [f"- Solver feasibility: {_cell(effects['verdicts'])}",
                    f"- Undominated feasible alternatives: {_cell(effects['frontier'])}"]
            selection = state.get("selection", {})
            if selection.get("selected"):
                out.append(f"- Accepted option: {selection['selected']} ({selection['basis']})")
            elif selection.get("open"):
                out.append(f"- Choice remains open: {selection['reason']}")
        body = {k: v for k, v in payload["output"].items() if v not in ([], {}, None)}
        text = json.dumps(body, ensure_ascii=False, indent=1, default=str)
        out += ["", "```json", (text if len(text) <= 9000 else text[:9000] + "\n... (truncated)"), "```"]
    claims = sorted((r for r in current.values() if r["kind"] == "evidence" and r["payload"].get("role") == "claim"),
                    key=lambda r: r["id"])
    if claims:
        out += ["", "## Evidence", "", "| Claim | Verification | Source | Scope |", "|---|---|---|---|"]
        for claim in claims:
            body = claim["payload"]
            source = current.get(body.get("source") or "")
            out.append(f"| {body.get('id')}: {body['text']} | {claim['verification']} | "
                       f"{(source or {}).get('payload', {}).get('uri', body.get('source'))} | {body.get('scope', '')} |")
    judgments = sorted((r for r in current.values() if r["kind"] == "semantic_judgment" and r["payload"].get("role") == "claim_support"),
                       key=lambda r: r["id"])
    if judgments:
        out += ["", "## Semantic review of claims (Jev, relayed)", ""]
        out += [f"- `{j['payload'].get('subject')}`: {j['payload'].get('answer') or j['payload'].get('class')}"
                f" (probability of yes {j['payload'].get('probability_of_yes')})" for j in judgments]
    tests = sorted((r for r in current.values() if r["kind"] == "verification" and r["payload"].get("role") == "executed_test"),
                   key=lambda r: r["payload"]["interval"]["started_ns"])
    if tests:
        out += ["", "## Executed checks", "", "| Check | Covers | Exit | State | Fresh now |", "|---|---|---|---|---|"]
        from .session import fresh

        out += [f"| `{t['id']}` {t['payload']['command_text'][:90]} | {', '.join(t['payload']['criteria'])} | "
                f"{t['payload']['exit']} | {t['payload']['state']} | {'yes' if fresh(t) else 'no'} |" for t in tests]
    return "\n".join(out) + "\n"


def write_markdown(out: str, markdown: str) -> str:
    handle, name = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(out)), prefix=".export-", suffix=".md")
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write(markdown)
    os.replace(name, out)
    return os.path.abspath(out)


def export(store, run_id: str, *, out: str | None = None, dry_run: bool = False) -> dict:
    with store.transaction(commit=not dry_run) as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        state = compute(conn, run)
        markdown = render(run, current_records(conn, run_id), state)
        advance(conn, run)
        event(conn, run, "EXPORTED", {"outcome": state["outcome"], "sha256": sha256(markdown.encode("utf-8")).hexdigest()})
        for gate in state["gates"]:
            if gate["gate"] == "G8" and state["outcome"] in {"READY", "PARTIAL"}:
                gate["state"] = "PASSED"
        revision = run["revision"]
    written = write_markdown(out, markdown) if out and not dry_run else None
    return {"code": "EXPORTED", "outcome": state["outcome"], "revision": revision, "markdown": markdown,
            "path": written, "dry_run": dry_run, "reasons": state["reasons"], "limitations": state["limitations"],
            "gates": state["gates"]}
