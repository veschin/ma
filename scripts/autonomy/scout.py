"""Read-only capability report. Every field holds a value or null with a reason."""
from __future__ import annotations

import importlib.metadata
import os
import shutil
import subprocess
import sys

from . import engine, gold, infer, yamlx
from .store import PACKAGE, SCHEMA, Unavailable

PACKAGES = ("psycopg", "PyYAML", "jsonschema")


def found(value) -> dict:
    return {"value": value, "reason": None}


def missing(reason: str) -> dict:
    return {"value": None, "reason": reason}


def _version(binary: str) -> str | None:
    path = shutil.which(binary)
    if not path:
        return None
    try:
        done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=8, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return (done.stdout or done.stderr).strip().splitlines()[0]


def database() -> dict:
    try:
        import psycopg
    except ImportError:
        return missing("Psycopg is unavailable; PostgreSQL access was not verified")
    dsn = os.environ.get("METACOGNITIVE_DSN", "")
    if not dsn:
        return missing("METACOGNITIVE_DSN is not set")
    try:
        with psycopg.connect(dsn, connect_timeout=4) as conn:
            conn.read_only = True
            row = conn.execute(
                "SELECT current_setting('server_version'), current_user, to_regnamespace(%s) IS NOT NULL, "
                "(SELECT count(*) FROM information_schema.tables WHERE table_schema = %s)", (SCHEMA, SCHEMA)
            ).fetchone()
    except psycopg.Error as exc:
        return missing(f"Read-only PostgreSQL probe failed ({type(exc).__name__})")
    return found({"server_version": row[0], "role": row[1], "schema_present": row[2], "tables": row[3]})


def capabilities() -> dict:
    pipeline = yamlx.load((PACKAGE / "pipeline.yaml").read_text(encoding="utf-8"))
    try:
        catalogue = gold.load()
        catalogue_state = found({"id": catalogue["id"], "version": catalogue["version"], "status": catalogue["status"],
                                 "content_hash": catalogue["content_hash"], "approved": catalogue["approved"],
                                 "methods": len(catalogue["methods"])})
    except (gold.CatalogueError, yamlx.Invalid, OSError) as exc:
        catalogue_state = missing(f"The catalogue does not load: {exc}")
    prolog = infer.version()
    return {
        "omp": found(_version("omp")) if _version("omp") else missing("omp is not on PATH"),
        "chatgpt": found({"access": "omp -p --no-tools", "model": pipeline["chatgpt"]["model"],
                          "live_call_verified": False}),
        "jev": found({"access": "jev_consult, a command mounted in the OMP session shell",
                      "channel": "session pipeline into `ma jev`",
                      "key_env_present": bool(os.environ.get("TYPESAFE_API_KEY") or os.environ.get("TYPESAFE_API_KEY_COMMAND"))}),
        "search": found({"session_tool": "web_search", "runner_read": "omp read"}),
        "context7": found(_version("ctx7")) if _version("ctx7") else missing("ctx7 is not on PATH"),
        "postgresql": database(),
        "prolog": found(prolog) if prolog else missing("SWI-Prolog is unavailable; set METACOGNITIVE_SWIPL or install it"),
        "confirmation": found({"boundary": "OMP ask tool, relayed by the session agent", "attested": False}),
        "completion_hook": missing(
            "No host extension is configured; use the final check in SKILL.md"
        ),
        "execution": found({"python": sys.version.split()[0], "venv": sys.prefix != sys.base_prefix,
                            "workdir": os.getcwd(), "session_id": os.environ.get("PI_SESSION_ID")}),
        "catalogue": catalogue_state,
        "dependencies": {name: (found(importlib.metadata.version(name)) if any(
            d.metadata["Name"] and d.metadata["Name"].lower() == name.lower() for d in importlib.metadata.distributions())
            else missing(f"{name} is not installed")) for name in PACKAGES},
    }
