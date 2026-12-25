#!/usr/bin/env python3
"""Deterministic, local validation for structured model output contracts.

The runtime uses Python's standard library only.  It reads a contract and
offline response samples, validates each sample, performs optional integer
micro-USD cost arithmetic, and writes machine-readable and Markdown reports.
No request is made to a model, a remote service, or a GitHub API.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

MICRO_PER_USD = 1_000_000
RATE_TOKEN_UNIT = 1_000_000
RECEIPT_URL = "https://receipt.kasumi-lab.duckdns.org"
MERGEPROOF_URL = "https://mergeproof.kasumi-lab.duckdns.org"
VERDICTS = ("PASS", "REGRESSION", "BUDGET_EXCEEDED")

_FENCE_RE = re.compile(
    r"^\s*```(?:json|javascript|js)?[ \t]*\n?(.*?)\n?```[ \t]*$",
    re.IGNORECASE | re.DOTALL,
)
_PATH_PART_RE = re.compile(r"(?:^|\.)([^.\[\]]+)|\[([0-9]+|\*)\]")
_TYPE_NAMES = {
    "str": "string",
    "text": "string",
    "float": "number",
    "int": "integer",
    "bool": "boolean",
    "dict": "object",
    "list": "array",
}


class ContractError(ValueError):
    """Raised when a contract or cost input cannot be interpreted safely."""


def _first(mapping: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value]
    if isinstance(value, Iterable):
        return list(value)
    return [value]


def _read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def _json_loads_strict(text: str) -> Any:
    def reject_constant(value: str) -> Any:
        raise ValueError(f"non-standard JSON constant {value}")

    return json.loads(text, parse_constant=reject_constant)


def load_contract(path: str | Path) -> dict[str, Any]:
    """Read and validate the top-level shape of a JSON contract."""
    try:
        value = _json_loads_strict(_read_text(path))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ContractError(f"could not read contract: {exc}") from exc
    if not isinstance(value, dict):
        raise ContractError("contract must be a JSON object")
    return value


def load_responses(path: str | Path) -> list[Any]:
    """Read one JSON value, a JSON array, or newline-delimited samples.

    A non-JSON line is retained as text so a deliberately broken sample can be
    reported as a validation failure rather than stopping the whole run.
    """
    try:
        text = _read_text(path)
    except OSError as exc:
        raise ContractError(f"could not read responses: {exc}") from exc
    try:
        value = _json_loads_strict(text)
    except (ValueError, json.JSONDecodeError):
        values: list[Any] = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                values.append(_json_loads_strict(line))
            except (ValueError, json.JSONDecodeError):
                values.append(line)
        return values

    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("responses", "samples", "outputs"):
            if isinstance(value.get(key), list):
                return list(value[key])
    return [value]


def _rules(contract: Mapping[str, Any]) -> dict[str, Any]:
    nested = contract.get("rules")
    return nested if isinstance(nested, Mapping) else {}


def _rule_value(contract: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    nested = _rules(contract)
    return _first(contract, *names, default=_first(nested, *names, default=default))


def allow_markdown_fence(contract: Mapping[str, Any]) -> bool:
    value = _rule_value(
        contract,
        "allow_markdown_fence",
        "allow_markdown_fences",
        "markdown_fence",
        "markdown_fences",
        "extract_markdown_fence",
        "markdown_fence_extraction",
        "extract_markdown",
        default=False,
    )
    return value is True or (isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"})


def extract_markdown_json(text: str, enabled: bool) -> tuple[str, bool]:
    """Return a fenced JSON body only when the contract explicitly permits it."""
    if not enabled:
        return text.strip(), False
    match = _FENCE_RE.fullmatch(text)
    if not match:
        return text.strip(), False
    return match.group(1).strip(), True


def _json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"sample is not strict JSON: {exc}") from exc


def _unwrap_sample(sample: Any) -> tuple[Any, Any, str]:
    """Return (payload, usage, source text) for a sample record."""
    if isinstance(sample, dict) and "output" in sample:
        payload = sample["output"]
        usage = sample.get("usage") or sample.get("cost") or sample.get("pricing")
        if isinstance(payload, str):
            return payload, usage, payload
        return payload, usage, _json_text(payload)
    if isinstance(sample, str):
        return sample, None, sample
    return sample, None, _json_text(sample)


def parse_output(sample: Any, contract: Mapping[str, Any]) -> tuple[Any, str, bool, str | None]:
    """Parse a sample into a JSON value and return a safe diagnostic state."""
    payload, _usage, source = _unwrap_sample(sample)
    if not isinstance(payload, str):
        try:
            return payload, _json_text(payload), False, None
        except ContractError as exc:
            return None, source, False, str(exc)

    candidate, extracted = extract_markdown_json(payload, allow_markdown_fence(contract))
    try:
        parsed = _json_loads_strict(candidate)
    except (ValueError, json.JSONDecodeError) as exc:
        return None, candidate, extracted, f"invalid JSON: {exc.msg if isinstance(exc, json.JSONDecodeError) else exc}"
    try:
        canonical = _json_text(parsed)
    except ContractError as exc:
        return None, candidate, extracted, str(exc)
    return parsed, canonical, extracted, None


def _path_parts(path: str) -> list[str]:
    if not isinstance(path, str):
        return []
    if path.startswith("/"):
        return [part.replace("~1", "/").replace("~0", "~") for part in path.split("/")[1:]]
    parts: list[str] = []
    for match in _PATH_PART_RE.finditer(path):
        parts.append(match.group(1) or match.group(2) or "")
    return parts or ([path] if path else [])


def _path_values(value: Any, path: str) -> list[tuple[str, Any]]:
    parts = _path_parts(path)
    found: list[tuple[str, Any]] = []

    def visit(current: Any, index: int, label: str) -> None:
        if index == len(parts):
            found.append((label or "$", current))
            return
        part = parts[index]
        if part == "*":
            if isinstance(current, dict):
                for key, item in current.items():
                    visit(item, index + 1, f"{label}.{key}" if label else str(key))
            elif isinstance(current, list):
                for item_index, item in enumerate(current):
                    visit(item, index + 1, f"{label}[{item_index}]")
            return
        if isinstance(current, dict) and part in current:
            visit(current[part], index + 1, f"{label}.{part}" if label else part)
        elif isinstance(current, list) and part.isdigit():
            item_index = int(part)
            if 0 <= item_index < len(current):
                visit(current[item_index], index + 1, f"{label}[{item_index}]")

    visit(value, 0, "")
    return found


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, expected: Any) -> bool:
    names = _as_list(expected)
    if not names:
        return True
    actual = _type_name(value)
    for name in names:
        normalized = _TYPE_NAMES.get(str(name).lower(), str(name).lower())
        if normalized == actual:
            return True
        if normalized == "number" and actual == "integer":
            return True
        if normalized in {"primitive", "scalar"} and actual in {"null", "boolean", "integer", "number", "string"}:
            return True
        if normalized == "numeric" and actual in {"integer", "number"}:
            return True
    return False


def _field_rules(contract: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    fields: dict[str, dict[str, Any]] = {}
    for source in (contract, _rules(contract)):
        for key in ("fields", "properties", "types"):
            value = source.get(key)
            if not isinstance(value, Mapping):
                continue
            for path, spec in value.items():
                if isinstance(spec, Mapping):
                    fields.setdefault(str(path), {}).update(dict(spec))
                elif isinstance(spec, str):
                    fields.setdefault(str(path), {})["type"] = spec
                elif isinstance(spec, (list, tuple)):
                    fields.setdefault(str(path), {})["type"] = list(spec)
    return fields


def _schema_rules(contract: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = _first(contract, "schema", default=_rules(contract).get("schema"))
    return value if isinstance(value, Mapping) else None


def _flat_type_rules(contract: Mapping[str, Any]) -> dict[str, Any]:
    value = _rule_value(contract, "types", "type_rules", default={})
    result = dict(value) if isinstance(value, Mapping) else {}
    for path, spec in _field_rules(contract).items():
        if "type" in spec:
            result[path] = spec["type"]
    return result


def _flat_required_rules(contract: Mapping[str, Any]) -> list[str]:
    value = _rule_value(contract, "required_keys", "required_fields", "required", default=[])
    result: list[str] = []
    if isinstance(value, Mapping):
        result.extend(str(key) for key, enabled in value.items() if enabled is not False)
    else:
        result.extend(str(item) for item in _as_list(value))
    for path, spec in _field_rules(contract).items():
        if spec.get("required") is True and path not in result:
            result.append(path)
    return result


def _flat_enum_rules(contract: Mapping[str, Any]) -> dict[str, Any]:
    value = _rule_value(contract, "enums", "enum_values", "enum", default={})
    result = dict(value) if isinstance(value, Mapping) else {}
    for path, spec in _field_rules(contract).items():
        if "enum" in spec:
            result[path] = spec["enum"]
    return result


def _flat_bounds(contract: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    value = _rule_value(contract, "bounds", default={})
    if isinstance(value, Mapping):
        for path, bound in value.items():
            if isinstance(bound, Mapping):
                result[str(path)] = dict(bound)
    for bound_name, output_name in (("min", "min"), ("max", "max"), ("minimum", "min"), ("maximum", "max")):
        value = _rule_value(contract, bound_name, default={})
        if isinstance(value, Mapping):
            for path, bound in value.items():
                result.setdefault(str(path), {})[output_name] = bound
    for path, spec in _field_rules(contract).items():
        for name in ("min", "max", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
            if name in spec:
                output_name = {"minimum": "min", "maximum": "max"}.get(name, name)
                result.setdefault(path, {})[output_name] = spec[name]
    return result


def _forbidden_substrings(contract: Mapping[str, Any]) -> list[str]:
    names = (
        "forbidden_substrings",
        "forbidden_phrases",
        "forbidden_refusal_substrings",
        "forbidden_error_substrings",
        "refusal_substrings",
        "error_substrings",
        "forbidden",
    )
    result: list[str] = []
    seen: set[str] = set()
    for source in (contract, _rules(contract)):
        for name in names:
            value = source.get(name)
            for item in _as_list(value):
                if isinstance(item, Mapping):
                    item = _first(item, "substring", "text", "value", default="")
                if isinstance(item, str) and item and item.casefold() not in seen:
                    result.append(item)
                    seen.add(item.casefold())
    return result


def _bound_value(value: Any, bound: Any) -> Any:
    if isinstance(value, (str, list, dict)):
        return len(value)
    return value


def _add_issue(issues: list[dict[str, str]], rule: str, message: str) -> None:
    issues.append({"rule": rule, "message": message})


def _validate_schema(value: Any, schema: Mapping[str, Any], path: str, issues: list[dict[str, str]]) -> None:
    if "type" in schema and not _matches_type(value, schema["type"]):
        _add_issue(issues, f"type:{path or '$'}", f"expected {schema['type']}, got {_type_name(value)}")
        return
    if "enum" in schema and value not in _as_list(schema["enum"]):
        _add_issue(issues, f"enum:{path or '$'}", "value is outside the declared enum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            _add_issue(issues, f"min:{path or '$'}", "value is below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            _add_issue(issues, f"max:{path or '$'}", "value is above the maximum")
    if isinstance(value, (str, list, dict)):
        if "minLength" in schema and len(value) < schema["minLength"]:
            _add_issue(issues, f"min:{path or '$'}", "value is shorter than the minimum")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            _add_issue(issues, f"max:{path or '$'}", "value is longer than the maximum")
        if "minItems" in schema and len(value) < schema["minItems"]:
            _add_issue(issues, f"min:{path or '$'}", "array has fewer items than the minimum")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            _add_issue(issues, f"max:{path or '$'}", "array has more items than the maximum")
    if isinstance(value, dict):
        for required in _as_list(schema.get("required")):
            if required not in value:
                _add_issue(issues, f"required:{path or '$'}", f"missing required key {required!r}")
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            for key, child_schema in properties.items():
                if key in value and isinstance(child_schema, Mapping):
                    child_path = f"{path}.{key}" if path else str(key)
                    _validate_schema(value[key], child_schema, child_path, issues)
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        for index, item in enumerate(value):
            _validate_schema(item, schema["items"], f"{path}[{index}]", issues)


def validate_response(sample: Any, contract: Mapping[str, Any], index: int = 1) -> dict[str, Any]:
    """Validate one sample and return a report entry without including its data."""
    payload, canonical, extracted, parse_error = parse_output(sample, contract)
    issues: list[dict[str, str]] = []
    if parse_error:
        _add_issue(issues, "valid_json", parse_error)
        raw_text = _unwrap_sample(sample)[2].casefold()
        for forbidden in _forbidden_substrings(contract):
            if forbidden.casefold() in raw_text:
                _add_issue(issues, "forbidden_substring", "output contains a forbidden refusal or error phrase")
        return {
            "index": index,
            "passed": False,
            "extracted_markdown": extracted,
            "issues": issues,
        }

    for path in _flat_required_rules(contract):
        if not _path_values(payload, path):
            _add_issue(issues, f"required:{path}", f"missing required key {path!r}")

    for path, expected in _flat_type_rules(contract).items():
        values = _path_values(payload, path)
        if not values:
            _add_issue(issues, f"type:{path}", f"path {path!r} is missing")
            continue
        for actual_path, value in values:
            if not _matches_type(value, expected):
                _add_issue(issues, f"type:{path}", f"{actual_path} expected {expected}, got {_type_name(value)}")

    for path, allowed in _flat_enum_rules(contract).items():
        values = _path_values(payload, path)
        if not values:
            _add_issue(issues, f"enum:{path}", f"path {path!r} is missing")
            continue
        allowed_values = _as_list(allowed)
        for actual_path, value in values:
            if value not in allowed_values:
                _add_issue(issues, f"enum:{path}", f"{actual_path} is outside the declared enum")

    for path, bounds in _flat_bounds(contract).items():
        values = _path_values(payload, path)
        if not values:
            _add_issue(issues, f"bounds:{path}", f"path {path!r} is missing")
            continue
        for actual_path, value in values:
            for bound_name, operator in (
                ("min", lambda left, right: left < right),
                ("minimum", lambda left, right: left < right),
                ("minLength", lambda left, right: left < right),
                ("minItems", lambda left, right: left < right),
                ("max", lambda left, right: left > right),
                ("maximum", lambda left, right: left > right),
                ("maxLength", lambda left, right: left > right),
                ("maxItems", lambda left, right: left > right),
            ):
                if bound_name not in bounds:
                    continue
                bound = bounds[bound_name]
                measured = _bound_value(value, bound)
                try:
                    violated = operator(measured, bound)
                except TypeError:
                    violated = True
                if violated:
                    _add_issue(issues, f"{bound_name}:{path}", f"{actual_path} is outside the declared bound")

    schema = _schema_rules(contract)
    if schema is not None:
        _validate_schema(payload, schema, "", issues)

    haystack = canonical.casefold()
    for forbidden in _forbidden_substrings(contract):
        if forbidden.casefold() in haystack:
            _add_issue(issues, "forbidden_substring", "output contains a forbidden refusal or error phrase")

    return {
        "index": index,
        "passed": not issues,
        "extracted_markdown": extracted,
        "issues": issues,
    }


def round_half_up_div(numerator: int, denominator: int) -> int:
    """Divide non-negative integers using the receipt service's rounding rule."""
    if numerator < 0 or denominator <= 0:
        raise ValueError("expected a non-negative numerator and positive denominator")
    return (numerator * 2 + denominator) // (2 * denominator)


def parse_usd_micro(value: Any, label: str = "USD amount") -> int:
    """Parse a USD amount to integer micro-USD without binary float arithmetic."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ContractError(f"{label} must be a non-negative USD amount")
    try:
        decimal = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ContractError(f"{label} must be a non-negative USD amount") from exc
    if not decimal.is_finite() or decimal < 0 or decimal.as_tuple().exponent < -6:
        raise ContractError(f"{label} must have at most six decimal places")
    scaled = decimal * MICRO_PER_USD
    if scaled != scaled.to_integral_value():
        raise ContractError(f"{label} must have at most six decimal places")
    return int(scaled)


def _strict_nonnegative_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ContractError(f"{label} must be a non-negative integer")
    return value


def _rate(item: Mapping[str, Any], prefix: str, required: bool = False) -> int:
    micro_name = f"{prefix}_rate_micro_per_1m"
    usd_name = f"{prefix}_rate_usd_per_1m"
    if micro_name in item:
        value = item[micro_name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ContractError(f"{micro_name} must be a non-negative integer")
        return value
    if usd_name in item:
        return parse_usd_micro(item[usd_name], usd_name)
    # Receipt contract files commonly provide shared rates in a parent object.
    # Missing rates are still zero for unused buckets; a used bucket must be
    # explicit so an accidental free run cannot hide a malformed receipt.
    if required:
        raise ContractError(f"{micro_name} or {usd_name} is required")
    return 0


def _cost_item(item: Mapping[str, Any], defaults: Mapping[str, Any] | None = None) -> dict[str, int]:
    defaults = defaults or {}
    merged = dict(defaults)
    merged.update(item)
    fields = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    tokens = {field: _strict_nonnegative_int(merged.get(field, 0), field) for field in fields}
    requests = _strict_nonnegative_int(merged.get("requests", 0), "requests")
    rates = {
        prefix: _rate(merged, prefix, required=tokens[f"{prefix}_tokens"] > 0)
        for prefix in ("input", "output", "cache_read", "cache_write")
    }
    components = {
        f"{prefix}_cost_micro_usd": round_half_up_div(tokens[f"{prefix}_tokens"] * rates[prefix], RATE_TOKEN_UNIT)
        for prefix in rates
    }
    total = sum(components.values())
    return {
        **tokens,
        "requests": requests,
        **{f"{prefix}_rate_micro_per_1m": rates[prefix] for prefix in rates},
        **components,
        "cost_micro_usd": total,
    }


def calculate_cost_micro_usd(items: Sequence[Mapping[str, Any]], defaults: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Calculate receipt-compatible item and total cost using integer arithmetic."""
    rows = [_cost_item(item, defaults) for item in items]
    totals: dict[str, int] = {"total_cost_micro_usd": sum(row["cost_micro_usd"] for row in rows)}
    for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        totals[field] = sum(row[field] for row in rows)
    totals["total_requests"] = sum(row["requests"] for row in rows)
    for field in (
        "input_cost_micro_usd",
        "output_cost_micro_usd",
        "cache_read_cost_micro_usd",
        "cache_write_cost_micro_usd",
    ):
        totals[field] = sum(row[field] for row in rows)
    totals["cache_cost_micro_usd"] = totals["cache_read_cost_micro_usd"] + totals["cache_write_cost_micro_usd"]
    totals["total_tokens"] = sum(totals[field] for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"))
    return {"items": rows, **totals}


def _cost_config(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    for source in (contract, _rules(contract)):
        for name in ("cost", "pricing", "budget"):
            if isinstance(source.get(name), Mapping):
                return source[name]
    return {}


def _usage_from_sample(sample: Any) -> list[Mapping[str, Any]]:
    if not isinstance(sample, Mapping):
        return []
    usage = sample.get("usage")
    if usage is None and "output" in sample:
        usage = sample.get("cost") or sample.get("pricing")
    if isinstance(usage, Mapping):
        if isinstance(usage.get("items"), list):
            return [item for item in usage["items"] if isinstance(item, Mapping)]
        if any(key.endswith("_tokens") for key in usage):
            return [usage]
    if any(key.endswith("_tokens") for key in sample):
        return [sample]
    return []


def _cost_for_run(contract: Mapping[str, Any], samples: Sequence[Any]) -> tuple[dict[str, Any], list[str]]:
    config = _cost_config(contract)
    defaults_source = config.get("defaults") if isinstance(config.get("defaults"), Mapping) else config
    defaults = dict(defaults_source)
    if isinstance(contract.get("cost"), Mapping) and contract["cost"] is not config:
        defaults.update({key: value for key, value in contract["cost"].items() if key not in defaults})
    errors: list[str] = []
    all_rows: list[Mapping[str, Any]] = []
    used_sample_usage = False
    for sample in samples:
        usage = _usage_from_sample(sample)
        if usage:
            used_sample_usage = True
            all_rows.extend(usage)

    if used_sample_usage:
        try:
            result = calculate_cost_micro_usd(all_rows, defaults)
        except ContractError as exc:
            errors.append(str(exc))
            result = {"items": [], "total_cost_micro_usd": 0}
    else:
        configured = config.get("items")
        if not isinstance(configured, list):
            configured = config.get("runs") if isinstance(config.get("runs"), list) else []
        if not configured:
            usage_config = config.get("usage")
            if isinstance(usage_config, list):
                configured = usage_config
            elif isinstance(usage_config, Mapping):
                configured = [usage_config]
        if not configured and any(key.endswith("_tokens") for key in config):
            configured = [config]
        try:
            result = calculate_cost_micro_usd(
                [item for item in configured if isinstance(item, Mapping)], defaults
            )
        except ContractError as exc:
            errors.append(str(exc))
            result = {"items": [], "total_cost_micro_usd": 0}

    budget_raw = _first(config, "max_cost_usd", "budget_usd", default=_first(contract, "max_cost_usd", "budget_usd"))
    if budget_raw is not None:
        try:
            result["budget_micro_usd"] = parse_usd_micro(budget_raw, "max cost")
        except ContractError as exc:
            errors.append(str(exc))
    return result, errors


def _budget_from_arg(contract: Mapping[str, Any], override: str | None) -> int | None:
    if override is not None and str(override).strip() != "":
        return parse_usd_micro(override, "max cost")
    cost = _cost_config(contract)
    raw = _first(cost, "max_cost_usd", "budget_usd", default=_first(contract, "max_cost_usd", "budget_usd"))
    return None if raw is None else parse_usd_micro(raw, "max cost")


def evaluate(
    contract: Mapping[str, Any],
    samples: Sequence[Any],
    *,
    fail_on_regression: bool = True,
    max_cost_usd: str | int | float | Decimal | None = None,
) -> dict[str, Any]:
    """Evaluate all samples and return the complete deterministic report."""
    results = [validate_response(sample, contract, index=index) for index, sample in enumerate(samples, 1)]
    passed = sum(1 for result in results if result["passed"])
    failed = len(results) - passed
    score = (passed * 100) // len(results) if results else 0
    cost, cost_errors = _cost_for_run(contract, samples)
    budget = _budget_from_arg(contract, None if max_cost_usd is None else str(max_cost_usd))
    if budget is not None:
        cost["budget_micro_usd"] = budget
    budget_exceeded = budget is not None and cost.get("total_cost_micro_usd", 0) > budget
    if budget_exceeded:
        verdict = "BUDGET_EXCEEDED"
    elif not results or failed or cost_errors:
        verdict = "REGRESSION"
    else:
        verdict = "PASS"
    return {
        "contract": str(contract.get("name") or contract.get("id") or "unnamed-contract"),
        "passed": passed,
        "failed": failed,
        "total": len(results),
        "score": score,
        "verdict": verdict,
        "fail_on_regression": bool(fail_on_regression),
        "results": results,
        "cost": {
            **cost,
            "budget_exceeded": budget_exceeded,
            "errors": cost_errors,
        },
        "error": "no response samples were provided" if not results else None,
        "links": {"receipt": RECEIPT_URL, "mergeproof": MERGEPROOF_URL},
    }


def _status(result: Mapping[str, Any]) -> str:
    return "PASS" if result.get("passed") else "FAIL"


def markdown_report(report: Mapping[str, Any]) -> str:
    """Render a stable Markdown table without echoing model output."""
    lines = [
        "# Contract Guard report",
        "",
        f"**Contract:** `{report['contract']}`  ",
        f"**Verdict:** `{report['verdict']}` · **Score:** {report['score']}% · **Passed:** {report['passed']}/{report['total']}",
        "",
        "| Sample | Status | Markdown extraction | Issues |",
        "| ---: | :---: | :---: | :--- |",
    ]
    for result in report["results"]:
        issues = "; ".join(str(issue["message"]) for issue in result["issues"]) or "—"
        issues = issues.replace("|", "\\|")
        lines.append(
            f"| {result['index']} | {_status(result)} | "
            f"{'yes' if result['extracted_markdown'] else 'no'} | {issues} |"
        )
    cost = report.get("cost", {})
    if cost.get("items") or cost.get("total_cost_micro_usd", 0) or cost.get("budget_micro_usd") is not None:
        lines.extend(
            [
                "",
                f"**Cost:** `{cost.get('total_cost_micro_usd', 0)}` micro-USD",
            ]
        )
        if cost.get("budget_micro_usd") is not None:
            lines[-1] += f" / budget `{cost['budget_micro_usd']}` micro-USD"
    if cost.get("errors"):
        lines.extend(["", "**Cost checks:** " + "; ".join(cost["errors"])])
    lines.extend(
        [
            "",
            f"[Agent Run Receipt]({RECEIPT_URL}) · [MergeProof]({MERGEPROOF_URL})",
            "",
            "_Deterministic local check; no remote call is made._",
        ]
    )
    return "\n".join(lines) + "\n"


def write_reports(report: Mapping[str, Any], report_json: str | Path, report_markdown: str | Path) -> None:
    json_path = Path(report_json)
    markdown_path = Path(report_markdown)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    markdown_path.write_text(markdown_report(report), encoding="utf-8")


def _write_github_output(report: Mapping[str, Any]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    values = {
        "passed": report["passed"],
        "failed": report["failed"],
        "score": report["score"],
        "verdict": report["verdict"],
    }
    with Path(path).open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def write_step_summary(report: Mapping[str, Any], path: str | Path | None = None) -> None:
    target = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    with Path(target).open("a", encoding="utf-8") as handle:
        handle.write(markdown_report(report))


def _bool_arg(value: str | bool | None, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return value.strip().lower() not in {"0", "false", "no", "off", ""}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate offline model outputs against a JSON contract.")
    parser.add_argument(
        "--contract-file",
        "--contract",
        dest="contract_file",
        default=os.environ.get("INPUT_CONTRACT_FILE"),
        required=False,
    )
    parser.add_argument(
        "--responses-file",
        "--responses",
        dest="responses_file",
        default=os.environ.get("INPUT_RESPONSES_FILE"),
        required=False,
    )
    parser.add_argument(
        "--fail-on-regression",
        nargs="?",
        const="true",
        default=os.environ.get("INPUT_FAIL_ON_REGRESSION", "true"),
    )
    parser.add_argument(
        "--max-cost-usd",
        "--max-cost",
        dest="max_cost_usd",
        default=os.environ.get("INPUT_MAX_COST_USD", ""),
    )
    parser.add_argument("--report-json", default="contract-guard-report.json")
    parser.add_argument("--report-markdown", default="contract-guard-report.md")
    parser.add_argument("--step-summary", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.contract_file or not args.responses_file:
        parser.error("--contract-file and --responses-file are required")
    try:
        contract = load_contract(args.contract_file)
        samples = load_responses(args.responses_file)
        report = evaluate(
            contract,
            samples,
            fail_on_regression=_bool_arg(args.fail_on_regression),
            max_cost_usd=args.max_cost_usd or None,
        )
        write_reports(report, args.report_json, args.report_markdown)
        write_step_summary(report, args.step_summary)
        _write_github_output(report)
    except (ContractError, OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    if report["verdict"] == "BUDGET_EXCEEDED":
        return 1
    if report["verdict"] == "REGRESSION" and _bool_arg(args.fail_on_regression):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
