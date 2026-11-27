"""Bridge to SWI-Prolog: typed facts in, derived matrix and obligations out."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .store import PACKAGE, Unavailable

RULES = PACKAGE / "rules/infer.pl"
MAX_METHODS = 32
MAX_FACTS = 256
DISPOSITIONS = ("ACTIVE", "NOT_APPLICABLE", "PENDING_CHECK")
XDG_SWIPL = Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")
) / "metacognitive-autonomy/swi-prolog"


def locate() -> tuple[str, dict] | None:
    """Return ``(executable, extra environment)`` for a usable SWI-Prolog."""
    chosen = os.environ.get("METACOGNITIVE_SWIPL", "")
    candidates = [chosen] if chosen else [shutil.which("swipl") or "", str(XDG_SWIPL / "usr/bin/swipl")]
    for candidate in candidates:
        if candidate and os.access(candidate, os.X_OK):
            libs = sorted(Path(candidate).parents[1].glob("lib/swipl/lib/*/libswipl.so*"))
            if Path(candidate).parents[1].name == "swi-prolog" or not libs:
                return candidate, {}
            return candidate, {"LD_LIBRARY_PATH": str(libs[0].parent)}
    return None


def version() -> str | None:
    found = locate()
    if not found:
        return None
    try:
        done = subprocess.run(
            [found[0], "--version"], capture_output=True, text=True, timeout=5, env={**os.environ, **found[1]}
        )
        return (done.stdout or done.stderr).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _run(payload: dict) -> dict:
    found = locate()
    if not found:
        raise Unavailable("SWI-Prolog is unavailable; inference cannot run")
    try:
        done = subprocess.run(
            [found[0], "-q", "-f", "none", "-s", str(RULES)],
            input=json.dumps(payload, allow_nan=False),
            capture_output=True, text=True, timeout=10,
            env={**os.environ, **found[1]}, check=True,
        )
        return json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise ValueError("SWI-Prolog inference failed") from exc


def solve(options: list[dict]) -> dict:
    """Return feasibility and undominated alternatives for already grounded data."""
    result = _run({"options": options})
    verdicts = {row["id"]: row["state"] for row in result["verdicts"]}
    frontier = result["frontier"]
    if set(verdicts) != {row["id"] for row in options} or any(
        verdicts.get(key) != "FEASIBLE" for key in frontier
    ):
        raise ValueError("SWI-Prolog returned an inconsistent feasible frontier")
    return {"verdicts": verdicts, "frontier": frontier}


def infer(mode: str, methods: list[dict], facts: list[dict], priorities: list[list[str]]) -> dict:
    """Run the reviewed rules over the accepted snapshot."""
    if mode not in {"RESEARCH", "ANALYSIS", "DEVELOPMENT"} or not methods or len(methods) > MAX_METHODS:
        raise ValueError("Invalid inference snapshot")
    if len(facts) > MAX_FACTS:
        raise ValueError("Inference snapshot has too many facts")
    known_rules = {m["activation_rule_id"] for m in methods}
    for fact in facts:
        if (
            set(fact) != {"id", "rule", "value"}
            or not isinstance(fact["id"], str)
            or fact["rule"] not in known_rules
            or fact["value"] not in {"TRUE", "FALSE", "UNKNOWN"}
        ):
            raise ValueError("Unknown typed applicability fact")
    payload = [
        {
            "id": m["id"],
            "required_modes": m["required_modes"],
            "activation_rule_id": m["activation_rule_id"],
            "dependencies": m["dependencies"],
            "checks": [{"id": c["id"]} for c in m["checks"]],
        }
        for m in methods
    ]
    result = _run({"mode": mode, "methods": payload, "facts": facts, "priorities": priorities})
    ids = [m["id"] for m in payload]
    matrix = result["matrix"]
    if sorted(row["method"] for row in matrix) != sorted(ids) or any(
        row["disposition"] not in DISPOSITIONS for row in matrix
    ):
        raise ValueError("SWI-Prolog returned an incomplete activation matrix")
    if sorted(result["order"]) != sorted(r["method"] for r in matrix if r["disposition"] == "ACTIVE"):
        raise ValueError("SWI-Prolog returned an inconsistent dependency order")
    return result
