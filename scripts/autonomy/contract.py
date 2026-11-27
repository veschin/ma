"""Human Gold: one canonical Markdown grammar for the three task-contract forms."""
from __future__ import annotations

import hashlib
import html
import re

from .store import PACKAGE
from . import yamlx

MODES = ("RESEARCH", "ANALYSIS", "DEVELOPMENT")
ROW = re.compile(r"- ([A-Z])([1-9][0-9]*)(?: \[([A-Z_]+)\])? \[([A-Z_]+)\]: (.+)")
ID = re.compile(r"[A-Z][1-9][0-9]*")
BREAKS = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
NEW_ROW = re.compile(r"([A-Z])([1-9][0-9]*)(?: \[([A-Z_]+)\])?: (.+)")


class FormError(ValueError):
    """The Markdown form or an answer to it violates the grammar."""


class Grammar:
    def __init__(self, data: dict):
        self.data = data
        self.sections = {s["prefix"]: s for s in data["sections"]}
        self.all_prefixes = [s["prefix"] for s in data["sections"]]
        self.locales = data["locales"]
        self.ui = data["ui"]
        self.version = data["version"]
        self.max_text = data["max_text"]

    def order(self, mode: str) -> list[str]:
        return [p for p in self.all_prefixes if mode in self.sections[p]["modes"]]

    def label(self, prefix: str, locale: str) -> str:
        return self.locales[locale]["headings"][prefix]


_grammar: Grammar | None = None


def grammar() -> Grammar:
    global _grammar
    if _grammar is None:
        _grammar = Grammar(yamlx.load((PACKAGE / "gold/user/grammar.yaml").read_text("utf-8")))
    return _grammar


def validate_rows(mode: str, rows: list[dict], *, minimum: bool = True) -> list[dict]:
    g = grammar()
    allowed = g.order(mode)
    selectable = set(g.data["selectable_modalities"])
    seen: set[str] = set()
    counts = {p: 0 for p in allowed}
    for row in rows:
        if not {"id", "origin", "text"} <= row.keys() <= {"id", "origin", "text", "modality"}:
            raise FormError("Invalid form row fields")
        key, text, origin = row["id"], row["text"], row["origin"]
        prefix = key[:1] if isinstance(key, str) else ""
        if not isinstance(key, str) or not ID.fullmatch(key) or key in seen:
            raise FormError("Invalid or duplicate form row ID")
        if prefix not in allowed:
            raise FormError(f"Row family {prefix} is not allowed in {mode}")
        if (
            not isinstance(text, str)
            or not text
            or text != text.strip()
            or len(text) > g.max_text
            or BREAKS.search(text)
        ):
            raise FormError(f"Expected a nonempty one-line value for {key}")
        if origin not in g.data["origins"]:
            raise FormError(f"Unknown origin for {key}")
        rule = g.sections[prefix]["modality"]
        modality = row.get("modality")
        if "modality" in row:
            if rule == "none":
                raise FormError(f"A {prefix} row carries no modality: {key}")
            if modality not in g.data["modalities"]:
                raise FormError(f"Unknown modality for {key}")
        elif rule == "required":
            raise FormError(f"A {prefix} row requires a modality: {key}")
        if origin == "USER_EDITED" and modality is not None and modality not in selectable:
            raise FormError(f"A person can only choose {sorted(selectable)} for {key}")
        if origin in {"UNKNOWN", "NEEDS_CHOICE"} and modality not in {None, "UNKNOWN"}:
            raise FormError(f"An unresolved row cannot assert a modality: {key}")
        seen.add(key)
        counts[prefix] += 1
    if minimum:
        for prefix in allowed:
            if counts[prefix] < g.sections[prefix]["min_rows"]:
                raise FormError(f"Section {g.label(prefix, 'en')} requires at least one row")
    return [dict(row) for row in rows]


def sort_rows(rows: list[dict]) -> list[dict]:
    g = grammar()
    return sorted(rows, key=lambda r: (g.all_prefixes.index(r["id"][0]), int(r["id"][1:])))


def render(mode: str, rows: list[dict], locale: str = "en", *, minimum: bool = True) -> str:
    g = grammar()
    if mode not in MODES or locale not in g.locales:
        raise FormError("Unknown mode or locale")
    rows = sort_rows(validate_rows(mode, rows, minimum=minimum))
    parts = [f"# {g.locales[locale]['title']} - {mode}"]
    for prefix in g.order(mode):
        lines = [f"## {g.label(prefix, locale)}"]
        for row in rows:
            if row["id"][0] == prefix:
                modality = f" [{row['modality']}]" if "modality" in row else ""
                lines.append(f"- {row['id']}{modality} [{row['origin']}]: {row['text']}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts) + "\n"


def parse(markdown: str) -> tuple[str, str, list[dict]]:
    """Return ``(mode, locale, rows)`` or raise; ``render`` of the result is ``markdown``."""
    g = grammar()
    if not isinstance(markdown, str) or not markdown.endswith("\n") or "\r" in markdown:
        raise FormError("Expected a complete Markdown form ending with LF")
    blocks = markdown[:-1].split("\n\n")
    title = blocks[0]
    locale = next(
        (k for k, v in g.locales.items() if title.startswith(f"# {v['title']} - ")), None
    )
    if locale is None:
        raise FormError("Unsupported form title")
    mode = title.partition(" - ")[2]
    if mode not in MODES:
        raise FormError("Unsupported form mode")
    order = g.order(mode)
    if len(blocks) != 1 + len(order):
        raise FormError("Unexpected headings or blank lines outside the form")
    rows = []
    for prefix, block in zip(order, blocks[1:]):
        lines = block.split("\n")
        if lines[0] != f"## {g.label(prefix, locale)}":
            raise FormError("Unexpected headings or order outside values")
        for line in lines[1:]:
            match = ROW.fullmatch(line)
            if not match or match[1] != prefix:
                raise FormError("Invalid Markdown form row")
            row = {"id": match[1] + match[2], "origin": match[4], "text": match[5]}
            if match[3]:
                row["modality"] = match[3]
            rows.append(row)
    validate_rows(mode, rows)
    if render(mode, rows, locale) != markdown:
        raise FormError("Unexpected whitespace or row order outside values")
    return mode, locale, rows


def bind(request: str, markdown: str) -> dict:
    """Parse a form and verify every explicit row is a verbatim span of the request."""
    mode, locale, rows = parse(markdown)
    spans = {}
    for row in rows:
        if row["origin"] != "EXPLICIT":
            continue
        start = request.find(row["text"]) if isinstance(request, str) else -1
        if start < 0:
            raise FormError(f"Source text does not match {row['id']}")
        spans[row["id"]] = [start, start + len(row["text"])]
    return unresolved(dict(
        mode=mode, locale=locale, markdown=markdown, rows=rows, spans=spans,
        digest=hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        template_version=grammar().version,
    ))


def unresolved(form: dict) -> dict:
    form["unresolved"] = [
        r["id"] for r in form["rows"]
        if r["origin"] == "NEEDS_CHOICE" or r.get("modality") == "UNKNOWN"
    ]
    return form


def ask_html(form: dict, *, confirm_only: bool = False, note: str = "") -> str:
    """An HTML form for the OMP ``ask`` tool that shows the exact revision."""
    g = grammar()
    ui = g.ui[form["locale"]]
    esc = lambda value: html.escape(str(value), quote=True)  # noqa: E731
    parts = [
        "<form>",
        f"<p>{esc(ui['review'])}</p>",
        f"<pre>{esc(form['markdown'])}</pre>",
        f"<p>{esc(ui['digest'])}: <code>{esc(form['digest'])}</code></p>",
    ]
    if confirm_only:
        parts.append(
            f'<label>{esc(ui["digest"])} <input type="text" name="digest" value="{esc(form["digest"])}"></label>'
        )
    if note:
        parts.append("<ul>" + "".join(f"<li>{esc(item)}</li>" for item in note.split("\n") if item) + "</ul>")
    if not confirm_only:
        choices = form.get("mode_candidates") or []
        if len(choices) > 1:
            options = "".join(
                f'<option value="{esc(m)}"{" selected" if m == form["mode"] else ""}>{esc(m)}</option>'
                for m in choices
            )
            parts.append(
                f'<label>{esc(ui["mode"])} <select name="mode">{options}</select></label>'
            )
        for row in form["rows"]:
            prefix = row["id"][0]
            caption = f'{row["id"]} · {esc(g.label(prefix, form["locale"]))}'
            field = (
                f'<input type="text" name="{row["id"]}" value="{esc(row["text"])}" '
                f'aria-label="{caption}" maxlength="{g.max_text}">'
            )
            if g.sections[prefix]["modality"] in {"required", "optional"}:
                current = row.get("modality")
                options = "".join(
                    f'<option value="{esc(m)}"{" selected" if m == current else ""}>{esc(m)}</option>'
                    for m in g.data["selectable_modalities"]
                )
                parts.append(
                    f'<label>{caption} {field} <select name="{row["id"]}__modality" '
                    f'aria-label="{row["id"]} modality">{options}</select></label>'
                )
            else:
                parts.append(f"<label>{caption} {field}</label>")
        parts.append(f"<p>{esc(ui['remove_hint'])}</p>")
        parts.append(
            f'<label>{esc(ui["new_rows"])} <textarea name="new_rows" rows="3" '
            f'aria-label="{esc(ui["new_rows"])}"></textarea></label>'
        )
    parts.append(
        f'<label><input type="checkbox" name="confirm" value="yes"> {esc(ui["confirm"])}</label>'
    )
    parts.append(
        f'<label><input type="checkbox" name="reject" value="yes"> {esc(ui["reject"])}</label>'
    )
    parts.append("</form>")
    return "\n".join(parts)


def _text(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise FormError("Expected text answers")
    return value.strip()


def apply_answer(form: dict, answer: dict, request: str) -> tuple[str, list[dict], list[dict]]:
    """Turn an ``ask`` answer into rows; report every change. Never repairs silently."""
    if not isinstance(answer, dict) or set(answer) - {
        "confirm", "reject", "mode", "new_rows", "digest",
        *[r["id"] for r in form["rows"]],
        *[f'{r["id"]}__modality' for r in form["rows"]],
    }:
        raise FormError("The answer contains fields that are not part of this form")
    mode = form["mode"]
    changes: list[dict] = []
    rows = []
    for row in form["rows"]:
        new = dict(row)
        if row["id"] in answer:
            text = _text(answer[row["id"]])
            if not text:
                changes.append({"id": row["id"], "change": "removed", "was": row["text"]})
                continue
            if text != row["text"]:
                start = request.find(text)
                new["origin"] = (
                    "EXPLICIT" if start >= 0 and row["origin"] == "EXPLICIT"
                    else "USER_EDITED"
                )
                if new["origin"] == "EXPLICIT":
                    form["spans"][row["id"]] = [start, start + len(text)]
                changes.append({"id": row["id"], "change": "text", "was": row["text"], "now": text})
                new["text"] = text
        select = row["id"] + "__modality"
        if select in answer and "modality" in row:
            value = _text(answer[select])
            if value and value != row["modality"]:
                if value not in grammar().data["selectable_modalities"]:
                    raise FormError(f"Unknown modality for {row['id']}")
                changes.append({"id": row["id"], "change": "modality", "was": row["modality"], "now": value})
                new["modality"] = value
                new["origin"] = "USER_EDITED"
        rows.append(new)
    if "mode" in answer:
        chosen = _text(answer["mode"])
        if chosen not in (form.get("mode_candidates") or [mode]):
            raise FormError("Unknown mode")
        if chosen != mode:
            mode = chosen
            changes.append({"id": "mode", "change": "mode", "was": form["mode"], "now": mode})
            kept = [r for r in rows if r["id"][0] in grammar().order(mode)]
            for row in rows:
                if row not in kept:
                    changes.append({"id": row["id"], "change": "removed_with_mode", "was": row["text"]})
            rows = kept
    added = [line.strip() for line in _text(answer.get("new_rows")).splitlines() if line.strip()]
    for line in added:
        match = NEW_ROW.fullmatch(line)
        if not match or match[1] not in grammar().order(mode):
            raise FormError(f"Cannot add this row in {mode}: {line[:80]}")
        prefix = match[1]
        number = max([int(r["id"][1:]) for r in rows if r["id"][0] == prefix] or [0]) + 1
        if int(match[2]) != number:
            raise FormError(f"New {prefix} rows are numbered in order; next is {prefix}{number}")
        row = {"id": f"{prefix}{number}", "origin": "USER_EDITED", "text": match[4]}
        if match[3]:
            row["modality"] = match[3]
        rows.append(row)
        changes.append({"id": row["id"], "change": "added", "now": row["text"]})
    return mode, sort_rows(rows), changes
