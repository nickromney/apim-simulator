"""Run the policy guide journeys against a live APIM and report what each did.

    live.py [journey ...]     # default: every journey

Each journey is the one `verify.py` runs against the simulator, given a client
that turns its management calls into Azure Resource Manager calls (see
`azure_target.py` for the environment it needs). A journey is reported as
`passed`, `failed` with the assertion that failed, or `simulator-only` when it
needs something Azure does not have. Steps that only the simulator can show,
such as a second caller address through X-Forwarded-For, are skipped inside
the journeys themselves.

The service-wide policy is saved first and put back after every journey, and
everything a journey created is deleted at the end. Journeys that publish to
the pub/sub companion need POLICY_BROKER_BASE, its address from this machine.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

import httpx

os.environ.setdefault("APIM_UPSTREAM_BASE_URL", os.environ["AZURE_APIM_BACKEND_URL"].rstrip("/") + "/api")
os.environ.setdefault("POLICY_BACKEND_URL", os.environ["AZURE_APIM_BACKEND_URL"].rstrip("/") + "/api")

import authoring  # noqa: E402 - the journeys read the backend address at import
import expressions_graphql  # noqa: E402
import external_composition  # noqa: E402
import throttling  # noqa: E402
import verify  # noqa: E402
from azure_target import LiveClient, NotOnAzure  # noqa: E402

BROKER_ENTITIES = [
    "queues/orders",
    "topics/orders",
    "topics/orders/subscriptions/billing",
    "topics/orders/subscriptions/audit",
    "topics/api-logs",
    "topics/api-logs/subscriptions/analytics",
    "queues/alerts",
]


def _with_authoring_api(step):
    def run(client):
        authoring._create(client)
        return step(client)

    return run


def _journeys(broker: httpx.Client | None) -> dict:
    journeys = {
        "overview": _with_authoring_api(authoring._overview),
        "set-edit": _with_authoring_api(authoring._editor),
        "copilot": _with_authoring_api(authoring._copilot),
        "vscode": _with_authoring_api(authoring._vscode),
        "expressions": expressions_graphql.expressions,
        "role-filters": expressions_graphql.role_filters,
        "fragments": expressions_graphql.fragments,
        "named-values": lambda client: expressions_graphql.named_values(client, None),
        "errors": expressions_graphql.errors,
        "graphql": expressions_graphql.graphql,
        "throttling": throttling.run,
        "external-composition": external_composition.run,
    }
    if broker is not None:
        journeys["external-services"] = lambda client: verify.external(client, broker)
        journeys["service-bus"] = lambda client: verify.messaging(client, broker)
        journeys["logging"] = lambda client: verify.logging(client, broker)
    return journeys


def _attempt(journey, client: LiveClient) -> dict:
    try:
        return {"outcome": "passed", "result": journey(client)}
    except NotOnAzure as error:
        return {"outcome": "simulator-only", "detail": str(error)}
    except Exception as error:  # noqa: BLE001 - every failure is reported, none stops the run
        frames = [frame for frame in traceback.extract_tb(error.__traceback__) if "apim-policies" in frame.filename]
        where = frames[-1] if frames else traceback.extract_tb(error.__traceback__)[-1]
        return {
            "outcome": "failed",
            "error": f"{type(error).__name__}: {str(error)[:700]}",
            "at": f"{Path(where.filename).name}:{where.lineno}",
            "line": (where.line or "")[:300],
        }


def main(names: list[str]) -> int:
    base = os.environ.get("POLICY_BROKER_BASE")
    broker = httpx.Client(base_url=base, timeout=10, trust_env=False) if base else None
    journeys = _journeys(broker)
    unknown = [name for name in names if name not in journeys]
    if unknown:
        print(f"Unknown or unavailable journeys: {', '.join(unknown)}. Available: {', '.join(journeys)}")
        return 2
    if broker is not None:
        for entity in BROKER_ENTITIES:
            broker.put("/" + entity, headers=verify.BROKER_ADMIN).raise_for_status()
    client = LiveClient()
    global_policy = client.arm.get("/policies/policy", params={"format": "rawxml"})["properties"]["value"]
    outcomes = {}
    try:
        for name in names or list(journeys):
            client.log.clear()
            record = {"journey": name, **_attempt(journeys[name], client), "refusals": list(client.log)}
            outcomes[name] = record["outcome"]
            print(json.dumps(record, default=str), flush=True)
            # Whatever a journey did, the service-wide policy goes back to what it was.
            client.arm.put("/policies/policy", {"properties": {"format": "rawxml", "value": global_policy}})
    finally:
        problems = client.cleanup()
    print(json.dumps({"summary": outcomes, "cleanup_problems": problems}))
    return 0 if all(outcome != "failed" for outcome in outcomes.values()) and not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
