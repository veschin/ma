"""Reviewed validators: the executable checks the runner applies to a method output.

Every function returns ``(problems, effects)``. A problem names the check it fails.
Effects carry what the runner derives mechanically (a calculation, items to reject,
questions only the owner can answer). Structural success never asserts semantic truth.
"""
from __future__ import annotations

import re

from . import calc, infer

CHECKED = {"EXACT_MATCH", "OBSERVED", "DERIVED", "DECLARED"}
HARD_MODALITIES = {"REQUIRED", "FORBIDDEN"}


def problem(check: str, code: str, subject, message: str) -> dict:
    return {"check": check, "code": code, "subject": subject, "message": message}


def _rows(ctx, prefixes: str, modalities: set | None = None) -> list[dict]:
    return [
        row for row in ctx.rows.values()
        if row["id"][0] in prefixes and (modalities is None or row.get("modality") in modalities)
    ]


def _by_id(items: list[dict]) -> dict:
    return {item["id"]: item for item in items}


def _checked(ctx, value, where: str, problems: list, check: str) -> bool:
    """A definite verdict needs a premise that was checked, not merely proposed."""
    if value is None:
        return False
    try:
        record = ctx.resolve(value)
    except KeyError:
        return False
    if record["verification"] not in CHECKED:
        problems.append(problem(check, "unchecked-premise", where, f"Premise {value} is a proposal, not a checked record"))
        return False
    return True


def exact_excerpt(output: dict, ctx) -> tuple[list, dict]:
    problems, rejected, relayed = [], [], []
    for index, claim in enumerate(output.get("claims", [])):
        where = claim["id"]
        if claim["kind"] != "SOURCE_EXTRACT":
            if not claim["action"].strip():
                problems.append(problem("claims-verified", "action-missing", where, "An observed claim must name the action that produced it"))
            continue
        try:
            source = ctx.resolve(claim["source"])
        except KeyError:
            source = None
        locator = claim["locator"]
        if not source or source["kind"] != "source" or source["verification"] not in {"OBSERVED", "RELAYED"}:
            problems.append(problem("claims-verified", "source-missing", where, "The cited source is not a retrieved or recorded document"))
            rejected.append(("claims", index))
            continue
        lines = source["payload"].get("lines") or []
        ok = (
            source["payload"].get("disposition") == "RETRIEVED"
            and locator is not None
            and 1 <= locator["first"] <= locator["last"] <= len(lines)
            and "\n".join(lines[locator["first"] - 1 : locator["last"]]) == locator["excerpt"]
        )
        if not ok:
            problems.append(problem("claims-verified", "excerpt-mismatch", where, "The excerpt does not match the retrieved source at that locator"))
            rejected.append(("claims", index))
            continue
        # A quote from a document the session relayed stays labelled as relayed, not as an independent match.
        if source["verification"] != "OBSERVED":
            relayed.append(where)
    return problems, {"rejected": rejected, "relayed_claims": relayed}


def acquisition_available(item: dict) -> bool:
    return item.get("prerequisite", "available") == "available"


def source_contradiction(record: dict) -> bool:
    return (
        record["kind"] == "conflict"
        and record["payload"].get("role") == "contradiction"
    )


def search_plan(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    covered = {
        ref for question in output["questions"] if question["material"]
        for ref in question["serves"]
    }
    for row in _rows(ctx, "GQ"):
        if row["id"] not in covered:
            problems.append(problem(
                "questions-trace-contract", "contract-row-uncovered", row["id"],
                "Every confirmed goal and research question needs a material research question.",
            ))
    questions = {q["id"]: q for q in output["questions"]}
    for question in output["questions"]:
        if question["material"] and not any(
            acquisition_available(search)
            and search["question"].rsplit("/", 1)[-1] == question["id"]
            for search in output["searches"]
        ):
            problems.append(
                problem(
                    "search-plan",
                    "material-question-unsearched",
                    question["id"],
                    "A material research question needs evidence available before implementation.",
                )
            )
    for search in output["searches"]:
        if search["question"].split("/")[-1] not in questions:
            problems.append(problem("search-plan", "foreign-question", search["id"], "A search cites a question that is not part of this protocol"))
    return problems, {}


def question_coverage(output: dict, ctx) -> tuple[list, dict]:
    unsupported = {
        r["payload"].get("subject") for r in ctx.of_kind("semantic_judgment")
        if r["payload"].get("role") == "claim_support" and r["payload"].get("ok")
        and r["payload"].get("answer") == "no"
    }
    problems, seen = [], {}
    for conclusion in output["conclusions"]:
        question = ctx.bare(conclusion["question"])
        if question in seen:
            problems.append(problem("question-coverage", "duplicate-conclusion", question, "A question has more than one conclusion"))
        seen[question] = conclusion
    for record in ctx.of_kind("research_question"):
        key = ctx.bare(record["id"])
        if key not in seen:
            problems.append(problem("question-coverage", "question-uncovered", key, "A research question has neither a conclusion nor a recorded gap"))
    conflicts = {_pair(c) for c in output["conflicts"]}
    for record in ctx.of_kind("conflict"):
        if not source_contradiction(record):
            continue
        if _pair(record["payload"]) not in conflicts:
            problems.append(problem("question-coverage", "conflict-unaddressed", record["id"], "A recorded contradiction is not addressed by the synthesis"))
    for conclusion in output["conclusions"]:
        key = ctx.bare(conclusion["question"])
        if conclusion["status"] == "ANSWERED" and not conclusion["claims"]:
            problems.append(problem("question-coverage", "unsupported-conclusion", key, "An answered conclusion cites no evidence"))
        elif conclusion["status"] == "ANSWERED":
            refs = [ctx.resolve(ref) for ref in conclusion["claims"]]
            if any(r["id"] in unsupported for r in refs):
                problems.append(problem("question-coverage", "semantic-support-disputed", key,
                                        "Jev disputed a cited premise; reconcile it or record a gap."))
            elif not any(r["verification"] in CHECKED for r in refs):
                problems.append(problem("question-coverage", "no-checked-support", key,
                                        "No checked premise supports an unconditional answer; record the gap."))
    cited = {ctx.bare(c) for conclusion in output["conclusions"] if conclusion["status"] == "ANSWERED" for c in conclusion["claims"]}
    for conflict in output["conflicts"]:
        if conflict["status"] == "UNRESOLVED" and cited & {ctx.bare(c) for c in conflict["between"]}:
            problems.append(problem("question-coverage", "conflict-in-conclusion", _pair(conflict), "A conclusion rests on claims that contradict each other without an explanation"))
    return problems, {"material_gaps": sorted(
        ctx.bare(c["question"]) for c in output["conclusions"] if c["status"] == "GAP" and ctx.material_question(c["question"])
    )}


def _pair(conflict: dict) -> str:
    return "|".join(sorted(str(c).split("/")[-1] for c in conflict["between"]))


def framing(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    for assumption in output["assumptions"]:
        if assumption["origin"] == "STATED" and assumption["premise"] is None:
            problems.append(problem("problem-stated", "stated-without-premise", assumption["id"], "A stated assumption must cite where it was stated"))
    return problems, {}


def hard_rows(ctx) -> list[dict]:
    return [r for r in _rows(ctx, "RBA") if r["id"][0] == "A" or r.get("modality") in HARD_MODALITIES]


def soft_rows(ctx) -> list[dict]:
    return _rows(ctx, "P", {"PREFERRED"})


def constraints(output: dict, ctx) -> tuple[list, dict]:
    problems, questions = [], []
    hard_ids = {r["id"] for r in hard_rows(ctx)}
    listed = [h["ref"] for h in output["hard"]]
    for row in hard_ids - set(listed):
        problems.append(problem("constraints-classified", "hard-row-unclassified", row, "A hard constraint or acceptance row is not classified"))
    for ref in listed:
        if ref not in hard_ids:
            problems.append(problem("constraints-classified", "row-not-hard", ref, "Only REQUIRED, FORBIDDEN and acceptance rows are hard constraints"))
    soft_ids = {r["id"] for r in soft_rows(ctx)}
    for row in soft_ids - {s["ref"] for s in output["soft"]}:
        problems.append(problem("softgoals-preserved", "softgoal-missing", row, "A preferred row is not carried as a softgoal"))
    for soft in output["soft"]:
        row = ctx.rows.get(soft["ref"])
        if row and soft["original"] != row["text"]:
            problems.append(problem("softgoals-preserved", "softgoal-rewritten", soft["ref"], "The softgoal text differs from the confirmed row"))
    for item in output["priorities"]:
        left, right = ctx.rows.get(item["higher"]), ctx.rows.get(item["lower"])
        if not left or not right or item["higher"] == item["lower"]:
            problems.append(problem("priorities-consistent", "priority-invalid", f"{item['higher']}>{item['lower']}", "A priority needs two different preference rows"))
        elif item["basis"] not in ctx.request and not (item["basis"] in left["text"] or item["basis"] in right["text"]):
            problems.append(problem("priorities-consistent", "priority-unbased", f"{item['higher']}>{item['lower']}", "The priority basis is not a verbatim part of the request or of either row"))
    for conflict in output["conflicts"]:
        if conflict["status"] == "UNRESOLVED" and conflict["needs_user"]:
            questions.append({"text": conflict["note"], "between": conflict["between"]})
    return problems, {"questions": questions}


COMPARISONS = {"le": "<=", "lt": "<", "ge": ">=", "gt": ">", "eq": "="}
BOUND = re.compile(rf"(?P<field>[^<>=!]+?)[ \t]*(?P<op><=|>=|=|<|>)[ \t]*(?=\[?{calc.NUMBER})")
PREFERENCE = re.compile(r"(?i)(Minimize|Maximize|Минимизировать|Максимизировать) ([^.]+)\.?")
SELECTION = {"select an alternative", "выбрать вариант"}
DELEGATION = {
    "delegate choice among feasible alternatives to jev",
    "доверить jev выбор между допустимыми вариантами",
}


def selection_row(rows):
    return next((row for row in rows if row["id"][0] in "IBA"
                 and row["text"].strip().rstrip(".").casefold() in SELECTION), None)


def delegation_row(rows):
    return next((row for row in rows if row["id"][0] == "D"
                 and row.get("modality") == "DELEGATED"
                 and row["text"].strip().rstrip(".").casefold() in DELEGATION), None)


def _grounded_operand(operand, ctx, *, prefix):
    if not operand or not operand["premise"] or operand["conditional"] or operand["origin"] == "ESTIMATED":
        return None
    try:
        row = calc.normalize([operand], minimum=1)[0]
        premise = ctx.resolve(row["premise"])
    except (calc.CalcError, KeyError):
        return None
    return row if calc.corroborates(row, premise, prefix=prefix) else None


def _measurement(alternative, field, operand, ctx):
    prefix = re.escape(alternative["name"]) + r"[ \t]*::[ \t]*" + re.escape(field) + r"[ \t]*=[ \t]*"
    return _grounded_operand(operand, ctx, prefix=prefix)


def _comparison(alternative, row, binding, ctx):
    match = BOUND.match(row["text"])
    if not binding or not match or row.get("modality") == "FORBIDDEN":
        return None
    op, bound = binding["op"], binding["right"]
    if COMPARISONS[op] != match["op"] or bound["premise"] != f"row/{row['id']}":
        return None
    left = _measurement(alternative, match["field"].strip(), binding["left"], ctx)
    right = _grounded_operand(bound, ctx, prefix=re.escape(match[0]))
    if left is None or right is None or left["unit"] != right["unit"]:
        return None
    return [op, [left["low"], left["high"]], [right["low"], right["high"]]]


def constraint_matrix(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    alternatives = _by_id(output["alternatives"])
    cells = {cell["alternative"]: cell for cell in output["matrix"]["alternatives"]}
    # Deliverable acceptance is not itself a candidate property unless it states a bound.
    hard = _by_id([row for row in hard_rows(ctx)
                   if row["id"][0] != "A" or BOUND.match(row["text"])])
    soft = _by_id(soft_rows(ctx))
    if set(cells) != set(alternatives) or len(cells) != len(output["matrix"]["alternatives"]):
        problems.append(problem("alternatives-feasible", "matrix-coverage", "$", "Give one matrix row for every alternative."))
    metrics = {}
    names = {a["name"] for a in alternatives.values()}
    if len(alternatives) != len(output["alternatives"]) or len(names) != len(alternatives):
        problems.append(problem("alternatives-feasible", "duplicate-candidate", "$", "Give each alternative a unique ID and name."))
    for item in output["tradeoffs"]:
        key = (item["alternative"], item["preference"])
        if key in metrics or key[0] not in alternatives or key[1] not in soft:
            problems.append(problem("tradeoffs-complete", "invalid-tradeoff", "/".join(key), "Use each confirmed preference once per named alternative."))
            continue
        preference = PREFERENCE.fullmatch(soft[key[1]]["text"])
        if preference is None:
            metrics[key] = None
            continue
        metric = _measurement(alternatives[key[0]], preference[2].strip(), item.get("metric"), ctx)
        if metric is None:
            metrics[key] = None
        elif preference[1].casefold() in {"minimize", "минимизировать"}:
            metrics[key] = [metric["low"], metric["high"], metric["unit"]]
        else:
            metrics[key] = [-metric["high"], -metric["low"], metric["unit"]]

    options = []
    for key in alternatives:
        entries = cells.get(key, {}).get("constraints", [])
        bindings = {c["constraint"]: c.get("comparison") for c in entries}
        if len(entries) != len(bindings) or set(bindings) != set(hard):
            problems.append(problem("alternatives-feasible", "constraint-coverage", key, "Give one entry for every confirmed hard constraint."))
        for pref in soft:
            if (key, pref) not in metrics:
                problems.append(problem("tradeoffs-complete", "tradeoff-missing", f"{key}/{pref}", "No comparison for the confirmed preference."))
        options.append({
            "id": key,
            "constraints": [_comparison(alternatives[key], row, bindings.get(ref), ctx) for ref, row in hard.items()],
            "metrics": [metrics.get((key, pref)) for pref in soft],
        })
    effects = infer.solve(options)
    effects["constraint_ids"] = list(hard)
    effects["preference_ids"] = list(soft)
    effects["solver_inputs"] = options
    return problems, effects


def necessity(output: dict, ctx, check: str, items: str) -> tuple[list, dict]:
    problems = []
    if items == "components":
        for alternative in output["alternatives"]:
            names = [c["name"] for c in alternative["components"]]
            for name in sorted({n for n in names if names.count(n) > 1}):
                problems.append(problem(check, "duplicate-component", f"{alternative['id']}/{name}", "A component is listed twice"))
            if not alternative["components"]:
                problems.append(problem(check, "components-unlisted", alternative["id"], "An alternative lists no components, so nothing can be tested for necessity"))
    else:
        for change in output["changes"]:
            try:
                record = ctx.resolve(change["artifact"])
            except KeyError:
                record = None
            if not record or record["kind"] != "artifact" or record["verification"] != "OBSERVED":
                problems.append(problem(check, "artifact-missing", change["artifact"], "A change must cite a recorded artifact with its digest"))
    return problems, {}


def calculation(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    if output["formula"]["status"] == "MISSING" or output["formula"]["operation"] is None:
        return [problem("calculation-executed", "formula-missing", output["question"]["text"], "No established formula was supplied for this question")], {"investigate": True}
    try:
        typed = calc.normalize(output["inputs"])
    except calc.CalcError as exc:
        return [problem("calculation-executed", "inputs-invalid", "$", str(exc))], {}
    for row in typed:
        record = ctx.resolve(row["premise"]) if row["premise"] is not None else None
        if record is not None and calc.corroborates(row, record):
            continue
        if not row["conditional"] or row["origin"] == "MEASURED":
            problems.append(problem(
                "inputs-provenanced", "operand-not-corroborated", row["name"],
                "The value and unit must occur in checked evidence or stay conditional and unmeasured.",
            ))
    if problems:
        return problems, {}
    try:
        result = calc.calculate(output["formula"]["operation"], typed)
    except calc.CalcError as exc:
        return [problem("calculation-executed", "calculation-rejected", "$", str(exc))], {}
    return [], {"calculation": result}


def obstacles(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    known = set()
    for obstacle in output["obstacles"]:
        known.add(obstacle["id"])
        if obstacle["goal"] not in ctx.rows:
            problems.append(problem("obstacles-identified", "goal-unknown", obstacle["id"], "An obstacle cites a row that is not in the contract"))
    accepted = {a["obstacle"] for a in ctx.answers if a.get("kind") == "accept_residual_risk"}
    for mitigation in output["mitigations"] + output["residual"]:
        if mitigation["obstacle"] not in known:
            problems.append(problem("mitigations-or-residual", "obstacle-unknown", mitigation["obstacle"], "A mitigation or residual risk cites an undefined obstacle"))
    for obstacle in output["obstacles"]:
        if not obstacle["material"]:
            continue
        mitigations = [m for m in output["mitigations"] if m["obstacle"] == obstacle["id"] and m["new_obligation"].strip()]
        residual = [r for r in output["residual"] if r["obstacle"] == obstacle["id"]]
        if not mitigations and not residual:
            problems.append(problem("mitigations-or-residual", "material-obstacle-open", obstacle["id"], "A material obstacle has neither a mitigation nor a residual risk"))
    for residual in output["residual"]:
        if residual["accepted_by_user"] and residual["obstacle"] not in accepted:
            problems.append(problem("mitigations-or-residual", "risk-not-accepted", residual["obstacle"], "Only the owner can accept a residual risk; no such answer exists"))
    return problems, {}


def recovery(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    operations = _by_id(output["operations"])
    for mode in output["failure_modes"]:
        if mode["operation"] not in operations:
            problems.append(problem("failure-modes-covered", "operation-unknown", mode["id"], "A failure mode cites an undefined operation"))
    for key, operation in operations.items():
        if operation["mutation"] == "PERSISTENT" and not any(m["operation"] == key for m in output["failure_modes"]):
            problems.append(problem("failure-modes-covered", "persistent-operation-uncovered", key, "A persistent operation has no failure mode"))
    for mode in output["failure_modes"]:
        if not any(r["failure"] == mode["id"] for r in output["recovery"]):
            problems.append(problem("recovery-specified", "recovery-missing", mode["id"], "A failure mode has no recovery action"))
    for entry in output["recovery"]:
        if entry["failure"] not in {m["id"] for m in output["failure_modes"]}:
            problems.append(problem("recovery-specified", "failure-unknown", entry["failure"], "A recovery action cites an undefined failure mode"))
    return problems, {}


def usability(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    for measure in output["measures"]:
        if measure["evidence_kind"] == "USER_STUDY":
            if not _checked(ctx, measure["evidence"], measure["measure"], problems, "measures-honest"):
                problems.append(problem("measures-honest", "study-without-observations", measure["measure"], "A user-study measure needs observed records of that study"))
        elif measure["evidence_kind"] == "NONE" and measure["evidence"] is not None:
            problems.append(problem("measures-honest", "evidence-kind-mismatch", measure["measure"], "A measure without evidence cannot cite a record"))
    return problems, {}


def progression(output: dict, ctx) -> tuple[list, dict]:
    problems = []
    parents = {parent for refinement in output["refinements"] for parent in refinement["parents"]}
    needed = _rows(ctx, "G") + _rows(ctx, "B", {"REQUIRED"})
    for row in needed:
        if row["id"] not in parents:
            problems.append(problem("refinements-traced", "decomposition-row-uncovered", row["id"],
                                    "A confirmed outcome or required behavior needs a traced refinement."))
    covered = {a["row"] for a in output["acceptance"]}
    for row in (r["id"] for r in _rows(ctx, "A")):
        if row not in covered:
            problems.append(problem("acceptance-criteria", "acceptance-row-uncovered", row, "An acceptance row has no verification criterion"))
    return problems, {}


def implementation(output: dict, ctx) -> tuple[list, dict]:
    problems, covered = [], set()
    if not ctx.of_kind("artifact"):
        problems.append(problem("acceptance-executed", "no-artifact", "$", "No artifact was recorded for this run; a plan is not an implementation"))
    for test in output["tests"]:
        try:
            record = ctx.resolve(test["verification"])
        except KeyError:
            record = None
        if record is None or record["kind"] != "verification" or not ctx.fresh(record):
            problems.append(problem("acceptance-executed", "test-not-fresh", test["verification"], "The cited check did not pass on the artifact bytes that exist now"))
            continue
        observed = set(record["payload"]["criteria"])
        if not set(test["covers"]) <= observed:
            problems.append(problem("acceptance-executed", "claim-exceeds-executed-check", test["verification"],
                                    "The executed check did not cover every row claimed by the model."))
        covered.update(observed.intersection(test["covers"]))
    for row in (r["id"] for r in _rows(ctx, "A")):
        if row not in covered:
            problems.append(problem("acceptance-executed", "acceptance-row-untested", row, "No passing executed check covers this acceptance row"))
    return problems, {}


VALIDATORS = {
    "exact-excerpt-v1": exact_excerpt,
    "search-plan-v1": search_plan,
    "question-coverage-v1": question_coverage,
    "framing-v1": framing,
    "constraints-v1": constraints,
    "constraint-matrix-v1": constraint_matrix,
    "necessity-v1": necessity,
    "calculation-v1": calculation,
    "obstacles-v1": obstacles,
    "recovery-v1": recovery,
    "usability-v1": usability,
    "progression-v1": progression,
    "implementation-v1": implementation,
}
GENERIC = {"output-schema-v1", "references-v1"}
