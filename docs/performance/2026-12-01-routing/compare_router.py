"""Compare a saved baseline proxy.py with the current router on identical inputs."""

import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

from app import proxy
from scripts.benchmark_gateway import _gateway_config
from scripts.golden_route_outputs import _request


def compare(baseline_file: Path):
    spec = importlib.util.spec_from_file_location("baseline_proxy", baseline_file)
    baseline = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = baseline
    spec.loader.exec_module(baseline)
    routers = {"before": baseline.resolve_route, "after": proxy.resolve_route}
    cfg = _gateway_config("versioned-routes", 100)
    cfg.routes = cfg.materialize_routes()

    for block in range(-3, 10):
        totals = {"before": 0, "after": 0}
        for index in range(200):
            resource = str(block * 200 + index)
            path = f"/catalog/resource-49/{resource}"
            # Alternate which router encounters the new path with cold path caches.
            for label in ("before", "after") if index % 2 else ("after", "before"):
                request = _request(path, query=[("expand", "details")], headers={"api-version": "v2"})
                start = time.thread_time_ns()
                result = routers[label](cfg, request)
                totals[label] += time.thread_time_ns() - start
                assert result.api_version == "v2" and result.matched_parameters["id"] == resource
        yield {"block": block, **{label: ns / 200 / 1e6 for label, ns in totals.items()}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline_file", type=Path)
    for row in compare(parser.parse_args().baseline_file):
        print(json.dumps(row))
