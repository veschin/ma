"""Deterministic arithmetic for the quantitative-analysis method.

Only the operations below exist. Nothing here evaluates expression text: the
operation is an allowlisted name and every input is a typed interval with a unit.
"""
from __future__ import annotations

import math
import re

OPERATIONS = ("sum", "difference", "product", "ratio")
LIMIT = 1e100
INPUT_FIELDS = {"name", "low", "high", "unit", "premise", "conditional", "origin"}
NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"


class CalcError(ValueError):
    """The calculation cannot be performed as specified."""


def _interval(value) -> tuple[float, float]:
    if isinstance(value, bool) or isinstance(value, (int, float)):
        value = [value, value]
    if (
        not isinstance(value, list)
        or len(value) != 2
        or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in value)
    ):
        raise CalcError("Expected a number or a [low, high] interval")
    low, high = (float(x) for x in value)
    if any(not math.isfinite(x) or abs(x) > LIMIT for x in (low, high)) or low > high:
        raise CalcError("Invalid finite interval: expected low <= high within +-1e100")
    return low, high


def normalize(inputs, *, minimum: int = 2) -> list[dict]:
    """Validate the instance's ``inputs`` and return typed intervals."""
    if not isinstance(inputs, list) or not minimum <= len(inputs) <= 16:
        raise CalcError(f"Expected {minimum} to 16 numeric inputs")
    out, seen = [], set()
    for row in inputs:
        if not isinstance(row, dict) or not {"name", "value", "unit"} <= row.keys():
            raise CalcError("Each numeric input needs a name, a value and a unit")
        name = row["name"]
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise CalcError("Numeric input names must be distinct nonempty text")
        seen.add(name)
        low, high = _interval(row["value"])
        unit = row["unit"]
        if not isinstance(unit, str) or not unit.strip():
            raise CalcError("A unit is required; write 1 for a dimensionless value")
        out.append(
            {
                "name": name,
                "low": low,
                "high": high,
                "unit": unit.strip(),
                "premise": row.get("premise"),
                "conditional": bool(row.get("conditional")),
                "origin": row.get("origin", "UNKNOWN"),
            }
        )
    return out


def corroborates(row: dict, record: dict, *, prefix: str = "") -> bool:
    """Match the operand and unit in the checked payload, not in model paraphrase."""
    payload, verification = record["payload"], record["verification"]
    if verification == "EXACT_MATCH":
        text = (payload.get("locator") or {}).get("excerpt", "")
    elif verification == "OBSERVED" and record["kind"] == "evidence":
        text = payload.get("output", "")
    elif verification == "DECLARED" and record.get("origin") == "USER_CONFIRMED":
        text = payload.get("text", "")
    elif verification == "DERIVED" and record["kind"] == "calculation":
        if prefix:
            return False
        return (
            not payload["conditional"]
            and (row["low"], row["high"], row["unit"])
            == (payload["low"], payload["high"], payload["unit"])
        )
    else:
        return False

    label = re.escape(row["name"].strip())
    before = rf"(?i)(?<![\w]){label}(?:[ \t]*[:=][ \t]*|[ \t]+is[ \t]+)"
    after = r"(?![\w/]|[.,][0-9])"
    unit = row["unit"]
    suffix = r"(?=$|[ \t]*[.;,\n])" if unit == "1" else r"[ \t]*" + re.escape(unit) + after
    if prefix:
        before = prefix
    point = row["low"] == row["high"]
    number = f"({NUMBER})" if point else rf"\[({NUMBER}),[ \t]*({NUMBER})\]"
    pattern = before + number + suffix
    if prefix:
        match = re.fullmatch(pattern + r"[ \t]*\.?", text.strip())
        matches = (match,) if match else ()
    else:
        matches = re.finditer(pattern, text)
    return any(
        float(match[1]) == row["low"] and (point or float(match[2]) == row["high"])
        for match in matches
    )


def calculate(operation: str, inputs: list[dict]) -> dict:
    """Compute an allowlisted operation over typed intervals."""
    if operation not in OPERATIONS:
        raise CalcError(f"Unknown operation; allowed: {', '.join(OPERATIONS)}")
    inputs = [dict(row) for row in inputs]
    for row in inputs:
        if not INPUT_FIELDS <= row.keys():
            raise CalcError("Invalid typed interval")
        row["low"], row["high"] = _interval([row["low"], row["high"]])
    if operation in {"sum", "product"} and len(inputs) < 2:
        raise CalcError(f"{operation} needs at least two inputs")
    if operation in {"difference", "ratio"} and len(inputs) != 2:
        raise CalcError(f"{operation} needs exactly two inputs")
    a, b = inputs[0], inputs[-1]
    if operation in {"sum", "difference"} and any(i["unit"] != a["unit"] for i in inputs):
        raise CalcError("Inputs use different units; convert them first")
    if operation == "sum":
        low = math.fsum(i["low"] for i in inputs)
        high = math.fsum(i["high"] for i in inputs)
        unit = a["unit"]
    elif operation == "difference":
        low, high, unit = a["low"] - b["high"], a["high"] - b["low"], a["unit"]
    elif operation == "product":
        low, high = a["low"], a["high"]
        for row in inputs[1:]:
            corners = [x * y for x in (low, high) for y in (row["low"], row["high"])]
            low, high = min(corners), max(corners)
            if not (math.isfinite(low) and math.isfinite(high)):
                raise CalcError("Result exceeds the finite arithmetic range")
        unit = "*".join(row["unit"] for row in inputs if row["unit"] != "1") or "1"
    else:
        if b["low"] <= 0 <= b["high"]:
            raise CalcError("The denominator interval contains zero")
        corners = [x / y for x in (a["low"], a["high"]) for y in (b["low"], b["high"])]
        low, high = min(corners), max(corners)
        if a["unit"] == b["unit"]:
            unit = "1"
        elif b["unit"] == "1":
            unit = a["unit"]
        else:
            unit = f"{a['unit']}/{b['unit']}"
    if not all(math.isfinite(x) and abs(x) <= LIMIT for x in (low, high)):
        raise CalcError("Result exceeds the finite arithmetic range")
    width = high - low
    estimate = any(row["origin"] == "ESTIMATED" for row in inputs)
    return {
        "operation": operation,
        "low": low,
        "high": high,
        "unit": unit,
        "range_width": width,
        "inputs": [
            {k: row[k] for k in ("name", "low", "high", "unit", "premise", "conditional", "origin")}
            for row in inputs
        ],
        "premises": sorted({row["premise"] for row in inputs if row.get("premise")}),
        "conditional": estimate or any(row["conditional"] for row in inputs),
        "estimate": estimate,
        "sensitivity": (
            [
                {"input": row["name"], "share_of_range_width": (row["high"] - row["low"]) / width}
                for row in inputs
                if width > 0
            ]
            if operation == "sum" and width > 0
            else []
        ),
    }
