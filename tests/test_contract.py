"""Human Gold grammar: deterministic round-trip and the inputs the parser must refuse."""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from autonomy import contract  # noqa: E402
from autonomy.contract import FormError  # noqa: E402


def base_rows(mode, text="A valid value."):
    """One valid row for every section of the mode, built from the grammar's own metadata."""
    g = contract.grammar()
    rows = []
    for prefix in g.order(mode):
        row = {"id": f"{prefix}1", "origin": "PROPOSED", "text": text}
        if g.sections[prefix]["modality"] == "required":
            row["modality"] = "PREFERRED"
        rows.append(row)
    return rows


def with_row(rows, row_id, **fields):
    row = next(r for r in rows if r["id"] == row_id)
    row.update(fields)
    return rows


class RoundTrip(unittest.TestCase):
    def test_render_and_parse_preserve_ids_modalities_origins_and_unicode(self):
        rows = base_rows("ANALYSIS")
        with_row(rows, "G1", origin="EXPLICIT",
                 text="Сравнить подходы \u2014 \u00abподход А\u00bb vs approach B; café/naïve; 🙂; combining e\u0301")
        rows.append({"id": "R2", "origin": "USER_EDITED", "text": "Do not touch the database", "modality": "FORBIDDEN"})
        rows.append({"id": "P2", "origin": "EXPLICIT", "text": "Prefer the simplest adequate option", "modality": "PREFERRED"})
        markdown = contract.render("ANALYSIS", rows)
        mode, locale, parsed = contract.parse(markdown)
        self.assertEqual((mode, locale), ("ANALYSIS", "en"))
        self.assertEqual(parsed, contract.sort_rows(rows))
        self.assertEqual(parsed[0]["text"], "Сравнить подходы \u2014 \u00abподход А\u00bb vs approach B; café/naïve; 🙂; combining e\u0301")
        self.assertEqual(contract.render(mode, parsed, locale), markdown)

    def test_russian_display_labels_leave_ids_and_enum_tokens_unchanged(self):
        rows = base_rows("DEVELOPMENT")
        markdown = contract.render("DEVELOPMENT", rows, "ru")
        mode, locale, parsed = contract.parse(markdown)
        self.assertEqual((mode, locale), ("DEVELOPMENT", "ru"))
        self.assertEqual(parsed, contract.sort_rows(rows))
        self.assertIn("- R1 [PREFERRED] [PROPOSED]: A valid value.", markdown)
        self.assertIn("- B1 [PREFERRED] [PROPOSED]: A valid value.", markdown)
        self.assertNotIn("Boundaries", markdown)

    def test_each_mode_renders_exactly_its_own_sections(self):
        g = contract.grammar()
        for mode in contract.MODES:
            markdown = contract.render(mode, base_rows(mode))
            self.assertEqual([b.split("\n")[0][3:] for b in markdown[:-1].split("\n\n")[1:]],
                             [g.label(p, "en") for p in g.order(mode)])
        self.assertEqual(set(g.order("RESEARCH")) < set(g.order("ANALYSIS")) < set(g.order("DEVELOPMENT")), True)

    def test_digest_is_the_sha256_of_the_exact_markdown(self):
        markdown = contract.render("RESEARCH", base_rows("RESEARCH"))
        form = contract.bind("any request", markdown)
        self.assertEqual(form["digest"], hashlib.sha256(markdown.encode("utf-8")).hexdigest())
        self.assertEqual(form["template_version"], contract.grammar().version)


class ParserRefusals(unittest.TestCase):
    def refuse(self, markdown, reason):
        with self.assertRaises(FormError) as caught:
            contract.parse(markdown)
        self.assertIn(reason, str(caught.exception))

    def test_structurally_invalid_forms_are_rejected_with_a_reason(self):
        good = contract.render("ANALYSIS", base_rows("ANALYSIS"))
        outcome = next(b for b in good.split("\n\n") if b.startswith("## Outcome"))
        cases = {
            "unsupported heading": (good.replace("## Outcome", "## Scope", 1), "Unexpected headings or order"),
            "free prose after the form": (good + "\n\nSome free text\n", "Unexpected headings or blank lines"),
            "prose glued to the last row": (good + "Some free text\n", "Invalid Markdown form row"),
            "blank line inside a section": (good.replace(outcome, outcome + "\n\n", 1), "Unexpected headings or blank lines"),
            "nested list item": (good.replace(outcome, outcome + "\n  - G2 [PROPOSED]: nested", 1), "Invalid Markdown form row"),
            "row of another family in a section": (good.replace(outcome, outcome + "\n- Q2 [PROPOSED]: misplaced", 1), "Invalid Markdown form row"),
            "unknown origin token": (good.replace("[PROPOSED]", "[GUESSED]", 1), "Unknown origin"),
            "unknown modality token": (good.replace("[PREFERRED]", "[SOMETIMES]", 1), "Unknown modality"),
            "missing modality on a required-modality row": (good.replace(" [PREFERRED]", "", 1), "requires a modality"),
            "padded value": (good.replace("]: A valid value.", "]: A valid value. ", 1), "nonempty one-line value"),
            "CRLF line endings": (good.replace("\n", "\r\n"), "ending with LF"),
            "missing final newline": (good[:-1], "ending with LF"),
        }
        for name, (markdown, reason) in cases.items():
            with self.subTest(name):
                self.refuse(markdown, reason)

    def test_sections_out_of_grammar_order_are_rejected(self):
        good = contract.render("ANALYSIS", base_rows("ANALYSIS"))
        blocks = good[:-1].split("\n\n")
        context = next(i for i, b in enumerate(blocks) if b.startswith("## Context"))
        bounds = next(i for i, b in enumerate(blocks) if b.startswith("## Boundaries"))
        blocks[context], blocks[bounds] = blocks[bounds], blocks[context]
        self.refuse("\n\n".join(blocks) + "\n", "Unexpected headings or order")

    def test_duplicate_ids_unknown_modes_and_foreign_families_are_rejected(self):
        rows = base_rows("RESEARCH")
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", rows + [dict(rows[0])])
        self.assertIn("Invalid or duplicate form row ID", str(caught.exception))
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", [{"id": "B1", "origin": "PROPOSED", "text": "Change scope", "modality": "REQUIRED"}])
        self.assertIn("Row family B is not allowed in RESEARCH", str(caught.exception))
        self.refuse(contract.render("ANALYSIS", base_rows("ANALYSIS")).replace("# Task contract - ANALYSIS", "# Task contract - SUPPORT", 1), "Unsupported form mode")

    def test_rows_cannot_smuggle_fields_or_unselectable_modalities(self):
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", [{"id": "G1", "origin": "PROPOSED", "text": "x", "approved": True}])
        self.assertIn("Invalid form row fields", str(caught.exception))
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", [{"id": "R1", "origin": "USER_EDITED", "text": "x", "modality": "UNKNOWN"}])
        self.assertIn("A person can only choose", str(caught.exception))
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", [{"id": "R1", "origin": "NEEDS_CHOICE", "text": "x", "modality": "REQUIRED"}])
        self.assertIn("An unresolved row cannot assert a modality", str(caught.exception))
        with self.assertRaises(FormError) as caught:
            contract.validate_rows("RESEARCH", [{"id": "G1", "origin": "PROPOSED", "text": "x", "modality": "REQUIRED"}])
        self.assertIn("carries no modality", str(caught.exception))

    def test_a_required_section_cannot_be_empty(self):
        g = contract.grammar()
        rows = [r for r in base_rows("RESEARCH") if g.sections[r["id"][0]]["min_rows"] == 0]
        self.assertTrue(rows)
        with self.assertRaises(FormError) as caught:
            contract.render("RESEARCH", rows)
        self.assertIn("requires at least one row", str(caught.exception))


class ExplicitSpans(unittest.TestCase):
    REQUEST = "Compare psycopg2 and psycopg 3. Do not touch the database."

    def rows(self):
        return with_row(base_rows("ANALYSIS"), "G1", origin="EXPLICIT", text="Compare psycopg2 and psycopg 3.")

    def test_an_explicit_row_must_be_a_verbatim_span_with_exact_offsets(self):
        form = contract.bind(self.REQUEST, contract.render("ANALYSIS", self.rows()))
        self.assertEqual(form["spans"], {"G1": [0, 31]})
        self.assertEqual(self.REQUEST[0:31], "Compare psycopg2 and psycopg 3.")
        self.assertEqual(form["unresolved"], [])

    def test_an_invented_explicit_row_is_refused(self):
        rows = with_row(self.rows(), "G1", text="Compare psycopg2 and psycopg 3 and install the winner.")
        with self.assertRaises(FormError) as caught:
            contract.bind(self.REQUEST, contract.render("ANALYSIS", rows))
        self.assertIn("Source text does not match G1", str(caught.exception))

    def test_an_unresolved_choice_is_listed_not_treated_as_delegation(self):
        rows = with_row(self.rows(), "G1", origin="NEEDS_CHOICE", text="Which drivers should be compared?")
        form = contract.bind(self.REQUEST, contract.render("ANALYSIS", rows))
        self.assertEqual(form["unresolved"], ["G1"])


class OwnerAnswer(unittest.TestCase):
    REQUEST = "Compare psycopg2 and psycopg 3. Do not touch the database."

    def form(self, mode="ANALYSIS"):
        return contract.bind(self.REQUEST, contract.render(mode, base_rows(mode)))

    def test_edits_are_reported_and_relabelled_never_silently_repaired(self):
        mode, rows, changes = contract.apply_answer(self.form(), {
            "confirm": "yes", "G1": "Pick a driver for the new project", "C1": "",
            "R1__modality": "FORBIDDEN", "new_rows": "R2 [FORBIDDEN]: Do not restart services",
        }, self.REQUEST)
        self.assertEqual(mode, "ANALYSIS")
        self.assertEqual([c["change"] for c in changes], ["text", "removed", "modality", "added"])
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id["G1"]["origin"], "USER_EDITED")
        self.assertEqual((by_id["R1"]["modality"], by_id["R1"]["origin"]), ("FORBIDDEN", "USER_EDITED"))
        self.assertNotIn("C1", by_id)
        self.assertEqual(by_id["R2"], {"id": "R2", "origin": "USER_EDITED", "text": "Do not restart services", "modality": "FORBIDDEN"})
        self.assertEqual(contract.parse(contract.render(mode, rows))[2], rows)

    def test_an_unchanged_answer_confirms_nothing_by_itself_and_changes_nothing(self):
        form = self.form()
        mode, rows, changes = contract.apply_answer(form, {"confirm": "yes", "G1": form["rows"][0]["text"]}, self.REQUEST)
        self.assertEqual((mode, rows, changes), (form["mode"], form["rows"], []))

    def test_authority_fields_and_unknown_choices_are_refused(self):
        cases = [
            ({"approved": True}, "fields that are not part of this form"),
            ({"status": "READY"}, "fields that are not part of this form"),
            ({"X9": "injected row"}, "fields that are not part of this form"),
            ({"mode": "DEVELOPMENT"}, "Unknown mode"),
            ({"new_rows": "R3 [FORBIDDEN]: skipped a number"}, "numbered in order; next is R2"),
            ({"new_rows": "B1 [REQUIRED]: outside this mode"}, "Cannot add this row in ANALYSIS"),
            ({"new_rows": "just some text"}, "Cannot add this row in ANALYSIS"),
            ({"R1__modality": "SOMETIMES"}, "Unknown modality for R1"),
            ({"R1__modality": "UNKNOWN"}, "Unknown modality for R1"),
            ({"G1": 42}, "Expected text answers"),
        ]
        for answer, reason in cases:
            with self.subTest(answer=answer):
                with self.assertRaises(FormError) as caught:
                    contract.apply_answer(self.form(), answer, self.REQUEST)
                self.assertIn(reason, str(caught.exception))

    def test_a_mode_change_drops_rows_that_belong_to_the_old_mode_only(self):
        form = self.form("DEVELOPMENT")
        form["mode_candidates"] = ["DEVELOPMENT", "RESEARCH"]
        mode, rows, changes = contract.apply_answer(form, {"mode": "RESEARCH", "B1": ""}, self.REQUEST)
        self.assertEqual(mode, "RESEARCH")
        self.assertEqual({row["id"][0] for row in rows} <= set(contract.grammar().order("RESEARCH")), True)
        self.assertIn({"id": "mode", "change": "mode", "was": "DEVELOPMENT", "now": "RESEARCH"}, changes)
        self.assertEqual(contract.parse(contract.render(mode, rows))[0], "RESEARCH")


class AskForm(unittest.TestCase):
    def test_row_text_is_escaped_in_the_ask_form(self):
        rows = with_row(base_rows("RESEARCH"), "G1", text="<script>alert(1)</script> & \"quoted\"")
        form = contract.bind("x", contract.render("RESEARCH", rows))
        page = contract.ask_html(dict(form, mode_candidates=["RESEARCH"], notes=["<b>note</b>"]), note="<b>note</b>")
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; &quot;quoted&quot;", page)
        self.assertIn("<li>&lt;b&gt;note&lt;/b&gt;</li>", page)

    def test_the_form_shows_the_exact_revision_and_confirms_nothing_by_default(self):
        form = contract.bind("x", contract.render("RESEARCH", base_rows("RESEARCH")))
        page = contract.ask_html(dict(form, mode_candidates=["RESEARCH", "ANALYSIS"]))
        shown = form["markdown"].rstrip("\n").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        self.assertIn(shown, page)
        self.assertIn(f'<code>{form["digest"]}</code>', page)
        self.assertIn('<option value="RESEARCH" selected>', page)
        self.assertNotIn(' checked', page)
        self.assertNotIn('value="', page.split('name="digest"')[0].rsplit("<form>", 1)[0].split('type="text" name="G1"')[0])

    def test_a_confirm_only_form_echoes_the_new_digest_for_explicit_entry(self):
        form = contract.bind("x", contract.render("RESEARCH", base_rows("RESEARCH")))
        page = contract.ask_html(form, confirm_only=True, note="G1: text changed\nR1: modality changed")
        self.assertIn(f'<input type="text" name="digest" value="{form["digest"]}">', page)
        self.assertEqual(page.count("<li>"), 2)
        self.assertNotIn('name="new_rows"', page)


if __name__ == "__main__":
    unittest.main()
