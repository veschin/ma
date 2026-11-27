"""Adapters to existing OMP facilities: the ChatGPT one-shot, the read tool and Jev output.

Nothing here invents an endpoint. ChatGPT is reached through ``omp -p`` with every tool
and context injection disabled, sources through ``omp read``, and Jev only through its
mounted ``jev_consult`` command, whose raw output the session pipes into the runner.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .store import Unavailable

MAX_OUTPUT = 128 * 1024
MAX_SOURCE = 256 * 1024
MAX_JEV = 16_000
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|authorization|private[_-]?key)"
    r"\s*['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9_\-./+=]{8,}"
)
_SECRET_TOKEN = re.compile(
    r"\b(sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"xox[baprs]-[A-Za-z0-9\-]{10,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{10,})"
)


def scrub(text: str) -> tuple[str, int]:
    """Remove credential-like material before text leaves for a cloud model."""
    count = 0

    def replace(_match):
        nonlocal count
        count += 1
        return "[redacted]"

    cleaned = _SECRET_ASSIGNMENT.sub(replace, text)
    cleaned = _SECRET_TOKEN.sub(replace, cleaned)
    return cleaned, count


def omp_bin() -> str:
    binary = os.environ.get("METACOGNITIVE_OMP") or shutil.which("omp") or ""
    if not binary or not os.access(binary, os.X_OK):
        raise Unavailable("omp executable is not available")
    return binary


def chatgpt(system: str, user: str, *, model: str, thinking: str = "low", max_time: int = 150) -> dict:
    """One bounded model call. Returns the answer text with usage or an honest error."""
    binary = omp_bin()
    user_text, redacted = scrub(user)
    system_text, _ = scrub(system)
    started = time.monotonic()
    result = {
        "tool": "omp -p", "model": model, "thinking": thinking,
        "redacted_fragments": redacted, "ok": False, "text": None,
    }
    with tempfile.TemporaryDirectory(prefix="ma-model-") as directory:
        prompt = Path(directory) / "prompt.md"
        prompt.write_text(user_text, encoding="utf-8")
        rules = Path(directory) / "system.md"
        rules.write_text(system_text, encoding="utf-8")
        argv = [
            binary, "-p", "--mode", "json", "--no-tools", "--no-skills", "--no-rules",
            "--no-extensions", "--no-session", "--no-lsp", "--no-title", "--thinking", thinking,
            "--model", model, "--cwd", directory, "--max-time", str(max_time),
            "--system-prompt", str(rules), "@" + str(prompt),
        ]
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, timeout=max_time + 30,
                stdin=subprocess.DEVNULL, cwd=directory,
            )
        except subprocess.TimeoutExpired:
            result["error"] = f"model call exceeded {max_time + 30} s"
            result["elapsed_s"] = round(time.monotonic() - started, 1)
            return result
    tail, _ = scrub(done.stderr[-600:])
    result["exit"] = done.returncode
    result["elapsed_s"] = round(time.monotonic() - started, 1)
    answer = None
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "message_end" and event.get("message", {}).get("role") == "assistant":
            message = event["message"]
            answer = message
    if answer is None or answer.get("stopReason") not in {"stop", "end_turn", "stop_sequence"}:
        result["error"] = "The model returned no final answer" + (f"; stderr: {tail}" if tail else "")
        if answer is not None:
            result["stop_reason"] = answer.get("stopReason")
        return result
    text = "\n".join(
        part["text"] for part in answer.get("content", []) if part.get("type") == "text"
    ).strip()
    if not text or len(text.encode("utf-8")) > MAX_OUTPUT:
        result["error"] = "The model answer is empty or exceeds the output limit"
        return result
    usage = answer.get("usage") or {}
    result.update(
        ok=True, text=text, provider=answer.get("provider"), model=answer.get("model"),
        stop_reason=answer.get("stopReason"),
        usage={
            "input_tokens": usage.get("input"), "output_tokens": usage.get("output"),
            "total_tokens": usage.get("totalTokens"),
            "cost_usd": (usage.get("cost") or {}).get("total"),
            "premium_requests": usage.get("premiumRequests"),
        },
    )
    return result


def source_uri(value: str) -> str:
    """Accept only a public web URL without embedded credentials."""
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("Expected a web source URL without whitespace")
    uri = urlsplit(value)
    if uri.scheme not in {"https", "http"} or not uri.hostname or uri.username is not None or uri.password is not None:
        raise ValueError("Expected a public web source URL without credentials")
    return urlunsplit((uri.scheme, uri.netloc.lower(), uri.path or "/", uri.query, ""))


def omp_read(url: str, *, timeout: int = 90) -> dict:
    """Retrieve one document through the OMP read tool; never through the model."""
    binary = omp_bin()
    target = source_uri(url)
    started = time.monotonic()
    try:
        done = subprocess.run(
            [binary, "read", target], capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "uri": target, "error": f"read exceeded {timeout} s"}
    head, separator, body = done.stdout.partition("\n---\n")
    method = re.search(r"^Method: (\S+)", head, re.M)
    notes = re.search(r"^Notes: (.*)$", head, re.M)
    outcome = {
        "tool": "omp read", "uri": target, "exit": done.returncode,
        "method": method[1] if method else None,
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    if not separator or done.returncode != 0 or outcome["method"] in {None, "failed"}:
        outcome["ok"] = False
        outcome["error"] = (notes[1] if notes else "The read tool returned no document text")[:300]
        return outcome
    text = body.lstrip("\n")
    if not text or len(text.encode("utf-8")) > MAX_SOURCE:
        outcome["ok"] = False
        outcome["error"] = "The document is empty or exceeds the retrieval limit"
        return outcome
    outcome.update(ok=True, text=text, content_type=(re.search(r"^Content-Type: (\S+)", head, re.M) or [None, None])[1])
    return outcome


def jev_command(params: dict) -> str:
    """The exact mounted command for one consultation; the session runs it in its shell."""
    payload = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    return "jev_consult -j '" + payload.replace("'", "'\\''") + "'"


_CONSULT = re.compile(r"^Consult \((choice|boolean|score)\): (.*)$")
_RESULT = re.compile(r"^Jev result: (result-\d+)$")

_NUMBER = r"([0-9]+(?:\.[0-9]+)?)"

def parse_jev(text: str, *, mode: str, alternatives: list[str] | None = None) -> dict:
    """Parse raw ``jev_consult`` output. Anything unrecognised is an error, never a verdict."""
    if not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > MAX_JEV:
        return {"ok": False, "class": "malformed", "error": "Expected bounded Jev output"}
    lines = [line.strip() for line in text.strip().splitlines()]
    result_id = next((m[1] for line in lines if (m := _RESULT.fullmatch(line))), None)
    consult = next((m for line in lines if (m := _CONSULT.match(line))), None)
    category = (
        "inconclusive" if re.search(r"Class: inconclusive", text)
        else "invalid" if re.search(r"Class: invalid input", text)
        else "stale" if re.search(r"Class: stale", text)
        else None
    )
    if not result_id or not consult or consult[1] != mode:
        return {"ok": False, "class": category or "malformed", "result_id": result_id, "raw": text[:4000]}
    kind, rest = consult[1], consult[2]
    answer = confidence = probability = None
    if kind == "choice":
        answer = rest.split(" - ", 1)[0].strip()
        found = re.search(r"\(confidence " + _NUMBER + r"\)", rest)
        confidence = float(found[1]) if found else None
        if alternatives is not None and answer not in alternatives:
            answer, category = None, category or "unknown_alternative"
    elif kind == "boolean":
        answer = rest.split(" - ", 1)[0].strip().lower()
        found = re.search(r"probability of yes " + _NUMBER, rest)
        probability = float(found[1]) if found else None
        if answer not in {"yes", "no"}:
            answer = None
    else:
        try:
            answer = float(rest.split(" - ", 1)[0])
        except ValueError:
            answer = None
        found = re.search(r"\(confidence " + _NUMBER + r"\)", rest)
        confidence = float(found[1]) if found else None
    return {
        "ok": category is None and answer is not None, "result_id": result_id, "mode": mode,
        "answer": answer, "confidence": confidence, "probability_of_yes": probability,
        "class": category, "raw": text[:4000],
    }
