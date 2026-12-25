"""Offline tests for the Contract Guard package."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PACKAGE_ROOT / "scripts" / "contract_guard.py"
EXAMPLES = PACKAGE_ROOT / "examples"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("contract_guard_under_test", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def guard() -> Any:
    return _load_module()


def test_passing_fixture_extracts_fenced_json(guard: Any) -> None:
    contract = guard.load_contract(EXAMPLES / "passing-contract.json")
    samples = guard.load_responses(EXAMPLES / "passing-responses.jsonl")
    report = guard.evaluate(contract, samples)
    assert report["verdict"] == "PASS"
    assert report["passed"] == 1
    assert report["score"] == 100
    assert report["results"][0]["extracted_markdown"] is True


def test_broken_fixture_is_regression(guard: Any) -> None:
    contract = guard.load_contract(EXAMPLES / "regression-contract.json")
    samples = guard.load_responses(EXAMPLES / "regression-responses.jsonl")
    report = guard.evaluate(contract, samples)
    assert report["verdict"] == "REGRESSION"
    assert report["passed"] == 0
    assert report["failed"] == 2
    messages = [issue["message"] for row in report["results"] for issue in row["issues"]]
    assert any("invalid JSON" in message for message in messages)
    assert any(issue["rule"] == "forbidden_substring" for row in report["results"] for issue in row["issues"])


def test_required_types_enum_and_bounds(guard: Any) -> None:
    contract = {
        "rules": {
            "required_keys": ["name", "items"],
            "types": {"name": "string", "items[*].value": "integer"},
            "enums": {"state": ["ok"]},
            "bounds": {"name": {"min": 2}, "items": {"min": 1}},
        }
    }
    report = guard.evaluate(contract, [{"name": "x", "state": "bad", "items": [{"value": "1"}]}])
    assert report["verdict"] == "REGRESSION"
    rules = {issue["rule"] for issue in report["results"][0]["issues"]}
    assert {"min:name", "enum:state", "type:items[*].value"} <= rules


def test_field_specs_are_supported(guard: Any) -> None:
    contract = {
        "fields": {
            "name": {"type": "string", "minLength": 2},
            "active": "boolean",
        }
    }
    report = guard.evaluate(contract, [{"name": "x", "active": "yes"}])
    rules = {issue["rule"] for issue in report["results"][0]["issues"]}
    assert {"minLength:name", "type:active"} <= rules


def test_schema_nested_validation(guard: Any) -> None:
    contract = {
        "schema": {
            "type": "object",
            "required": ["answer"],
            "properties": {"answer": {"type": "string", "minLength": 3}},
        }
    }
    report = guard.evaluate(contract, [{"answer": "no"}])
    assert report["failed"] == 1
    assert any(issue["rule"] == "min:answer" for issue in report["results"][0]["issues"])


def test_cost_math_matches_receipt_rounding(guard: Any) -> None:
    result = guard.calculate_cost_micro_usd(
        [
            {
                "input_tokens": 1,
                "output_tokens": 1,
                "input_rate_micro_per_1m": 500_000,
                "output_rate_micro_per_1m": 499_999,
            }
        ]
    )
    assert result["total_cost_micro_usd"] == 1
    assert result["input_cost_micro_usd"] == 1
    assert result["output_cost_micro_usd"] == 0


def test_budget_exceeded_uses_integer_micro_usd(guard: Any) -> None:
    contract = {
        "cost": {
            "items": [
                {
                    "input_tokens": 1_000_000,
                    "input_rate_micro_per_1m": 200_001,
                }
            ]
        }
    }
    report = guard.evaluate(contract, [{"ok": True}], max_cost_usd="0.20")
    assert report["cost"]["total_cost_micro_usd"] == 200_001
    assert report["cost"]["budget_micro_usd"] == 200_000
    assert report["verdict"] == "BUDGET_EXCEEDED"


def test_usage_records_are_costed(guard: Any) -> None:
    contract = {}
    sample = {
        "output": {"ok": True},
        "usage": {
            "input_tokens": 1_000_000,
            "output_tokens": 500_000,
            "input_rate_micro_per_1m": 100_000,
            "output_rate_micro_per_1m": 200_000,
        },
    }
    report = guard.evaluate(contract, [sample])
    assert report["verdict"] == "PASS"
    assert report["cost"]["total_cost_micro_usd"] == 200_000


def test_reports_and_github_outputs_are_written(guard: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    contract = {"required_keys": ["ok"]}
    report = guard.evaluate(contract, [{"ok": True}])
    json_path = tmp_path / "report.json"
    markdown_path = tmp_path / "report.md"
    output_path = tmp_path / "output.txt"
    summary_path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_path))
    guard.write_reports(report, json_path, markdown_path)
    guard.write_step_summary(report)
    guard._write_github_output(report)
    assert json.loads(json_path.read_text())["verdict"] == "PASS"
    markdown = markdown_path.read_text()
    assert "Agent Run Receipt" in markdown
    assert "MergeProof" in markdown
    assert "verdict=PASS" in output_path.read_text()
    assert summary_path.read_text() == markdown


def test_cli_returns_nonzero_only_when_configured_to_fail(tmp_path: Path) -> None:
    contract = tmp_path / "contract.json"
    responses = tmp_path / "responses.jsonl"
    contract.write_text(json.dumps({"required_keys": ["answer"]}))
    responses.write_text('{"wrong": true}\n')
    command = [
        sys.executable,
        str(SCRIPT_PATH),
        "--contract-file",
        str(contract),
        "--responses-file",
        str(responses),
        "--report-json",
        str(tmp_path / "report.json"),
        "--report-markdown",
        str(tmp_path / "report.md"),
        "--fail-on-regression",
        "false",
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=False, env={**os.environ, "GITHUB_OUTPUT": ""})
    assert result.returncode == 0
    assert json.loads(result.stdout)["verdict"] == "REGRESSION"


def test_package_has_no_prohibited_external_imports() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}


def test_empty_response_set_is_a_regression(guard: Any) -> None:
    report = guard.evaluate({}, [])
    assert report["verdict"] == "REGRESSION"
    assert report["score"] == 0
