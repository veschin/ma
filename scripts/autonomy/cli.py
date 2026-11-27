"""Command line of the metacognitive-autonomy runner: JSON on stdout, diagnostics on stderr."""
from __future__ import annotations

import argparse
import json
import os
import sys
import psycopg
from uuid import uuid4

from . import export as exporting, gold, intake, scout, sources, yamlx
from .engine import Rejected, drive, now
from .readiness import compute, verify
from .session import judge, observe, order_of, run_test, submit
from .state import advance, current_records, event
from .store import SCHEMA, Store, Unavailable


def envelope(ok, code, run_id=None, revision=None, data=None) -> dict:
    return {"ok": ok, "code": code, "run_id": run_id, "revision": revision, "data": data}


def result(data: dict, run_id: str | None) -> dict:
    data = dict(data)
    ok, code, revision = data.pop("ok", True), data.pop("code"), data.pop("revision", None)
    return envelope(ok, code, run_id or data.get("run_id"), revision, data)


def stdin_text() -> str:
    try:
        return "" if sys.stdin.isatty() else sys.stdin.read()
    except (OSError, ValueError):
        return ""


def stdin_json(required: bool = True):
    text = stdin_text().strip()
    if not text:
        if required:
            raise Rejected("Expected a JSON payload on stdin")
        return None
    return yamlx.load(text)


def build() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ma", description="Metacognitive Autonomy runner")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("scout")
    p = sub.add_parser("init")
    p.add_argument("--prototype", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--from-run", metavar="RUN", help="Prepare an unconfirmed copy of RUN's frozen form"
    )
    for name in ("intake", "form", "revise", "confirm", "next", "status", "verify", "export", "resume"):
        p = sub.add_parser(name)
        p.add_argument("run_id")
        if name in {"intake", "revise", "confirm", "next", "verify"}:
            p.add_argument("--dry-run", action="store_true")
    sub.choices["export"].add_argument("--out")
    sub.choices["resume"].add_argument("--reason", default="Resumed by the owner")
    p = sub.add_parser("submit")
    p.add_argument("run_id")
    p.add_argument("--job")
    p.add_argument("--batch")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("observe")
    p.add_argument("run_id")
    p.add_argument("--job", required=True)
    p.add_argument("--batch")
    p.add_argument("--path")
    p.add_argument("--lines")
    p.add_argument("--run", action="store_true")
    p.add_argument("--artifact", nargs="+")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("test")
    p.add_argument("run_id")
    p.add_argument("--job", required=True)
    p.add_argument("--batch")
    p.add_argument("--criteria", required=True)
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("jev")
    p.add_argument("run_id")
    p.add_argument("--job", required=True)
    p.add_argument("--batch")
    p = sub.add_parser("order")
    p.add_argument("run_id")
    p.add_argument("--job", required=True)
    p.add_argument("--shell", action="store_true")
    p = sub.add_parser("catalogue")
    p.add_argument("action", choices=["show", "approve", "templates", "check-sources"])
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("migrate")
    p.add_argument("--dry-run", action="store_true")
    return parser


def _command(parts: list[str]) -> list[str]:
    if not parts:
        raise Rejected("Expected a command after --")
    return parts


def _run(conn, run_id: str) -> dict:
    row = conn.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
    if row is None:
        raise LookupError("Unknown run")
    return dict(row)


def resume(store, run_id: str, reason: str) -> dict:
    with store.transaction() as conn:
        run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
        if run is None:
            raise LookupError("Unknown run")
        if not run["confirmed"]:
            raise Rejected("Nothing to resume before a contract is confirmed")
        conn.execute(
            "UPDATE jobs SET status='INVALIDATED', batch_id=NULL, lease_until=NULL "
            "WHERE run_id=%s AND kind='SESSION' AND subject_id LIKE 'failed:%%' "
            "AND status IN ('QUEUED','LEASED')",
            (run_id,),
        )
        conn.execute(
            "UPDATE jobs SET status='QUEUED', attempts=0, batch_id=NULL, lease_until=NULL "
            "WHERE run_id=%s AND status IN ('FAILED','QUEUED','LEASED') "
            "AND kind IN ('MODEL','SESSION','JEV') AND (status='FAILED' OR attempts >= %s)",
            (run_id, run["policy"]["max_job_attempts"]))
        advance(conn, run, lifecycle="RUNNING", outcome=None,
                budget=dict(run["budget"], window_started_at=now().isoformat()))
        event(conn, run, "RESUMED", {"reason": reason})
        return {"code": "RESUMED", "revision": run["revision"]}


def catalogue(args) -> dict:
    if args.action == "templates":
        return envelope(True, "DRY_RUN" if args.dry_run else "TEMPLATES",
                        data={"written": [] if args.dry_run else gold.write_templates()})
    loaded = gold.load()
    if args.action == "show":
        return envelope(True, "CATALOGUE", data={
            **{k: loaded[k] for k in ("id", "version", "status", "content_hash", "approved", "approval", "methods")},
            "sources": loaded["manifest"]["sources"], "composition_basis": loaded["manifest"]["composition_basis"],
            "applicability": loaded["manifest"]["applicability"], "policy": loaded["pipeline"]["policy"]})
    if args.action == "check-sources":
        return envelope(True, "SOURCES_CHECKED", data=sources.check(loaded))
    payload = stdin_json()
    required = {"approved_by", "reviewer", "evidence", "event_ref", "catalogue_hash"}
    if not isinstance(payload, dict) or set(payload) != required or not all(payload[k] for k in required):
        raise Rejected("Expected approved_by, reviewer, evidence, event_ref and catalogue_hash on stdin")
    return envelope(True, "DRY_RUN" if args.dry_run else "APPROVED", data=gold.approve(loaded, payload, dry_run=args.dry_run))


def dispatch(args) -> dict | None:
    store = Store(schema=os.environ.get("METACOGNITIVE_SCHEMA", SCHEMA))
    command, run_id = args.command, getattr(args, "run_id", None)
    if command == "scout":
        return envelope(True, "SCOUT", data=scout.capabilities())
    if command == "migrate":
        report = store.migrate(dry_run=args.dry_run)
        return envelope(True, "DRY_RUN" if args.dry_run else "MIGRATED", data=report)
    if command == "catalogue":
        return catalogue(args)
    if command == "init":
        payload = stdin_json() if args.from_run is None else None
        return result(
            intake.init(
                store,
                payload,
                prototype=args.prototype,
                dry_run=args.dry_run,
                from_run=args.from_run,
            ),
            None,
        )
    if run_id is None:
        raise Rejected("This command requires a run ID")
    with store.transaction(read_only=True) as conn:
        pinned = _run(conn, run_id)
        if pinned["catalogue"]["content_hash"] != gold.load()["content_hash"]:
            data = {
                "outcome": "PARTIAL", "mechanical": False, "historical": True,
                "reasons": ["The pinned runtime differs from the installed package; this run was not reverified"],
                "limitations": ["Restore its exact runtime to continue or start a new run"],
                "obligations": [], "activation": [], "gates": [],
            }
            if command == "status":
                return envelope(True, "HISTORICAL", run_id, pinned["revision"], data)
            if command == "export":
                markdown = exporting.render(pinned, current_records(conn, run_id), data)
                path = exporting.write_markdown(args.out, markdown) if args.out else None
                return envelope(True, "HISTORICAL", run_id, pinned["revision"],
                                dict(data, markdown=markdown, path=path))
            return envelope(False, "CATALOGUE_MISMATCH", run_id, pinned["revision"], data)
    if command == "order":
        with store.transaction(read_only=True) as conn:
            job = conn.execute("SELECT * FROM jobs WHERE run_id=%s AND id=%s", (run_id, args.job)).fetchone()
            run = _run(conn, run_id)
            if job is None:
                raise LookupError("Unknown job")
            order = order_of(run, dict(job))
        if args.shell:
            print(order.get("command") or order.get("submit") or order.get("observe") or order.get("test") or "")
            return None
        return envelope(True, "ORDER", run_id, run["revision"], order)
    if command == "status":
        with store.transaction(read_only=True) as conn:
            run = _run(conn, run_id)
            return envelope(True, "STATUS", run_id, run["revision"], compute(conn, run))
    if command == "verify":
        return result(verify(store, run_id, dry_run=args.dry_run), run_id)
    if command == "export":
        return result(exporting.export(store, run_id, out=args.out), run_id)
    if command == "resume":
        return result(resume(store, run_id, args.reason), run_id)
    if command == "form":
        return result(intake.form(store, run_id), run_id)
    if command == "revise":
        return result(intake.revise(store, run_id, stdin_text(), dry_run=args.dry_run), run_id)
    if command == "confirm":
        return result(intake.confirm(store, run_id, stdin_json(), dry_run=args.dry_run), run_id)
    if command == "intake":
        payload = stdin_json(required=False)
        data = intake.answer(store, run_id, payload, dry_run=args.dry_run) if payload is not None else intake.propose(store, run_id)
        return result(data, run_id)
    if command == "next":
        return result(drive(store, run_id, dry_run=args.dry_run), run_id)
    if command == "submit":
        body = stdin_json()
        if args.job:
            with store.transaction(read_only=True) as conn:
                job = conn.execute("SELECT fingerprint, batch_id FROM jobs WHERE run_id=%s AND id=%s", (run_id, args.job)).fetchone()
                run = _run(conn, run_id)
                if job is None:
                    raise LookupError("Unknown job")
                if not isinstance(body, dict) or "result" not in body:
                    raise Rejected('Expected {"result": {...}} on stdin')
                body = {"submission_id": uuid4().hex, "base_revision": run["revision"],
                        "batch_id": args.batch or job["batch_id"],
                        "results": [{"job_id": args.job, "input_fingerprint": job["fingerprint"], "result": body["result"]}]}
        elif args.batch and isinstance(body, dict):
            body = dict(body, batch_id=args.batch)
        return result(submit(store, run_id, body, dry_run=args.dry_run), run_id)
    if command == "observe":
        return result(observe(store, run_id, args.job, args.batch, path=args.path, lines=args.lines,
                              command=_command(args.exec_args) if args.run else None, artifacts=args.artifact,
                              dry_run=args.dry_run), run_id)
    if command == "test":
        return result(run_test(store, run_id, args.job, args.batch, args.criteria.split(","), _command(args.exec_args),
                               dry_run=args.dry_run), run_id)
    if command == "jev":
        return result(judge(store, run_id, args.job, args.batch, stdin_text()), run_id)
    raise Rejected(f"Unknown command: {command}")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    exec_args = []
    if argv and argv[0] in {"observe", "test"} and "--" in argv:
        delimiter = argv.index("--")
        argv, exec_args = argv[:delimiter], argv[delimiter + 1:]
    args = build().parse_args(argv)
    args.exec_args = exec_args
    try:
        reply = dispatch(args)
    except LookupError as exc:
        reply = envelope(False, "UNKNOWN_RUN", getattr(args, "run_id", None), None, {"reason": str(exc)})
    except Unavailable as exc:
        reply = envelope(False, "CAPABILITY_UNAVAILABLE", getattr(args, "run_id", None), None, {"reason": str(exc)})
    except psycopg.Error as exc:
        reply = envelope(False, "POSTGRESQL_ERROR", getattr(args, "run_id", None), None,
                         {"reason": str(exc).splitlines()[0][:300]})
    except ValueError as exc:
        reason = str(exc)
        if (
            getattr(args, "run_id", None)
            and not getattr(args, "dry_run", False)
            and args.command not in {"status", "verify", "order"}
        ):
            try:
                with Store(schema=os.environ.get("METACOGNITIVE_SCHEMA", SCHEMA)).transaction() as conn:
                    run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (args.run_id,)).fetchone())
                    advance(conn, run)
                    event(conn, run, "REJECTED", {"command": args.command, "reason": reason[:600]})
            except Exception:  # the rejection event is diagnostic; the envelope below is the contract
                pass
        reply = envelope(False, "REJECTED", getattr(args, "run_id", None), None, {"reason": reason})
    if reply is None:
        return 0
    print(json.dumps(reply, ensure_ascii=False, default=str))
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
