"""SWI-Prolog activation and obligation inference over the packaged catalogue."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from autonomy import gold, infer  # noqa: E402

FLOORS = {
    "RESEARCH": {"research-protocol", "evidence-extraction", "research-synthesis"},
    "ANALYSIS": {"research-protocol", "evidence-extraction", "research-synthesis", "problem-framing", "constraint-preference-analysis"},
    "DEVELOPMENT": {"research-protocol", "evidence-extraction", "research-synthesis", "problem-framing",
                    "constraint-preference-analysis", "requirement-progression", "implementation-validation"},
}
# Methods governed by a positive applicability fact in every mode, plus the one that is a
# DEVELOPMENT floor and an optional method of ANALYSIS ("a specification is the output").
OPTIONAL = {"alternative-tradeoff-analysis", "quantitative-analysis", "obstacle-analysis",
            "failure-recovery-analysis", "usability-analysis"}
MODES = ("RESEARCH", "ANALYSIS", "DEVELOPMENT")


def fact(rule, value, id_=None):
    return {"id": id_ or f"fact/{rule}", "rule": rule, "value": value}


def pending(mode):
    return OPTIONAL | ({"requirement-progression"} if mode != "DEVELOPMENT" else set())


class ModeFloors(unittest.TestCase):
    def setUp(self):
        self.methods = list(gold.load()["methods"])
        self.by_id = {m["id"]: m for m in self.methods}

    def infer(self, mode, facts=(), priorities=()):
        return infer.infer(mode, self.methods, list(facts), [list(p) for p in priorities])

    def test_exactly_three_modes_with_transitive_floors(self):
        for mode in MODES:
            with self.subTest(mode):
                result = self.infer(mode)
                matrix = {row["method"]: row for row in result["matrix"]}
                self.assertEqual(set(matrix), set(self.by_id))
                self.assertEqual({m for m, r in matrix.items() if r["disposition"] == "ACTIVE"}, FLOORS[mode])
                self.assertEqual({m for m, r in matrix.items() if r["disposition"] == "PENDING_CHECK"}, pending(mode))
                self.assertEqual({m for m, r in matrix.items() if r["disposition"] == "NOT_APPLICABLE"},
                                 set(matrix) - FLOORS[mode] - pending(mode))
                self.assertEqual({o["method"] for o in result["obligations"]}, FLOORS[mode])
                self.assertEqual(sorted(result["order"]), sorted(FLOORS[mode]))
                self.assertEqual(result, self.infer(mode))
        for bogus in ("SIZING", "deployment", ""):
            with self.subTest(bogus), self.assertRaises(ValueError):
                self.infer(bogus)

    def test_every_active_row_names_the_rule_that_activated_it(self):
        for mode in MODES:
            matrix = {r["method"]: r for r in self.infer(mode)["matrix"]}
            for method, row in matrix.items():
                expected = "mode-floor" if method in FLOORS[mode] else self.by_id[method]["activation_rule_id"]
                self.assertEqual(row["rule"], expected, f"{mode}: {method}")

    def test_the_schedule_places_every_method_after_its_dependencies(self):
        for mode in MODES:
            result = self.infer(mode, [fact("material-decision", "TRUE"), fact("persistent-mutation", "TRUE")])
            position = {m: i for i, m in enumerate(result["order"])}
            for method in result["order"]:
                for dep in self.by_id[method]["dependencies"]:
                    self.assertLess(position[dep], position[method], f"{dep} must precede {method}")


class Applicability(unittest.TestCase):
    def setUp(self):
        self.methods = list(gold.load()["methods"])
        self.by_id = {m["id"]: m for m in self.methods}

    def infer(self, facts=(), priorities=()):
        return infer.infer("RESEARCH", self.methods, list(facts), [list(p) for p in priorities])

    def matrix(self, facts=()):
        return {row["method"]: row for row in self.infer(facts)["matrix"]}

    def test_without_a_fact_an_optional_method_stays_pending_never_false(self):
        matrix = self.matrix()
        for method in OPTIONAL:
            self.assertEqual((matrix[method]["disposition"], matrix[method]["premises"]), ("PENDING_CHECK", []))

    def test_a_typed_fact_activates_a_method_and_creates_its_obligations(self):
        before = self.infer()
        after = self.infer([fact("persistent-mutation", "TRUE", "fact/mutation")])
        self.assertEqual(next(r for r in after["matrix"] if r["method"] == "failure-recovery-analysis"),
                         {"method": "failure-recovery-analysis", "disposition": "ACTIVE",
                          "rule": "persistent-mutation", "premises": ["fact/mutation"]})
        checks = sorted(c["id"] for c in self.by_id["failure-recovery-analysis"]["checks"])
        new = [o for o in after["obligations"] if o["method"] == "failure-recovery-analysis"]
        self.assertEqual(sorted(o["check"] for o in new), checks)
        self.assertTrue(all(o["premises"] == ["fact/mutation"] and o["rule"] == "persistent-mutation" for o in new))
        self.assertTrue(all(o["method"] != "failure-recovery-analysis" for o in before["obligations"]))
        self.assertIn("failure-recovery-analysis", after["order"])

    def test_activation_closes_over_dependencies_and_unsatisfied_gates_stay_visible(self):
        result = self.infer([fact("material-decision", "TRUE", "fact/decision")])
        matrix = {r["method"]: r for r in result["matrix"]}
        self.assertEqual(matrix["alternative-tradeoff-analysis"]["premises"], ["fact/decision"])
        for dep in self.by_id["alternative-tradeoff-analysis"]["dependencies"]:
            self.assertEqual((matrix[dep]["disposition"], matrix[dep]["rule"]), ("ACTIVE", "required-dependency"))
        self.assertIn("failure-recovery-analysis", [m for m, r in matrix.items() if r["disposition"] == "PENDING_CHECK"])

    def test_false_needs_a_positive_fact_and_unknown_is_not_false(self):
        matrix = self.matrix([fact("human-interaction", "FALSE", "fact/no-ui"), fact("quantitative-question", "UNKNOWN")])
        self.assertEqual(matrix["usability-analysis"], {"method": "usability-analysis", "disposition": "NOT_APPLICABLE",
                                                        "rule": "human-interaction", "premises": ["fact/no-ui"]})
        self.assertEqual(matrix["quantitative-analysis"]["disposition"], "PENDING_CHECK")

    def test_unknown_rules_and_values_are_refused_before_any_rule_runs(self):
        for bad in (fact("made-up-rule", "TRUE"), fact("goal-obstacle", "YES"), fact("goal-obstacle", "true"),
                    {"id": "x", "rule": "goal-obstacle", "value": "TRUE", "approved": True}):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.infer([bad])

    def test_identifiers_are_passed_as_data_and_never_prolog_source(self):
        baseline = self.infer()
        hostile_id = '").\nassertz(mode_inheritance("RESEARCH","DEVELOPMENT")). halt. %'
        hostile = self.infer([fact("goal-obstacle", "TRUE", hostile_id)])
        self.assertEqual([r for r in hostile["matrix"] if r["method"] != "obstacle-analysis"],
                         [r for r in baseline["matrix"] if r["method"] != "obstacle-analysis"])
        self.assertEqual(next(r for r in hostile["matrix"] if r["method"] == "obstacle-analysis"),
                         {"method": "obstacle-analysis", "disposition": "ACTIVE", "rule": "goal-obstacle",
                          "premises": [hostile_id]})


class Priorities(unittest.TestCase):
    def setUp(self):
        self.methods = list(gold.load()["methods"])

    def test_outranks_is_transitive_and_a_cycle_is_reported(self):
        result = infer.infer("ANALYSIS", self.methods, [], [["P1", "P2"], ["P2", "P3"]])
        self.assertEqual(result["outranks"], [["P1", "P2"], ["P1", "P3"], ["P2", "P3"]])
        self.assertEqual(result["priority_cycles"], [])
        result = infer.infer("ANALYSIS", self.methods, [], [["P1", "P2"], ["P2", "P1"]])
        self.assertEqual(result["priority_cycles"], ["P1", "P2"])
        result = infer.infer("ANALYSIS", self.methods, [], [])
        self.assertEqual((result["outranks"], result["priority_cycles"]), ([], []))


if __name__ == "__main__":
    unittest.main()
