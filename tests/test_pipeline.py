"""Replay observed ChatGPT and Jev responses against a disposable PostgreSQL schema."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from threading import Barrier
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from autonomy import adapters, cli, contract, engine, gold, intake, session, validators  # noqa: E402
from autonomy.calc import calculate, normalize  # noqa: E402
from autonomy.state import advance, current_records, event, record  # noqa: E402
from autonomy.store import Store  # noqa: E402


@unittest.skipUnless(
    os.environ.get("METACOGNITIVE_ADMIN_DSN") and os.environ.get("METACOGNITIVE_DSN"),
    "requires the isolated PostgreSQL fixture credentials",
)
class PipelineReplay(unittest.TestCase):
    def test_intake_recovers_from_multiline_explicit_row(self):
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        request = "Show Start.\nShow Stop."
        proposal = {
            "mode": "DEVELOPMENT",
            "mode_reason": "The owner requested two buttons.",
            "rows": [{"prefix": "R", "origin": "EXPLICIT", "text": request}],
            "questions": [],
            "exclusions": [],
            "applicability": [],
        }

        def reply(_system, payload, **_kwargs):
            context = json.loads(payload)
            self.assertEqual(context["request"], request)
            if context["feedback_from_previous_attempt"]:
                proposal["rows"] = [
                    {"prefix": "R", "origin": "EXPLICIT", "text": line}
                    for line in request.splitlines()
                ]
            return {"ok": True, "text": json.dumps(proposal)}

        with patch.object(adapters, "chatgpt", side_effect=reply):
            result = intake.init(
                store, {"request": request}, prototype=True, dry_run=False
            )
        self.assertEqual(result["code"], "INTAKE_ORDER")
        form = intake.form(store, result["run_id"])
        self.assertEqual(form["code"], "FORM")
        _, _, rows = contract.parse(form["markdown"])
        self.assertEqual(
            [row["text"] for row in rows if row["origin"] == "EXPLICIT"],
            request.splitlines(),
        )

    def test_local_analysis_survives_model_failure_and_resumes(self):
        capture = json.loads(
            Path(__file__).with_name("replay-analysis.json").read_text()
        )
        protocol = capture["methods"]["instance/research-protocol"]
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        calls = [
            {"ok": True, "text": json.dumps(capture["proposal"])},
            {
                "ok": True,
                "text": json.dumps(
                    {"output": protocol, "checks": capture["protocol_checks"]}
                ),
            },
            *[{"ok": False, "error": "fixture: model unavailable"}] * 3,
        ]
        with (
            tempfile.TemporaryDirectory() as workdir,
            chdir(workdir),
            patch.dict(os.environ, {"METACOGNITIVE_SCHEMA": store.schema}),
            patch.object(adapters, "chatgpt", side_effect=calls),
        ):
            Path("measurements.txt").write_text(
                "Policy A requires 70 GB. Policy B requires 30 GB. Capacity is 50 GB.\n",
                encoding="utf-8",
            )
            run = intake.init(
                store, {"request": capture["request"]}, prototype=True, dry_run=False
            )["run_id"]
            with store.transaction(read_only=True) as conn:
                job = conn.execute(
                    "SELECT id,batch_id FROM jobs WHERE run_id=%s AND subject_id='intake_mode'",
                    (run,),
                ).fetchone()
            assert job is not None
            verdict = session.judge(
                store, run, job["id"], job["batch_id"], capture["jev"]
            )
            self.assertEqual(verdict["answer"], "DEVELOPMENT")
            form = intake.form(store, run)
            self.assertEqual(form["mode_candidates"], ["ANALYSIS", "DEVELOPMENT"])
            changed = intake.answer(
                store,
                run,
                {
                    "base_revision": form["revision"],
                    "answer": {
                        "confirm": "yes",
                        "digest": form["digest"],
                        "mode": "ANALYSIS",
                        "G1": "Compare the two policies using measurements.txt and recommend the policy that fits both constraints.",
                    },
                },
                dry_run=False,
            )
            self.assertEqual(changed["code"], "FORM_REVISED")
            unbound = {"confirm": "yes"}
            stale = {**unbound, "digest": "0" * 64}
            for command, payload in (
                ("intake", {"base_revision": changed["revision"], "answer": unbound}),
                ("confirm", {"answer": {**unbound, "digest": changed["digest"]}}),
                ("confirm", {"base_revision": changed["revision"], "answer": unbound}),
                ("confirm", {"base_revision": changed["revision"], "answer": stale}),
            ):
                with (
                    patch("sys.stdin", io.StringIO(json.dumps(payload))),
                    redirect_stdout(io.StringIO()) as response,
                ):
                    self.assertNotEqual(cli.main([command, run, "--dry-run"]), 0)
                self.assertEqual(json.loads(response.getvalue())["code"], "REJECTED")
            self.assertEqual(intake.form(store, run)["revision"], changed["revision"])
            confirmed = intake.confirm(
                store,
                run,
                {
                    "base_revision": changed["revision"],
                    "answer": {"confirm": "yes", "digest": changed["digest"]},
                },
                dry_run=False,
            )
            self.assertEqual(confirmed["code"], "CONFIRMED")
            order = engine.drive(store, run)["work"][0]
            self.assertEqual(order["operation"], "INSPECT")
            with redirect_stdout(io.StringIO()) as stdout:
                rc = cli.main(
                    [
                        "observe",
                        run,
                        "--job",
                        order["job_id"],
                        "--path",
                        "measurements.txt",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(stdout.getvalue())["code"], "OBSERVED")
            with store.transaction(read_only=True) as conn:
                records = current_records(conn, run)
            ctx = engine.Context({}, capture["request"], records)
            q = ctx.resolve("Q1")
            self.assertEqual(engine.view(q)["id"], q["id"])
            self.assertEqual(ctx.resolve("S1")["payload"]["status"], "FOUND")
            problems, effects = validators.question_coverage(
                {
                    "conclusions": [{"question": q["id"], "status": "GAP"}],
                    "conflicts": [],
                },
                ctx,
            )
            self.assertEqual(problems, [])
            self.assertEqual(effects["material_gaps"], ["Q1"])
            failed = engine.drive(store, run)
            self.assertEqual(failed["state"]["outcome"], "WAITING_USER")
            (question,) = failed["work"]
            self.assertEqual(question["operation"], "QUESTION")
            self.assertEqual(question["method_id"], "evidence-extraction")
            cli.resume(store, run, "retry the same failed method")
            pending = engine.drive(store, run, dry_run=True)
            (retry,) = pending["would_execute"]
            self.assertEqual(
                retry["job_id"], failed["waves"][-1]["outcomes"][0]["job_id"]
            )

    def test_init_from_run_restores_exact_draft_without_authority(self):
        schema = f"metacognitive_autonomy_test_{uuid4().hex[:12]}"
        store = Store(schema=schema)
        store.migrate()
        self.addCleanup(store.drop_fixture)
        request = "Show Start."
        with patch.object(
            intake, "propose", side_effect=lambda _, run_id: {"run_id": run_id}
        ):
            previous = intake.init(
                store, {"request": request}, prototype=True, dry_run=False
            )["run_id"]
        frozen = contract.bind(
            request,
            contract.render(
                "DEVELOPMENT",
                [
                    {"id": "G1", "origin": "EXPLICIT", "text": request},
                    {
                        "id": "A1",
                        "origin": "USER_EDITED",
                        "text": "Check with a mock. Live VPN requires separate permission.",
                    },
                    {
                        "id": "B1",
                        "origin": "USER_EDITED",
                        "modality": "REQUIRED",
                        "text": "Start displays the session state.",
                    },
                ],
            ),
        )
        with store.transaction() as conn:
            source = intake._load(conn, previous, lock=True)
            advance(conn, source, form=frozen)
            source_revision = source["revision"]
        answer = {"digest": frozen["digest"], "confirm": "yes"}
        intake.confirm(
            store,
            previous,
            {"base_revision": source_revision, "answer": answer},
            dry_run=False,
        )

        args = ["init", "--prototype", "--from-run", previous]
        with (
            patch.dict(os.environ, {"METACOGNITIVE_SCHEMA": schema}),
            patch.object(intake, "propose", side_effect=AssertionError("regenerated")),
            redirect_stdout(io.StringIO()) as stdout,
        ):
            self.assertEqual(cli.main(args), 0)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["code"], "FORM")
        restored = result["data"]
        successor = result["run_id"]
        self.assertNotEqual(successor, previous)
        self.assertEqual(restored["markdown"], frozen["markdown"])
        self.assertEqual(restored["digest"], frozen["digest"])
        with store.transaction(read_only=True) as conn:
            self.assertFalse(intake._load(conn, successor)["confirmed"])
            self.assertFalse(current_records(conn, successor))
        confirmed = intake.confirm(
            store,
            successor,
            {"base_revision": result["revision"], "answer": answer},
            dry_run=False,
        )
        self.assertEqual(confirmed["code"], "CONFIRMED")

    def test_agreement_outside_supported_modes_does_not_start_research(self):
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        request = "Physically deliver a sealed parcel."
        proposal = {
            "mode": "UNSUPPORTED",
            "mode_reason": "Physical delivery is outside the skill.",
            "rows": [
                {"prefix": "G", "origin": "EXPLICIT", "text": request},
                {
                    "prefix": "A",
                    "origin": "PROPOSED",
                    "text": "The parcel is delivered.",
                },
            ],
            "questions": [],
            "exclusions": [],
            "applicability": [],
        }
        with patch.object(
            adapters, "chatgpt", return_value={"ok": True, "text": json.dumps(proposal)}
        ):
            run = intake.init(
                store, {"request": request}, prototype=True, dry_run=False
            )["run_id"]
        with store.transaction(read_only=True) as conn:
            job = conn.execute(
                "SELECT id,batch_id FROM jobs WHERE run_id=%s AND subject_id='intake_mode'",
                (run,),
            ).fetchone()
        assert job is not None
        self.assertEqual(intake.form(store, run)["code"], "FORM")
        session.judge(
            store,
            run,
            job["id"],
            job["batch_id"],
            "Consult (choice): UNSUPPORTED - This is physical delivery. (confidence 1.00).\n"
            "Jev result: result-1\n",
        )
        self.assertEqual(intake.form(store, run)["code"], "UNSUPPORTED")

    def prepare_frontier(self):
        """Seed only intake and evidence; apply actual model-output validation and SWI-Prolog."""
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        request = "Pick a feasible policy for the synthetic example."
        with patch.object(intake, "propose", side_effect=lambda _, run_id: {"run_id": run_id}):
            run_id = intake.init(store, {"request": request}, prototype=True, dry_run=False)["run_id"]
        rows = [
            {"id": "G1", "text": request, "origin": "EXPLICIT"},
            {"id": "R1", "text": "storage <= 50 GB", "modality": "REQUIRED"},
            {"id": "P1", "text": "Prefer simpler monitoring", "modality": "PREFERRED"},
            {"id": "D1", "text": "Delegate choice among feasible alternatives to Jev.", "modality": "DELEGATED"},
            {"id": "A1", "text": "Give the selected policy and its evidence."},
            {"id": "I1", "text": "Select an alternative."},
        ]
        form = contract.bind(request, contract.render("ANALYSIS", [
            {"origin": "USER_EDITED", **row} for row in rows
        ]))
        iid = engine.instance_id(engine.TRADEOFF, "run")
        with store.transaction() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            intake.freeze(conn, run, form, [])
            current = current_records(conn, run_id)
            seq = event(conn, run, "FIXTURE_MEASUREMENTS", {})
            alternatives, matrix, tradeoffs = [], [], []
            for name, size, summary in (
                ("A", 70, "Existing policy; complex monitoring"),
                ("B", 35, "Uses existing status metric and no custom checks"),
                ("C", 30, "Needs a dedicated collector, dashboard and alert rules"),
            ):
                key = f"evidence/{name}"
                record(conn, run, key, "evidence", "OBSERVED",
                       {"output": f"{name} :: storage = {size} GB", "exit": 0}, seq, "OBSERVED",
                       premises=[("contract", current["contract"]["version"])])
                alternatives.append({
                    "id": name, "name": name, "summary": summary, "status_quo": name == "A",
                    "components": [{"name": "policy", "parent": "G1", "necessity": "Candidate policy",
                                    "removal_effect": "No policy remains to compare"}],
                })
                matrix.append({
                    "alternative": name, "constraints": [{"constraint": "R1", "note": "Compare checked storage",
                    "comparison": {
                        "op": "le",
                        "left": {"name": "storage", "value": size, "unit": "GB", "premise": key,
                                 "conditional": False, "origin": "MEASURED"},
                        "right": {"name": "cap", "value": 50, "unit": "GB", "premise": "row/R1",
                                  "conditional": False, "origin": "STATED"},
                    }}],
                })
                tradeoffs.append({"alternative": name, "preference": "P1", "metric": None, "note": summary})
            method = next(m for m in run["catalogue"]["methods"] if m["id"] == engine.TRADEOFF)
            current = current_records(conn, run_id)
            instance = {
                "output": {"alternatives": alternatives, "matrix": {"alternatives": matrix},
                           "tradeoffs": tradeoffs, "acquisition": []},
                "checks": {c["id"]: {"proposed": "SATISFIED", "rationale": "Fixture proposal"}
                           for c in method["checks"]},
            }
            job = engine.ensure_job(
                conn, run, "MODEL", method["id"], method["version"], "run",
                engine.required_inputs(run, current, method, "run"), {}, {},
            )
            (job,) = engine.lease(conn, run, [job], "runner")
            result = engine.merge_model(conn, run, job["batch_id"], [
                {"job": job, "instance": instance},
            ], base_revision=run["revision"])
            self.assertEqual(result["outcomes"][0]["outcome"], "ACCEPTED", result)
            projection = engine.plan(conn, run)
            self.assertTrue(projection["selection"]["open"])
            self.assertEqual(projection["selection"]["options"], ["B", "C"])
            (judgment,) = [j for j in projection["session"] if j["kind"] == "JEV"]
            (judgment,) = engine.lease(conn, run, [judgment], "session")
            return store, run_id, iid, judgment, session.order_of(run, judgment)

    def test_only_current_jev_receipt_can_select_from_the_frontier(self):
        store, run_id, iid, job, _ = self.prepare_frontier()
        # These are deliberately simulated receipts, not a live Jev call.
        def receipt(option):
            return f"Consult (choice): {option} - Fixture receipt. (confidence 1.00).\nJev result: result-1\n"

        rejected = session.judge(store, run_id, job["id"], job["batch_id"], receipt("A"))
        self.assertFalse(rejected["ok"])
        with store.transaction() as conn:
            self.assertNotIn(engine.SELECTION, current_records(conn, run_id))
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            (retried,) = engine.lease(conn, run, [job], "session")
        with self.assertRaises(engine.Rejected):
            session.judge(store, run_id, job["id"], job["batch_id"], receipt("option-1"))
        session.judge(store, run_id, retried["id"], retried["batch_id"], receipt("option-1"))
        with store.transaction() as conn:
            snapshot = current_records(conn, run_id)
            self.assertEqual(snapshot[engine.SELECTION]["payload"]["selected"], "B")
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            advance(conn, run)
            seq = event(conn, run, "NEW_FIXTURE_MEASUREMENT", {})
            record(conn, run, "evidence/B", "evidence", "OBSERVED",
                   {"output": "B :: storage = 49 GB", "exit": 0}, seq, "OBSERVED")
            changed = current_records(conn, run_id)
            self.assertNotIn(iid, changed)
            self.assertNotIn(engine.SELECTION, changed)
            history = conn.execute(
                "SELECT valid FROM records WHERE run_id=%s AND id=%s", (run_id, engine.SELECTION)
            ).fetchone()
            self.assertFalse(history["valid"])

    def test_contract_revision_changes_priority_only_after_exact_confirmation(self):
        store, run_id, iid, _, _ = self.prepare_frontier()
        with store.transaction(read_only=True) as conn:
            original = current_records(conn, run_id)["contract"]
        rows = [
            dict(row, text="Prefer more detailed monitoring", origin="USER_EDITED")
            if row["id"] == "P1" else row
            for row in original["payload"]["rows"]
        ]
        markdown = contract.render("ANALYSIS", rows)
        revised = intake.revise(store, run_id, markdown, dry_run=False)
        self.assertEqual(revised["code"], "FORM_REVISED")
        with store.transaction(read_only=True) as conn:
            prior = current_records(conn, run_id)
            self.assertEqual(prior["row/P1"]["payload"]["text"], "Prefer simpler monitoring")
            self.assertIn(iid, prior)
        with self.assertRaises(engine.Rejected):
            intake.confirm(store, run_id, {
                "base_revision": revised["revision"],
                "answer": {"confirm": "yes", "digest": original["payload"]["digest"]},
            }, dry_run=False)
        confirmed = intake.confirm(store, run_id, {
            "base_revision": revised["revision"],
            "answer": {"confirm": "yes", "digest": revised["digest"]},
        }, dry_run=False)
        self.assertEqual(confirmed["contract_version"], original["version"] + 1)
        with store.transaction(read_only=True) as conn:
            current = current_records(conn, run_id)
            self.assertEqual(current["row/P1"]["payload"]["text"], "Prefer more detailed monitoring")
            self.assertNotIn(iid, current)

    def test_stale_batch_does_not_merge_after_a_new_revision(self):
        store, run_id, _, _, _ = self.prepare_frontier()
        with store.transaction() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            (leased,) = engine.lease(conn, run, engine.plan(conn, run)["model"], "runner")
            base = run["revision"]
        with store.transaction() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            advance(conn, run)
            event(conn, run, "CONCURRENT_FIXTURE_CHANGE", {})
        with store.transaction() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            result = engine.merge_model(
                conn, run, leased["batch_id"], [{"job": leased, "instance": {"output": {}}}],
                base_revision=base,
            )
            self.assertEqual(result["outcomes"][0]["outcome"], "STALE")
            self.assertNotIn(engine.instance_id(leased["method_id"], leased["subject_id"]),
                             current_records(conn, run_id))
            row = conn.execute("SELECT status FROM jobs WHERE run_id=%s AND id=%s",
                               (run_id, leased["id"])).fetchone()
            self.assertEqual(row["status"], "QUEUED")

    def test_concurrent_source_fetch_preserves_dispositions_and_idempotency(self):
        store, run_id, _, _, _ = self.prepare_frontier()
        with store.transaction() as conn:
            run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
            cv = current_records(conn, run_id)["contract"]["version"]
            job = engine.ensure_job(
                conn, run, "SESSION", "evidence-extraction", "1.0.0", "fixture-search",
                [("contract", cv)],
                {"operation_kind": "SEARCH", "tool_input": {"query": "source comparison"}},
                engine.job_index(conn, run_id),
            )
            (job,) = engine.lease(conn, run, [job], "session")
        submission = {
            "submission_id": uuid4().hex, "base_revision": run["revision"], "batch_id": job["batch_id"],
            "results": [{"job_id": job["id"], "input_fingerprint": job["fingerprint"], "result": {
                "kind": "search", "status": "FOUND", "error": None,
                "sources": [
                    {"title": name, "url": f"https://example.org/{name}"}
                    for name in ("original", "mirror", "original")
                ],
            }}],
        }
        # Only the provider response is simulated. The scheduler, threads, merge,
        # recorded intervals and duplicate submission check use the real runner.
        simultaneous = Barrier(2, timeout=5)
        def read_source(uri):
            simultaneous.wait()
            return {"ok": True, "uri": uri, "tool": "fixture read", "text": "Identical published text."}

        with patch.object(adapters, "omp_read", side_effect=read_source):
            result = session.submit(store, run_id, submission)
            repeated = session.submit(store, run_id, submission)
        self.assertEqual(result["results"][0]["outcome"], "ACCEPTED", result)
        self.assertTrue(repeated["duplicate"])
        with store.transaction(read_only=True) as conn:
            snapshot = current_records(conn, run_id)
            source, = (r for r in snapshot.values() if r["kind"] == "source")
            search = snapshot[source["payload"]["search"]]["payload"]
            self.assertEqual([c["disposition"] for c in search["sources"]],
                             ["RETRIEVED", "DUPLICATE", "DUPLICATE"])
            first, second = (c["fetch_interval"] for c in search["sources"][:2])
            self.assertLess(max(first["started_ns"], second["started_ns"]),
                            min(first["ended_ns"], second["ended_ns"]))

    def test_next_defers_future_probes_and_issues_test_after_artifact(self):
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        replay = json.loads(
            Path(__file__).with_name("replay-analysis.json").read_text()
        )
        protocol = replay["methods"]["instance/research-protocol"]
        protocol["questions"][0]["serves"] = ["G1"]
        most_recent_probes = [
            {
                "kind": "PROBE",
                "question": "research-protocol/question/Q1",
                "prerequisite": prerequisite,
                "target": target,
                "reason": "This check does not produce pre-build evidence.",
            }
            for prerequisite, target in (
                ("artifact", "Measure the time to open the application."),
                ("owner-permission", "Connect to the work VPN."),
            )
        ]
        for number, probe in enumerate(most_recent_probes, 2):
            protocol["searches"].append(
                {
                    "id": f"S{number}",
                    "question": "Q1",
                    "route": "runtime-probe",
                    "prerequisite": probe["prerequisite"],
                    "query": probe["target"],
                    "rationale": probe["reason"],
                }
            )
        catalogue = gold.load()
        catalogue["methods"] = [
            dict(method, dependencies=[])
            for method in catalogue["methods"]
            if method["id"] in {"research-protocol", "implementation-validation"}
        ]
        request = "Build the local VPN application."
        with (
            tempfile.TemporaryDirectory() as workdir,
            chdir(workdir),
            patch.object(gold, "load", return_value=catalogue),
            patch.object(
                intake, "propose", side_effect=lambda _, run_id: {"run_id": run_id}
            ),
        ):
            run_id = intake.init(
                store, {"request": request}, prototype=True, dry_run=False
            )["run_id"]
            form = contract.bind(
                request,
                contract.render(
                    "DEVELOPMENT",
                    [
                        {"id": "G1", "text": request, "origin": "EXPLICIT"},
                        {
                            "id": "A1",
                            "text": "The mock reports a stopped session.",
                            "origin": "USER_EDITED",
                        },
                        {
                            "id": "B1",
                            "text": "Create the local VPN application.",
                            "origin": "USER_EDITED",
                            "modality": "REQUIRED",
                        },
                    ],
                ),
            )
            with patch.object(intake, "_applicability"), store.transaction() as conn:
                run = intake._load(conn, run_id, lock=True)
                intake.freeze(conn, run, form, [])
            with patch.object(
                adapters,
                "chatgpt",
                return_value={
                    "ok": True,
                    "text": json.dumps(
                        {"output": protocol, "checks": replay["protocol_checks"]}
                    ),
                },
            ):
                first = engine.drive(store, run_id)
            self.assertCountEqual(
                [order["operation"] for order in first["work"]],
                ["INSPECT", "IMPLEMENT"],
            )
            self.assertIn(
                "Not executed; requires separate owner permission: Connect to the work VPN.",
                first["state"]["limitations"],
            )
            by_operation = {order["operation"]: order for order in first["work"]}
            inspect = by_operation["INSPECT"]
            Path("measurements.txt").write_text("Existing build prerequisite.\n")
            session.observe(
                store,
                run_id,
                inspect["job_id"],
                inspect["batch_id"],
                path="measurements.txt",
            )
            with store.transaction() as conn:
                run = intake._load(conn, run_id, lock=True)
                current = current_records(conn, run_id)
                protocol_method = next(
                    m for m in catalogue["methods"] if m["id"] == "research-protocol"
                )
                self.assertFalse(
                    engine.follow_ups(
                        conn,
                        run,
                        current,
                        engine.job_index(conn, run_id),
                        protocol_method,
                        {"acquisition": most_recent_probes},
                        {},
                        "instance/research-protocol",
                    )
                )
            implement = by_operation["IMPLEMENT"]
            Path("vpn.py").write_text("print('mock session stopped')\n")
            session.observe(
                store,
                run_id,
                implement["job_id"],
                implement["batch_id"],
                artifacts=["vpn.py"],
            )
            (test,) = engine.drive(store, run_id)["work"]
            self.assertEqual(test["operation"], "TEST")
            self.assertEqual(test["tool_input"]["criteria"], ["A1"])
            with store.transaction(read_only=True) as conn:
                self.assertFalse(session.covered_rows(current_records(conn, run_id)))
            check = session.run_test(
                store,
                run_id,
                test["job_id"],
                test["batch_id"],
                ["A1"],
                [
                    sys.executable,
                    "-c",
                    "import subprocess, sys;"
                    " assert subprocess.check_output([sys.executable, 'vpn.py'])"
                    " == b'mock session stopped\\n'",
                ],
            )
            self.assertEqual(check["state"], "PASS")

    def test_artifact_and_executed_tests_are_required(self):
        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        store.migrate()
        self.addCleanup(store.drop_fixture)
        with tempfile.TemporaryDirectory() as workdir, chdir(workdir):
            request = "Implement a program that prints OK."
            with patch.object(intake, "propose", side_effect=lambda _, run_id: {"run_id": run_id}):
                run_id = intake.init(store, {"request": request}, prototype=True, dry_run=False)["run_id"]
            form = contract.bind(request, contract.render("DEVELOPMENT", [
                {"id": "G1", "text": request, "origin": "EXPLICIT"},
                {"id": "A1", "text": "The program prints OK.", "origin": "PROPOSED"},
                {"id": "B1", "text": "Create demo.py in the temporary directory.",
                 "modality": "REQUIRED", "origin": "PROPOSED"},
            ]))
            with store.transaction() as conn:
                run = dict(conn.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone())
                intake.freeze(conn, run, form, [])
                current = current_records(conn, run_id)
                refs = [("contract", current["contract"]["version"])]
                known = engine.job_index(conn, run_id)
                implement = engine.ensure_job(
                    conn, run, "SESSION", "implementation-validation", "1.0.0",
                    "implement", refs, {"operation_kind": "IMPLEMENT", "tool_input": {}}, known,
                )
                (implement,) = engine.lease(conn, run, [implement], "session")
                test = engine.ensure_job(
                    conn, run, "SESSION", "implementation-validation", "1.0.0", "test", refs,
                    {"operation_kind": "TEST", "tool_input": {"criteria": ["A1"]}}, known,
                )
                (test,) = engine.lease(conn, run, [test], "session")
            cmd = [
                sys.executable, "-c",
                "import subprocess, sys; output = subprocess.check_output([sys.executable, 'demo.py'], text=True);"
                " assert output == 'OK\\n'",
            ]

            def test_artifact():
                return session.run_test(store, run_id, test["id"], test["batch_id"], ["A1"], cmd)

            with self.assertRaises(engine.Rejected):
                test_artifact()
            Path("demo.py").write_text("print('OK')\n")
            session.observe(store, run_id, implement["id"], implement["batch_id"], artifacts=["demo.py"])
            failed = session.run_test(
                store, run_id, test["id"], test["batch_id"], ["A1"],
                [sys.executable, "-c", "import sys; sys.exit(1)"],
            )
            self.assertEqual(failed["state"], "FAIL")
            self.assertEqual(test_artifact()["state"], "PASS")
            with store.transaction(read_only=True) as conn:
                self.assertEqual(session.covered_rows(current_records(conn, run_id)), {"A1"})
            Path("demo.py").write_text("print('NOT OK')\n")
            with store.transaction(read_only=True) as conn:
                self.assertFalse(session.covered_rows(current_records(conn, run_id)))

    def test_failed_migration_and_preview_do_not_leave_a_schema(self):
        from psycopg import errors

        store = Store(schema=f"metacognitive_autonomy_test_{uuid4().hex[:12]}")
        self.assertTrue(store.migrate(dry_run=True)["applied"])
        with tempfile.TemporaryDirectory() as workdir:
            root = Path(workdir)
            migrations = root / "migrations"
            migrations.mkdir()
            (migrations / "001_fixture.sql").write_text(
                "CREATE TABLE valid_part(id integer); SELECT 1 / 0;\n",
            )
            with patch("autonomy.store.PACKAGE", root), self.assertRaises(errors.DivisionByZero):
                store.migrate()
        with store.transaction(read_only=True, scoped=False) as conn:
            schema = conn.execute("SELECT to_regnamespace(%s) AS present", (store.schema,)).fetchone()
            self.assertIsNone(schema["present"])


class MethodCompletion(unittest.TestCase):
    def test_refining_a_requirement_does_not_reopen_the_same_method(self):
        method_id = "requirement-progression"
        method = {"id": method_id, "dependencies": []}
        current = {
            "contract": {
                "id": "contract",
                "version": 1,
                "kind": "contract",
                "payload": {},
            },
            "requirement/R1": {
                "id": "requirement/R1",
                "version": 1,
                "kind": "requirement",
                "payload": {},
            },
        }
        inputs = engine.required_inputs({}, current, method, "run")
        current[engine.instance_id(method_id, "run")] = {
            "kind": "method_instance",
            "payload": {
                "complete": True,
                "input_record_ids": [list(ref) for ref in inputs],
            },
        }
        current["refinement"] = {
            "id": "refinement",
            "version": 1,
            "kind": "requirement",
            "payload": {"method": method_id},
        }
        self.assertTrue(
            engine.is_done(
                current,
                method_id,
                "run",
                engine.required_inputs({}, current, method, "run"),
            )
        )
        current["requirement/R1"]["version"] = 2
        self.assertFalse(
            engine.is_done(
                current,
                method_id,
                "run",
                engine.required_inputs({}, current, method, "run"),
            )
        )

    def test_research_plan_cannot_drop_a_confirmed_question(self):
        replay = json.loads(Path(__file__).with_name("replay-analysis.json").read_text())
        output = replay["methods"]["instance/research-protocol"]
        rows = {
            key: {"id": key, "text": key}
            for key in (*output["questions"][0]["serves"], "Q2")
        }
        method = next(
            m for m in gold.load()["methods"] if m["id"] == "research-protocol"
        )
        proposal = {"output": output, "checks": replay["protocol_checks"]}
        ctx = engine.Context(rows, "", {}, engine.local_ids(method, output))
        verdict = engine.evaluate(method, proposal, ctx)
        self.assertFalse(verdict["complete"])
        self.assertIn(
            "Q2",
            [p["subject"] for p in verdict["states"]["questions-trace-contract"]["problems"]],
        )

        output["questions"][0]["serves"].append("Q2")
        self.assertTrue(engine.evaluate(method, proposal, ctx)["complete"])

    def test_research_synthesis_only_consumes_source_conflicts(self):
        method = next(
            m for m in gold.load()["methods"] if m["id"] == "research-synthesis"
        )
        snapshot = {
            "contract": {
                "id": "contract",
                "version": 1,
                "kind": "contract",
                "payload": {},
            }
        }
        inputs = engine.required_inputs({}, snapshot, method, "run")
        snapshot["conflict/requirements"] = {
            "id": "conflict/requirements",
            "version": 1,
            "kind": "conflict",
            "payload": {"role": "constraint_conflict", "between": ["R1", "R4"]},
        }
        output = {"conclusions": [], "conflicts": []}
        self.assertEqual(engine.required_inputs({}, snapshot, method, "run"), inputs)
        self.assertFalse(
            validators.question_coverage(output, engine.Context({}, "", snapshot))[0]
        )
        snapshot["conflict/sources"] = {
            "id": "conflict/sources",
            "version": 1,
            "kind": "conflict",
            "payload": {"role": "contradiction", "between": ["evidence/A", "evidence/B"]},
        }
        self.assertNotEqual(engine.required_inputs({}, snapshot, method, "run"), inputs)
        problems, _ = validators.question_coverage(
            output, engine.Context({}, "", snapshot)
        )
        self.assertEqual([item["subject"] for item in problems], ["conflict/sources"])

    def test_jev_disagreement_keeps_exact_quote_but_blocks_unconditional_answer(self):
        question = {"id": "question/Q1", "kind": "research_question", "payload": {"material": True}}
        evidence = {"id": "evidence/limit", "kind": "evidence", "verification": "EXACT_MATCH",
                    "payload": {"locator": {"excerpt": "Applies to version 1 only."}}}
        output = {
            "conclusions": [{"question": question["id"], "status": "ANSWERED",
                             "claims": [evidence["id"]]}],
            "conflicts": [],
        }
        snapshot = {r["id"]: r for r in (question, evidence)}
        self.assertFalse(validators.question_coverage(output, engine.Context({}, "", snapshot))[0])
        snapshot["jev/support"] = {
            "id": "jev/support", "kind": "semantic_judgment", "verification": "RELAYED",
            "payload": {"role": "claim_support", "subject": evidence["id"], "ok": True, "answer": "no"},
        }
        ctx = engine.Context({}, "", snapshot)
        problems, _ = validators.question_coverage(output, ctx)
        self.assertEqual([p["code"] for p in problems], ["semantic-support-disputed"])
        self.assertEqual(ctx.resolve(evidence["id"])["verification"], "EXACT_MATCH")
        output["conclusions"][0]["status"] = "GAP"
        self.assertEqual(validators.question_coverage(output, ctx), ([], {"material_gaps": ["Q1"]}))


class QuantitativeAnalysis(unittest.TestCase):
    def test_execution_is_established_by_the_runner_not_the_model(self):
        method = next(
            m for m in gold.load()["methods"] if m["id"] == "quantitative-analysis"
        )
        premises = {
            "evidence/capacity": {
                "kind": "evidence",
                "verification": "EXACT_MATCH",
                "payload": {"locator": {"excerpt": "Capacity is 50 GB; required is 30 GB."}},
            }
        }
        current = engine.Context({}, "", premises)
        checks = {
            "inputs-provenanced": {
                "proposed": "SATISFIED",
                "rationale": "The checked input supplies both numbers.",
            },
            "calculation-executed": {
                "proposed": "UNKNOWN",
                "rationale": "No runner result was available when proposing the inputs.",
            },
        }
        inputs = [
            {
                "name": name,
                "value": value,
                "unit": "GB",
                "premise": "evidence/capacity",
                "conditional": False,
                "origin": "STATED",
            }
            for name, value in [("capacity", 50), ("required", 30)]
        ]
        output = {
            "question": {"text": "How much storage remains?", "ref": None},
            "formula": {"status": "ESTABLISHED", "operation": "difference", "note": ""},
            "inputs": inputs,
            "interpretation": "Free storage is capacity minus required storage.",
            "limits": [],
            "acquisition": [],
        }
        result = engine.evaluate(method, {"output": output, "checks": checks}, current)
        self.assertTrue(result["complete"])
        self.assertEqual(
            result["states"]["calculation-executed"]["proposed"], "UNKNOWN"
        )
        self.assertEqual(result["effects"]["calculation"]["low"], 20)

        inputs[1]["unit"] = "days"
        checks["calculation-executed"]["proposed"] = "SATISFIED"
        rejected = engine.evaluate(
            method, {"output": output, "checks": checks}, current
        )
        self.assertFalse(rejected["complete"])
        self.assertNotIn("calculation", rejected["effects"])

        inputs[0]["value"] = 999
        inputs[1]["unit"] = "GB"
        ungrounded = engine.evaluate(
            method, {"output": output, "checks": checks}, current
        )
        self.assertFalse(ungrounded["complete"])
        self.assertNotIn("calculation", ungrounded["effects"])

        inputs[0]["value"], inputs[1]["value"] = 30, 50
        swapped = engine.evaluate(method, {"output": output, "checks": checks}, current)
        self.assertFalse(swapped["complete"])
        self.assertNotIn("calculation", swapped["effects"])

    def test_arithmetic_keeps_all_operands_units_and_estimate_scope(self):
        inputs = normalize(
            [
                {"name": "per copy", "value": [9, 10], "unit": "GB"},
                {"name": "copies", "value": 3, "unit": "1"},
                {"name": "replicas", "value": 2, "unit": "1", "origin": "ESTIMATED"},
            ]
        )
        storage = calculate("product", inputs)
        self.assertEqual((storage["low"], storage["high"]), (54, 60))
        self.assertTrue(storage["estimate"])
        self.assertTrue(storage["conditional"])

        rate = calculate(
            "ratio",
            normalize(
                [
                    {"name": "size", "value": 50, "unit": "GB"},
                    {"name": "elapsed", "value": 2, "unit": "hour"},
                ]
            ),
        )
        self.assertEqual((rate["low"], rate["high"], rate["unit"]), (25, 25, "GB/hour"))


class AlternativeSolver(unittest.TestCase):
    def test_grounded_constraints_and_preference_find_frontier(self):
        rows = {
            "R1": {"id": "R1", "modality": "REQUIRED", "text": "storage <= 50 GB."},
            "P1": {"id": "P1", "modality": "PREFERRED", "text": "Minimize storage."},
        }
        records = {
            "row/R1": {
                "kind": "requirement", "verification": "DECLARED", "origin": "USER_CONFIRMED",
                "payload": {"text": rows["R1"]["text"]},
            },
        }

        def operand(value, premise):
            return {
                "name": premise, "value": value, "unit": "GB", "premise": premise,
                "conditional": False, "origin": "STATED",
            }

        options = {"A": 70, "B": 35, "C": 30}
        for key, value in options.items():
            records[f"evidence/{key}"] = {
                "kind": "evidence", "verification": "EXACT_MATCH",
                "payload": {"locator": {"excerpt": f"{key} :: storage = {value} GB."}},
            }
        output = {
            "alternatives": [{"id": key, "name": key} for key in options],
            "matrix": {"alternatives": [
                {"alternative": key, "constraints": [{
                    "constraint": "R1",
                    "comparison": {"op": "le", "left": operand(value, f"evidence/{key}"),
                                   "right": operand(50, "row/R1")},
                }]} for key, value in options.items()
            ]},
            "tradeoffs": [
                {"alternative": key, "preference": "P1", "metric": operand(value, f"evidence/{key}")}
                for key, value in options.items()
            ],
        }
        ctx = engine.Context(rows, "", records)
        _, effects = validators.constraint_matrix(output, ctx)
        self.assertEqual(effects["verdicts"]["A"], "EXCLUDED")
        self.assertEqual(effects["frontier"], ["C"])

        cells = output["matrix"]["alternatives"]
        # B's datum really exists, but it cannot establish anything about A.
        cells[0]["constraints"][0]["comparison"]["left"] = operand(35, "evidence/B")
        _, effects = validators.constraint_matrix(output, ctx)
        self.assertEqual(effects["verdicts"]["A"], "UNCONFIRMED")
        self.assertNotIn("A", effects["frontier"])
        cells[0]["constraints"][0]["comparison"]["left"] = operand(70, "evidence/A")
        cells[0]["constraints"][0]["comparison"]["op"] = "ge"
        _, effects = validators.constraint_matrix(output, ctx)
        self.assertEqual(effects["verdicts"]["A"], "UNCONFIRMED")
