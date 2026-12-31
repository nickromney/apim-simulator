"""The policies that answer without a backend: return-response and mock-response, with their parsers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app import trace_entries
from app.apim_expr import CalloutResponse
from app.policy_model import MultiValueMap, PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_rewrite import SetBody, SetHeader, _parse_set_body, _parse_set_header
from app.policy_schema import _declared_response, _schema_definition, _schema_sample
from app.policy_values import _record_entry, _record_step, _static_policy_name, _text_or_empty, render_policy_value


@dataclass(frozen=True)
class _ReturnResponseStatus:
    code: str
    reason: str | None


def _name_source(req: PolicyRequest, policy: str) -> None:
    """The policy `context.LastError.Source` names if the next step fails."""
    req.variables["_policy_step"] = req.variables["_policy_source"] = policy


@dataclass(frozen=True)
class ReturnResponse(PolicyNode):
    response_variable_name: str | None = None
    actions: tuple[SetHeader | SetBody | _ReturnResponseStatus, ...] = ()

    @staticmethod
    def _record_returned(
        runtime: PolicyRuntime | None, req: PolicyRequest, built: PolicyRequest, reason: str | None
    ) -> None:
        """Trace the response as built, where Azure's wording for its status is known."""
        code_name = trace_entries.status_name(built.response_status_code or 200)
        if not code_name or not reason:
            return
        headers = list(built.headers.as_header_pairs())
        if built.response_body:
            headers.append(("Content-Length", str(len(built.response_body))))
        _record_entry(runtime, req, "return-response", trace_entries.response_returned(code_name, reason, headers))

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        source = req.policy_variables.get(self.response_variable_name) if self.response_variable_name else None
        if self.response_variable_name and not isinstance(source, CalloutResponse):
            raise HTTPException(
                status_code=500,
                detail=f"return-response response variable is not a response: {self.response_variable_name}",
            )

        if isinstance(source, CalloutResponse):
            status_code = source.StatusCode
            out_headers = MultiValueMap(dict(source.Headers))
            response_body = source.Body.AsString().encode("utf-8")
            reason = source.ReasonPhrase or None
        else:
            status_code = 200
            out_headers = MultiValueMap()
            response_body = b""
            reason = None

        temp_req = PolicyRequest(
            method=req.method,
            path=req.path,
            query=dict(req.query),
            headers=out_headers,
            variables=req.variables,
            policy_variables=req.policy_variables,
            # Expressions in the response still read the original request body,
            # for example to copy a JSON-RPC id into the reply.
            body=req.body,
            response_status_code=status_code,
            response_headers=out_headers,
            response_body=response_body,
            response_media_type=req.response_media_type,
            section=req.section,
        )
        for action in self.actions:
            if isinstance(action, _ReturnResponseStatus):
                temp_req.response_status_code = int(render_policy_value(action.code, temp_req, runtime))
                reason = render_policy_value(action.reason, temp_req, runtime) if action.reason is not None else None
                if reason:
                    status_entry = trace_entries.status_set(temp_req.response_status_code, reason)
                    _record_entry(runtime, req, "set-status", status_entry)
            elif isinstance(action, SetHeader):
                # A failure in here is the inner policy's (a live gateway, 2026-12-11 and 2026-12-17).
                _name_source(req, "set-header")
                action.apply(temp_req, runtime)
                _name_source(req, "return-response")
            else:
                _name_source(req, "set-body")
                temp_req.response_body = render_policy_value(action.value, temp_req, runtime).encode("utf-8")
                _name_source(req, "return-response")
                _record_entry(runtime, req, "set-body", trace_entries.BODY_SET)

        _record_step(runtime, "return-response", {"status_code": temp_req.response_status_code or 200})
        self._record_returned(runtime, req, temp_req, reason)
        return ResponseSpec(
            status_code=temp_req.response_status_code or 200,
            headers=out_headers,
            body=temp_req.response_body,
            media_type=temp_req.response_media_type or out_headers.get("content-type"),
            reason=reason,
        )


def _indented_json(value: Any) -> bytes:
    """JSON as a live gateway returned a mock example: two-space indent, CRLF lines (2026-12-11)."""
    return json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\r\n").encode("utf-8")


def _encode_mock_response_example(value: Any, *, content_type: str | None) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        if content_type and "json" in content_type.lower():
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return value.encode("utf-8")
            return _indented_json(parsed)
        return value.encode("utf-8")
    if content_type and "json" in content_type.lower():
        return _indented_json(value)
    return str(value).encode("utf-8")


def _mock_operation(req: PolicyRequest, runtime: PolicyRuntime | None) -> Any | None:
    """The catalogue operation this request maps to, if it can be resolved.

    Mocking is driven by the API catalogue, so a route with no api/operation
    pair, or one naming something absent, has no sample to return.
    """
    if runtime is None or runtime.gateway_config is None:
        return None
    api_id = str(req.variables.get("api_id") or "")
    operation_id = str(req.variables.get("operation_id") or "")
    if not api_id or not operation_id:
        return None
    api = runtime.gateway_config.apis.get(api_id)
    if api is None:
        return None
    return api.operations.get(operation_id)


def _mock_representation(operation: Any, *, status_code: int, content_type: str | None) -> Any | None:
    """The response representation to mock.

    Select the exact status response first, then the OpenAPI default response.
    A requested content type must also match exactly,
    case-insensitively; otherwise the response has no content.
    """
    response = _declared_response(operation, status_code)
    if response is None:
        return None

    representations = list(response.representations)
    if not representations:
        return None
    if content_type:
        return next((r for r in representations if r.content_type.lower() == content_type.lower()), None)
    return representations[0]


def _mock_schema_sample(api_id: str, operation: Any, representation: Any, runtime: PolicyRuntime) -> Any | None:
    schema_id = getattr(representation, "schema_id", None)
    if not schema_id or runtime.gateway_config is None:
        return None
    api = runtime.gateway_config.apis.get(api_id)
    if api is None or "json" not in representation.content_type.lower():
        return None
    schema = api.schemas.get(schema_id)
    if schema is None:
        return None
    root = _schema_definition(schema, schema_id)
    if root is None:
        try:
            root = json.loads(schema.value) if schema.value else None
        except (TypeError, json.JSONDecodeError):
            root = None
    definitions = getattr(schema, "definitions", {}) or getattr(schema, "components", {}).get("schemas", {})
    return _schema_sample(root, definitions if isinstance(definitions, dict) else {}, set())


def _mock_response_sample(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    status_code: int,
    content_type: str | None,
) -> tuple[bytes, str | None]:
    """The body a `mock-response` should return, from the API catalogue."""
    # With no example to return, a live gateway answered with no body and no Content-Type (2026-12-11).
    operation = _mock_operation(req, runtime)
    if operation is None:
        return b"", None

    representation = _mock_representation(operation, status_code=status_code, content_type=content_type)
    if representation is None:
        return b"", None

    resolved_content_type = content_type or representation.content_type
    for example in representation.examples:
        if example.value is not None:
            return (
                _indented_json(example.value)
                if example.value_format == "json"
                else _encode_mock_response_example(example.value, content_type=resolved_content_type),
                resolved_content_type,
            )
    if runtime is not None:
        api_id = str(req.variables.get("api_id") or "")
        schema_sample = _mock_schema_sample(api_id, operation, representation, runtime)
        if schema_sample is not None:
            return _encode_mock_response_example(
                schema_sample, content_type=resolved_content_type
            ), resolved_content_type
    return b"", resolved_content_type


@dataclass(frozen=True)
class MockResponse(PolicyNode):
    status_code: int = 200
    content_type: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        body, media_type = _mock_response_sample(
            req,
            runtime,
            status_code=self.status_code,
            content_type=self.content_type,
        )
        headers: dict[str, str] = {}
        if media_type:
            headers["content-type"] = media_type
        _record_step(
            runtime,
            "mock-response",
            {
                "status_code": self.status_code,
                "content_type": media_type,
                "has_body": bool(body),
            },
        )
        return ResponseSpec(
            status_code=self.status_code,
            headers=headers,
            body=body,
            media_type=media_type,
        )


def _parse_return_response(el: Element) -> ReturnResponse:
    response_variable_name = _static_policy_name(el, "response-variable-name", "return-response")
    actions: list[SetHeader | SetBody | _ReturnResponseStatus] = []
    for child in el:
        if child.tag == "set-status":
            code = child.attrib.get("code")
            if not code:
                raise HTTPException(status_code=500, detail="set-status requires code")
            actions.append(_ReturnResponseStatus(code=code, reason=child.attrib.get("reason")))
        elif child.tag == "set-header":
            actions.append(_parse_set_header(child))
        elif child.tag == "set-body":
            actions.append(_parse_set_body(child))
        elif child.tag == "body":
            # Kept for existing simulator policies; APIM documents set-body.
            actions.append(SetBody(value=_text_or_empty(child)))
        else:
            raise HTTPException(status_code=500, detail=f"return-response unsupported element: {child.tag}")
    return ReturnResponse(response_variable_name=response_variable_name, actions=tuple(actions))


def _parse_mock_response(el: Element) -> MockResponse:
    status_code = int(el.attrib.get("status-code") or "200")
    content_type = el.attrib.get("content-type")
    return MockResponse(status_code=status_code, content_type=content_type)
