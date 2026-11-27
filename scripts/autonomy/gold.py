"""The catalogue: Human Gold grammar, LLM Gold method contracts, policy and approval.

Definitions live in the package; runs pin a snapshot. Nothing in a run can change a
definition, and any edit to a catalogue file changes the content hash, which voids a
recorded approval until the review authority signs the new revision.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from . import contract, yamlx
from .store import PACKAGE

GOLD = PACKAGE / "gold"
APPROVAL_FILE = GOLD / "approval.yaml"
RULES = PACKAGE / "rules/infer.pl"
PIPELINE = PACKAGE / "pipeline.yaml"
REQUIRED_METHODS = {
    "research-protocol", "evidence-extraction", "research-synthesis",
    "problem-framing", "constraint-preference-analysis", "alternative-tradeoff-analysis",
    "quantitative-analysis", "obstacle-analysis", "failure-recovery-analysis",
    "usability-analysis", "requirement-progression", "implementation-validation",
}
STATUSES = ("CANDIDATE", "APPROVED", "DEPRECATED")
POLICY_LIMITS = (
    "max_rounds", "max_job_attempts", "max_elapsed_seconds", "max_source_retrievals",
    "max_workers", "lease_seconds", "max_model_calls", "max_model_cost_usd",
    "max_jev_orders", "max_business_questions", "max_claims_for_semantic_review",
    "model_call_timeout_seconds",
)


class CatalogueError(ValueError):
    """The packaged catalogue violates its own contract."""


def digest(value) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _acyclic(methods: list[dict]) -> bool:
    by_id = {m["id"]: m for m in methods}
    placed: set[str] = set()
    while len(placed) < len(by_id):
        ready = [i for i, m in by_id.items() if i not in placed and set(m["dependencies"]) <= placed]
        if not ready:
            return False
        placed.update(ready)
    return True


def method_files() -> list[Path]:
    return sorted((GOLD / "methods").glob("*.yaml"))


def _check_semantics(manifest: dict, pipeline: dict, methods: list[dict]) -> None:
    ids = [m["id"] for m in methods]
    if sorted(ids) != sorted(REQUIRED_METHODS):
        raise CatalogueError("Missing, duplicate or unknown required catalogue method")
    rules = {r["id"] for r in manifest["applicability"]["rules"]}
    registered = {
        source["id"]: {item["principle"] for item in source.get("items", [])}
        for source in manifest["sources"]
    }
    stages = {s["id"] for s in pipeline["stages"]}
    missing = [k for k in POLICY_LIMITS if type(pipeline["policy"].get(k)) not in {int, float}]
    if missing:
        raise CatalogueError(f"Policy lacks finite limits: {', '.join(missing)}")
    for method in methods:
        name = method["id"]
        if not set(method["sources"]) <= registered.keys():
            raise CatalogueError(f"{name}: unknown source reference")
        for principle in method["principles"]:
            if principle["principle"] not in registered.get(principle["source"], set()):
                raise CatalogueError(f"{name}: principle {principle['principle']} is not registered under {principle['source']}")
        floor, rule = method["required_modes"], method["activation_rule_id"]
        if rule == "mode-floor":
            if not floor:
                raise CatalogueError(f"{name}: mode-floor without a required mode")
        elif rule not in rules:
            raise CatalogueError(f"{name}: unknown activation rule {rule}")
        if not floor and method["status"] == "DEPRECATED":
            raise CatalogueError(f"{name}: an optional method cannot be deprecated in this catalogue version")
        if method["dependencies"] and (not set(method["dependencies"]) <= set(ids) or name in method["dependencies"]):
            raise CatalogueError(f"{name}: unknown or self dependency")
        if method["stage"] not in stages:
            raise CatalogueError(f"{name}: unknown stage")
        checks = [c["id"] for c in method["checks"]]
        if len(set(checks)) != len(checks):
            raise CatalogueError(f"{name}: duplicate check ID")
        used = {c["validator"] for c in method["checks"]}
        declared, generic = set(method["validator_ids"]), {"output-schema-v1", "references-v1"}
        if not declared <= set(pipeline["validators"]) or not used <= declared <= used | generic:
            raise CatalogueError(f"{name}: validator IDs must cover the checks and add generic validators only")
        if method["completion_rule_id"] not in {r["id"] for r in pipeline["completion_rules"]}:
            raise CatalogueError(f"{name}: unknown completion rule")
        if method["output_schema_id"] not in yamlx.schemas():
            raise CatalogueError(f"{name}: unknown output schema {method['output_schema_id']}")
        properties = yamlx.schemas()[method["output_schema_id"]].get("properties", {})
        for emitted in method["emits"]:
            field = emitted["path"].removesuffix("[]")
            if field != "$" and field not in properties:
                raise CatalogueError(f"{name}: emitted path {emitted['path']} is not an output field")
        for check in method["checks"]:
            if check["validator"] not in pipeline["validators"]:
                raise CatalogueError(f"{name}: check {check['id']} uses an unreviewed validator")
    if not _acyclic(methods):
        raise CatalogueError("Catalogue dependencies are cyclic")
    if any(m["status"] == "DEPRECATED" and m["required_modes"] for m in methods):
        raise CatalogueError("A floor method cannot be deprecated")


def _check_templates() -> None:
    for mode in contract.MODES:
        path = GOLD / "user" / f"{mode.lower()}.md"
        expected = contract.render(mode, [], minimum=False)
        if not path.exists() or path.read_text(encoding="utf-8") != expected:
            raise CatalogueError(f"{path.name} differs from the canonical grammar")


def write_templates() -> list[str]:
    """Render the three Human Gold templates from the grammar (single source of truth)."""
    written = []
    for mode in contract.MODES:
        path = GOLD / "user" / f"{mode.lower()}.md"
        text = contract.render(mode, [], minimum=False)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            path.write_text(text, encoding="utf-8")
            written.append(path.name)
    return written


def load() -> dict:
    """Validate and return the current catalogue with its content hash and approval."""
    manifest = yamlx.load((GOLD / "manifest.yaml").read_text(encoding="utf-8"))
    pipeline = yamlx.load(PIPELINE.read_text(encoding="utf-8"))
    methods = []
    for path in method_files():
        raw = yamlx.load(path.read_text(encoding="utf-8"))
        try:
            yamlx.validate("method-definition", raw)
        except yamlx.Invalid as exc:
            raise CatalogueError(f"{path.name}: {exc}") from exc
        raw["content_hash"] = digest(raw)
        methods.append(raw)
    methods.sort(key=lambda m: m["id"])
    if manifest.get("status") not in STATUSES or any(m["status"] not in STATUSES for m in methods):
        raise CatalogueError("Unknown catalogue status")
    if any(source.get("access") not in {"full_text", "full_text_ocr", "abstract_only", "blocked"} for source in manifest["sources"]):
        raise CatalogueError("A source has an unknown access level")
    if len({s["id"] for s in manifest["sources"]}) != len(manifest["sources"]):
        raise CatalogueError("Duplicate source ID")
    _check_semantics(manifest, pipeline, methods)
    _check_templates()
    content = {
        "manifest": manifest,
        "methods": [{k: v for k, v in m.items() if k != "content_hash"} for m in methods],
        "grammar": contract.grammar().data,
        "rules_sha256": hashlib.sha256(RULES.read_bytes()).hexdigest(),
        "schemas": {name: digest(schema) for name, schema in sorted(yamlx.schemas().items())},
        "pipeline": pipeline,
        "runner": {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(__file__).parent.glob("*.py"))
        },
    }
    catalogue = {
        "id": manifest["id"], "version": manifest["version"], "status": manifest["status"],
        "content_hash": digest(content), "methods": methods, "manifest": manifest,
        "pipeline": pipeline, "approval": None, "approved": False,
    }
    if APPROVAL_FILE.exists():
        approval = yamlx.load(APPROVAL_FILE.read_text(encoding="utf-8"))
        required = {"catalogue_hash", "approved_by", "reviewer", "evidence", "event_ref", "approved_at"}
        if set(approval) != required or not all(approval[k] for k in required):
            raise CatalogueError("Malformed catalogue approval record")
        if approval["catalogue_hash"] == catalogue["content_hash"]:
            catalogue["approval"] = approval
            catalogue["approved"] = True
            for method in methods:
                if method["status"] == "CANDIDATE":
                    method["status"] = "APPROVED"
    return catalogue


def snapshot(catalogue: dict) -> dict:
    """What a run pins: definitions, policy and the approval that authorized them."""
    return {
        "id": catalogue["id"], "version": catalogue["version"],
        "content_hash": catalogue["content_hash"], "approval": catalogue["approval"],
        "methods": catalogue["methods"],
        "applicability": catalogue["manifest"]["applicability"],
        "policy": catalogue["pipeline"]["policy"],
        "chatgpt": catalogue["pipeline"]["chatgpt"],
        "stages": catalogue["pipeline"]["stages"],
        "operations": catalogue["pipeline"]["operations"],
        "sources": [{k: s[k] for k in ("id", "access") if k in s} for s in catalogue["manifest"]["sources"]],
    }


def approve(catalogue: dict, record: dict, *, dry_run: bool = False) -> dict:
    """Write the approval record for exactly the current content hash."""
    if record.get("catalogue_hash") != catalogue["content_hash"]:
        raise CatalogueError("The approval names another catalogue revision")
    if catalogue["approved"]:
        raise CatalogueError("This catalogue revision is already approved")
    entry = {
        "catalogue_hash": catalogue["content_hash"],
        "approved_by": record["approved_by"],
        "reviewer": record["reviewer"],
        "evidence": record["evidence"],
        "event_ref": record["event_ref"],
        "approved_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if not dry_run:
        handle, name = tempfile.mkstemp(dir=GOLD, prefix=".approval-", suffix=".yaml")
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            yaml_dump(entry, file)
        os.replace(name, APPROVAL_FILE)
    return entry


def yaml_dump(data: dict, file) -> None:
    import yaml

    yaml.safe_dump(data, file, allow_unicode=True, sort_keys=False, width=1000)
