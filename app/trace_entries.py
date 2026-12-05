"""Trace entries as a live APIM's listTrace returns them.

Azure answers ``gateways/managed/listTrace`` with the service name, a trace id
and ``traceEntries``: one list per policy section that ran, each entry naming
its ``source`` (a policy, or a gateway stage such as ``api-inspector`` and
``request-forwarder``) with a ``timestamp``, the time ``elapsed`` since the
request arrived, and ``data``.

Each builder below returns the ``data`` Azure recorded for one source, copied
from traces of a Developer-tier service (2026-12-05). A policy with no builder
here adds no entry: the trace is then shorter than Azure's, never different.

This module imports nothing from the gateway, so anything can import it.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

SECTIONS = ("inbound", "backend", "outbound", "on-error")

# .NET's HttpStatusCode names, where a code has only one.
_STATUS_NAMES = {
    200: "OK",
    201: "Created",
    202: "Accepted",
    204: "NoContent",
    400: "BadRequest",
    401: "Unauthorized",
    403: "Forbidden",
    404: "NotFound",
    405: "MethodNotAllowed",
    409: "Conflict",
    410: "Gone",
    412: "PreconditionFailed",
    415: "UnsupportedMediaType",
    500: "InternalServerError",
    501: "NotImplemented",
    502: "BadGateway",
    503: "ServiceUnavailable",
    504: "GatewayTimeout",
}


def entry(started: float, section: str, source: str, data: Any) -> dict[str, Any]:
    """One trace entry, stamped now. `started` is the perf_counter reading when the request arrived."""
    elapsed = max(time.perf_counter() - started, 0.0)
    now = datetime.now(UTC)
    return {
        "section": section,
        "source": source,
        # .NET round-trip times carry seven decimal places.
        "timestamp": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}0Z",
        "elapsed": f"00:{int(elapsed // 60):02d}:{elapsed % 60:010.7f}",
        "data": data,
    }


def list_trace(service_name: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The listTrace body: entries grouped by section, sections that did not run left out."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for section in SECTIONS:
        found = [
            {key: value for key, value in item.items() if key != "section"}
            for item in entries
            if item["section"] == section
        ]
        if found:
            grouped[section] = found
    return {"serviceName": service_name, "traceId": str(uuid.uuid4()), "traceEntries": grouped}


def header_list(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in pairs]


def status_name(code: int) -> str | None:
    return _STATUS_NAMES.get(code)


# --- gateway stages -----------------------------------------------------------


def inspector_request(*, scheme: str, method: str, url: str, headers: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "request": {
            "scheme": {"received": scheme, "original": scheme},
            "method": method,
            "url": url,
            "headers": header_list(headers),
        }
    }


def inspector_configuration(
    *,
    api_path: str,
    service_url: str | None,
    version: str | None,
    revision: str,
    method: str,
    url_template: str,
    user: str | None,
    product: str | None,
) -> dict[str, Any]:
    target = None
    if service_url:
        parts = urlsplit(service_url)
        default_port = {"http": 80, "https": 443}.get(parts.scheme)
        target = {
            "scheme": parts.scheme,
            "host": parts.hostname or "",
            "port": parts.port or default_port,
            "path": parts.path,
            "queryString": f"?{parts.query}" if parts.query else "",
            "query": {},
            "isDefaultPort": parts.port in (None, default_port),
        }
    return {
        "configuration": {
            "api": {"from": "/" + api_path.strip("/"), "to": target, "version": version, "revision": revision},
            "operation": {"method": method, "uriTemplate": url_template},
            "user": user or "-",
            "product": product or "-",
        }
    }


NOT_GRAPHQL = "Skipping GraphQL creation for non-GraphQL API request"


def request_forwarder(
    *, method: str, url: str, headers: list[tuple[str, str]], timeout_seconds: float, protocol: str | None
) -> dict[str, Any]:
    return {
        "message": (f"Request is being forwarded to the backend service. Timeout set to {timeout_seconds:g} seconds"),
        "request": {
            "method": method,
            "protocol": protocol,
            "url": url,
            "proxyUrl": None,
            "headers": header_list(headers),
            "clientCertificates": [],
        },
    }


def backend_response(*, status_code: int, reason: str, headers: list[tuple[str, str]]) -> dict[str, Any]:
    return {"response": {"status": {"code": status_code, "reason": reason}, "headers": header_list(headers)}}


TRANSFER_RESPONSE = {"message": "Response has been sent to the caller in full"}

# --- policies -----------------------------------------------------------------


def expression_evaluated(expression: str, value: str) -> dict[str, Any]:
    return {"message": "Expression was successfully evaluated.", "expression": expression, "value": value}


def variable_set(name: str, value: str) -> dict[str, Any]:
    return {"message": "Context variable was successfully set.", "name": name, "value": value}


def header_assigned(name: str, value: str) -> dict[str, Any]:
    return {
        "message": "Specified value was assigned to the header (see below).",
        "header": {"name": name, "value": value},
    }


def backend_url_changed(old: str, new: str, request_url: str) -> dict[str, Any]:
    return {
        "message": "Backend service URL was changed.",
        "oldBackendServiceUrl": old,
        "newBackendServiceUrl": new,
        "request": {"url": request_url},
    }


def replaced(source: str, replacement: str) -> str:
    return f"String replacement policy was applied: `{source}` => `{replacement}`."


def method_set(method: str) -> str:
    return f"Request method was set to {method}"


def status_set(code: int, reason: str) -> dict[str, Any]:
    return {"message": [f"Response status code was set to {code}", f"Response status reason was set to '{reason}'"]}


BODY_SET = "Set-Body policy was applied"


def response_returned(code_name: str, reason: str, headers: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "message": "Return response was applied",
        "response": {"status": {"code": code_name, "reason": reason}, "headers": header_list(headers)},
    }


def request_sent(
    *, method: str, url: str, variable: str, code_name: str, reason: str, headers: list[tuple[str, str]]
) -> dict[str, Any]:
    return {
        "message": f"{method} request to '{url}' has been sent, result stored in '{variable}' variable.",
        "statusCode": code_name,
        "statusReason": reason,
        "headers": header_list(headers),
    }
