"""scripts/benchmark_scale.py still runs each scenario against a small configuration.

The checks are deterministic: no timing claims, only that every scenario reaches its answer
(a route is found, a management call returns 2xx, a generated configuration validates).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "benchmark_scale.py"


def _run(*args: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args, "--repeats", "1", "--requests", "5"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("scenario", ["load", "create-app"])
def test_load_scenarios_report_each_stage(scenario: str) -> None:
    result = _run("--scenario", scenario, "--apis", "3", "--operations", "2")
    assert result["scenario"] == scenario
    assert any(isinstance(value, dict) and "median_ms" in value for value in result.values())


def test_flat_routing_finds_the_first_middle_and_last_route_and_misses_the_rest() -> None:
    result = _run("--scenario", "route-flat", "--apis", "4", "--operations", "3")
    assert result["routes"] == 12
    found = {name: probe["matched"] for name, probe in result["per_request"].items()}
    assert found == {"first": True, "middle": True, "last": True, "miss": False}


@pytest.mark.parametrize("scenario", ["mgmt-list", "mgmt-put"])
def test_management_scenarios_get_a_success_for_every_call(scenario: str) -> None:
    result = _run("--scenario", scenario, "--apis", "3", "--operations", "2")
    assert result["calls"]
    assert all("error" not in call for call in result["calls"].values()), result["calls"]


def test_request_scale_answers_a_valid_key_and_refuses_a_wrong_one() -> None:
    result = _run(
        "--scenario",
        "request-scale",
        "--apis",
        "4",
        "--operations",
        "2",
        "--subscriptions",
        "20",
        "--named-values",
        "5",
        "--products",
        "3",
    )
    statuses = {name: probe["status"] for name, probe in result["per_request"].items()}
    assert statuses == {"last-api-last-key": 200, "first-api-first-key": 200, "wrong-key": 401}


def test_request_scale_runs_with_fewer_subscriptions_than_products() -> None:
    result = _run(
        "--scenario",
        "request-scale",
        "--apis",
        "10",
        "--operations",
        "1",
        "--subscriptions",
        "1",
        "--named-values",
        "1",
        "--products",
        "8",
    )
    assert result["per_request"]["first-api-first-key"]["status"] == 200
    assert result["per_request"]["wrong-key"]["status"] == 401
