"""The policies that choose or call a backend.

set-backend-service, forward-request and send-request, with their parsers.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from xml.etree.ElementTree import Element

import httpx
from fastapi import HTTPException

from app import trace_entries
from app.apim_expr import CalloutResponse, is_apim_expression
from app.policy_authentication import AuthenticationCertificate, issue_local_managed_identity_token
from app.policy_errors import PolicyConnectionError
from app.policy_model import IN_WAIT, MultiValueMap, PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_rewrite import SetHeader, _parse_set_body, _parse_set_header
from app.policy_values import (
    _policy_bool,
    _policy_float,
    _record_entry,
    _record_send_request,
    _record_step,
    _record_variable_write,
    _static_policy_name,
    _text_or_empty,
    render_policy_value,
)
from app.workspaces import backend_visible_to_api


@dataclass(frozen=True)
class SetBackendService(PolicyNode):
    base_url: str | None = None
    backend_id: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        resolved_backend_id = render_policy_value(self.backend_id or "", req, runtime) if self.backend_id else None
        resolved_base_url = render_policy_value(self.base_url or "", req, runtime) if self.base_url else None

        if resolved_backend_id:
            self._select_backend_id(req, runtime, resolved_backend_id)
            return None

        if not resolved_base_url:
            raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
        previous = str(req.variables.get("selected_backend_url") or req.variables.get("_api_service_url") or "")
        req.variables["selected_backend_url"] = resolved_base_url
        if previous:
            api_path = "/" + str((req.variables.get("_expression_api") or {}).get("Path") or "").strip("/")
            operation_path = req.path.removeprefix(api_path) if api_path != "/" else req.path
            changed = trace_entries.backend_url_changed(previous, resolved_base_url, resolved_base_url + operation_path)
            _record_entry(runtime, req, "set-backend-service", changed)
        if runtime and runtime.trace is not None:
            runtime.trace.selected_backend = {"base_url": resolved_base_url}
        _record_step(runtime, "set-backend-service", {"base_url": resolved_base_url})
        return None

    def _select_backend_id(self, req: PolicyRequest, runtime: PolicyRuntime | None, backend_id: str) -> None:
        req.variables["selected_backend_id"] = backend_id
        if runtime and runtime.gateway_config:
            gateway_config = runtime.gateway_config
            backend = gateway_config.backends.get(backend_id)
            # A workspace backend is invisible outside its workspace, which
            # also covers backend IDs chosen by a policy expression.
            if backend is None or not backend_visible_to_api(
                gateway_config, backend_id, str(req.variables.get("api_id") or "") or None
            ):
                raise HTTPException(status_code=500, detail=f"Unknown backend: {backend_id}")
            req.variables["selected_backend_url"] = backend.url
        if runtime and runtime.trace is not None:
            runtime.trace.selected_backend = {"backend_id": backend_id}
        _record_step(runtime, "set-backend-service", {"backend_id": backend_id})


_CLIENT_DEFAULT_HEADERS = ("accept", "accept-encoding", "connection", "user-agent")


def build_outgoing_request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: MultiValueMap,
    body: bytes | None,
    timeout: httpx.Timeout | float,
    caller: str,
    params: tuple[tuple[str, str], ...] | None = None,
) -> httpx.Request:
    """A request the gateway sends: what the caller and the policies set, and nothing httpx would add.

    A live gateway sends no Accept, Accept-Encoding or User-Agent of its own, and
    adds the caller's address to X-Forwarded-For, also after a policy replaced it
    and also on a send-request (2026-12-11).
    """
    sent = httpx.Headers(
        [(key, value) for key, value in headers.as_header_pairs() if key.lower() != "content-length"],
        encoding="latin-1",
    )
    request = _request_without_client_merge(client, method, url, sent, headers, body, timeout, params)
    merged = request is None
    if request is None:
        request = client.build_request(method, url, content=body, headers=sent, params=params, timeout=timeout)
    forwarded_for = request.headers.get("x-forwarded-for", "")
    if caller and forwarded_for.rpartition(",")[2].strip() != caller:
        request.headers["x-forwarded-for"] = f"{forwarded_for},{caller}" if forwarded_for else caller
    if merged:
        for name in _CLIENT_DEFAULT_HEADERS:
            if name not in headers:
                request.headers.pop(name, None)
    return request


def _request_without_client_merge(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    sent: httpx.Headers,
    headers: MultiValueMap,
    body: bytes | None,
    timeout: httpx.Timeout | float,
    params: tuple[tuple[str, str], ...] | None,
) -> httpx.Request | None:
    """The request `client.build_request` would give, less the client defaults removed after, or None.

    build_request copies the client's header list, removes the names `sent`
    sets, appends `sent`, and the Request copies that list twice more before
    the defaults a live gateway does not send are deleted one name at a time.
    This builds the same list once. It returns None, for the general path,
    whenever the client would merge anything else: query parameters, cookies,
    a relative URL against a base URL, or `params` of our own. A non-ASCII
    header name, or a client header with non-ASCII bytes, also goes the
    general way, which raises or detects the header encoding as it did.
    tests/test_outgoing_request_fast_path.py compares the two paths.
    """
    if params is not None or client.params or client.cookies:
        return None
    client_items = client.headers.raw
    if not all(name.isascii() and value.isascii() for name, value in client_items):
        return None
    sent_items = sent.raw
    if not all(name.isascii() for name, _ in sent_items):
        return None
    target = httpx.URL(url)
    if target.is_relative_url:
        return None
    overridden = {name.lower() for name, _ in sent_items}
    kept = [
        (name, value)
        for name, value in client_items
        if (lowered := name.lower()) not in overridden
        and not (lowered.decode("ascii") in _CLIENT_DEFAULT_HEADERS and lowered.decode("ascii") not in headers)
    ]
    return httpx.Request(
        method,
        target,
        content=body,
        headers=kept + sent_items,
        extensions={"timeout": httpx.Timeout(timeout).as_dict()},
    )


@dataclass(frozen=True)
class ForwardRequest(PolicyNode):
    """Configure the backend forward operation for this policy request."""

    timeout: str | None = None
    timeout_ms: str | None = None
    follow_redirects: str | None = None
    buffer_request_body: str | None = None
    buffer_response: str | None = None
    fail_on_error_status_code: str | None = None
    http_version: str | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        pending = req.variables.pop("_pending_backend_refusal", None)
        if pending is not None:
            # An llm-token-limit estimate refusal, made as the call goes to the backend.
            refusal, error_variables = pending
            req.variables["_llm_refused_at_forward"] = True
            req.variables["_policy_step"] = "llm-token-limit"
            req.variables.update({name: value for name, value in error_variables.items() if value is not None})
            return refusal
        if self.timeout_ms is not None:
            timeout_seconds = _policy_float(self.timeout_ms, req, runtime) / 1000
        else:
            timeout_seconds = _policy_float(self.timeout, req, runtime, default=300.0)
        if timeout_seconds < 0:
            raise HTTPException(status_code=500, detail="forward-request timeout must be non-negative")

        http_version = render_policy_value(self.http_version or "1", req, runtime).strip().lower()
        if http_version not in {"1", "2", "2or1"}:
            raise HTTPException(status_code=500, detail=f"Unsupported forward-request http-version: {http_version}")

        req.variables["_forward_request_timeout_seconds"] = timeout_seconds
        req.variables["_forward_request_follow_redirects"] = _policy_bool(
            self.follow_redirects, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_request_body"] = _policy_bool(
            self.buffer_request_body, req, runtime, default=False
        )
        req.variables["_forward_request_buffer_response"] = _policy_bool(
            self.buffer_response, req, runtime, default=True
        )
        req.variables["_forward_request_fail_on_error_status_code"] = _policy_bool(
            self.fail_on_error_status_code, req, runtime, default=False
        )
        req.variables["_forward_request_http_version"] = http_version
        req.variables["_forward_request_present"] = True
        _record_step(
            runtime,
            "forward-request",
            {
                "timeout_seconds": timeout_seconds,
                "follow_redirects": req.variables["_forward_request_follow_redirects"],
                "buffer_request_body": req.variables["_forward_request_buffer_request_body"],
                "buffer_response": req.variables["_forward_request_buffer_response"],
                "fail_on_error_status_code": req.variables["_forward_request_fail_on_error_status_code"],
                "http_version": http_version,
            },
        )
        return None

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Elsewhere the pipeline calls the backend after the section; in a wait it is called beside the siblings."""
        out = self.apply(req, runtime)
        if out is None and IN_WAIT.get() and runtime is not None and runtime.forward is not None:
            await runtime.forward()
        return out


@dataclass(frozen=True)
class SendRequest(PolicyNode):
    mode: str
    response_variable_name: str
    timeout: str | None = None
    ignore_error: bool = False
    url: str | None = None
    method: str | None = None
    headers: list[SetHeader] = field(default_factory=list)
    body: str | None = None
    authentication_certificate_thumbprint: str | None = None
    authentication_managed_identity_resource: str | None = None
    authentication_managed_identity_client_id: str | None = None
    authentication_managed_identity_output_token_variable_name: str | None = None
    authentication_managed_identity_ignore_error: bool = False

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        raise RuntimeError("send-request must be executed through apply_async")

    def _build_callout_request(
        self, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> tuple[str, str, PolicyRequest]:
        """Assemble the outbound call: its URL, method, headers and body.

        `mode="copy"` starts from the inbound request; anything else starts from
        an empty GET. Either way the policy's own set-header and set-body nodes
        are applied on top.
        """
        mode = (render_policy_value(self.mode, req, runtime) or "new").lower()
        if mode not in {"new", "copy"}:
            raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
        copying = mode == "copy"

        url, method = self._callout_target(req, runtime, copying)

        temp_req = PolicyRequest(
            method=req.method,
            path=req.path,
            query=dict(req.query),
            headers=dict(req.headers) if copying else {},
            variables={
                key: value for key, value in req.variables.items() if not key.startswith("_authentication_certificate_")
            },
            policy_variables=dict(req.policy_variables),
            body=req.body if copying and not req.in_outbound else b"",
            section=req.section,
        )
        expression_headers = temp_req.variables.get("_request_headers")
        if isinstance(expression_headers, MultiValueMap):
            temp_req.variables["_request_headers"] = expression_headers.copy()
        for header in self.headers:
            header.apply(temp_req, runtime)
        if self.body is not None:
            temp_req.body = render_policy_value(self.body, req, runtime).encode("utf-8")

        self._apply_callout_authentication(temp_req, req, runtime)
        return url, method, temp_req

    def _callout_target(self, req: PolicyRequest, runtime: PolicyRuntime | None, copying: bool) -> tuple[str, str]:
        url = str(req.variables.get("original_request_url") or "") if copying else ""
        if self.url is not None:
            url = render_policy_value(self.url, req, runtime)
        if not url:
            raise HTTPException(status_code=500, detail="send-request requires set-url")

        method = req.method if copying else "GET"
        if self.method is not None:
            method = render_policy_value(self.method, req, runtime).upper()
        return url, method

    def _apply_callout_authentication(
        self, temp_req: PolicyRequest, req: PolicyRequest, runtime: PolicyRuntime | None
    ) -> None:
        """Apply local adaptations for callout authentication policies."""
        resource = self.authentication_managed_identity_resource
        if resource is not None and not self._apply_managed_identity(temp_req, req, runtime, resource):
            return
        if self.authentication_certificate_thumbprint is not None:
            AuthenticationCertificate(thumbprint=self.authentication_certificate_thumbprint).apply(temp_req, runtime)

    def _apply_managed_identity(
        self, temp_req: PolicyRequest, req: PolicyRequest, runtime: PolicyRuntime | None, template: str
    ) -> bool:
        """False when the policy stops here, without going on to the certificate."""
        resource = render_policy_value(template, req, runtime)
        if not resource:
            if self.authentication_managed_identity_output_token_variable_name:
                req.policy_variables[self.authentication_managed_identity_output_token_variable_name] = None
            if self.authentication_managed_identity_ignore_error:
                return False
            raise HTTPException(status_code=500, detail="send-request managed identity token acquisition failed")
        token = self._callout_identity_token(resource, runtime)
        if token is None:
            return False
        temp_req.headers["authorization"] = f"Bearer {token}"
        if self.authentication_managed_identity_output_token_variable_name:
            req.policy_variables[self.authentication_managed_identity_output_token_variable_name] = token
            _record_variable_write(
                runtime,
                self.authentication_managed_identity_output_token_variable_name,
                token,
                "send-request",
            )
        return True

    def _callout_identity_token(self, resource, runtime):
        try:
            return issue_local_managed_identity_token(
                resource,
                self.authentication_managed_identity_client_id,
                config=runtime.gateway_config if runtime else None,
            )
        except HTTPException:
            if self.authentication_managed_identity_ignore_error:
                return None
            raise

    def _response_variable_name(self, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
        name = render_policy_value(self.response_variable_name, req, runtime).strip()
        if not name:
            raise HTTPException(status_code=500, detail="send-request response-variable-name evaluated to empty")
        return name

    def _record_ignored_error(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, url: str, method: str, exc: Exception
    ) -> None:
        """Record a failed callout the policy asked to tolerate."""
        response_variable_name = self._response_variable_name(req, runtime)
        req.policy_variables[response_variable_name] = None
        _record_variable_write(runtime, response_variable_name, None, "send-request")
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status": "ignored-error",
                "error": str(exc),
                "response_variable_name": response_variable_name,
            },
        )

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Make a side call and store its response in a policy variable."""
        if runtime is None or runtime.http_client is None:
            raise HTTPException(status_code=500, detail="send-request requires an HTTP client")

        url, method, temp_req = self._build_callout_request(req, runtime)
        timeout = float(render_policy_value(self.timeout or "60", req, runtime)) if self.timeout else 60.0

        runtime.missed_cache_keys.clear()  # the request waits here; see CacheLookupValue
        try:
            callout_client = runtime.http_client
            if runtime.tls_client_pool is not None and runtime.gateway_config is not None:
                from app.certificate_security import selected_backend_certificate
                from app.config import BackendConfig

                backend = BackendConfig(url=url)
                certificate = selected_backend_certificate(backend, temp_req.variables, runtime.gateway_config)
                callout_client = runtime.tls_client_pool.client_for(backend, callout_client, certificate)
            outgoing = build_outgoing_request(
                callout_client,
                method,
                url,
                headers=temp_req.headers,
                body=temp_req.body,
                timeout=timeout,
                caller=str(req.variables.get("_forwarding_client") or ""),
            )
            response = await callout_client.send(outgoing)
        except httpx.RequestError as exc:
            if not self.ignore_error:
                raise PolicyConnectionError(exc, policy="send-request") from exc
            self._record_ignored_error(req, runtime, url=url, method=method, exc=exc)
            return None

        callout = CalloutResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            content=response.content,
            reason=response.reason_phrase,
        )
        response_variable_name = self._response_variable_name(req, runtime)
        req.policy_variables[response_variable_name] = callout
        _record_variable_write(runtime, response_variable_name, callout, "send-request")
        code_name = trace_entries.status_name(response.status_code)
        if code_name:
            sent = trace_entries.request_sent(
                method=method,
                url=url,
                variable=response_variable_name,
                code_name=code_name,
                reason=response.reason_phrase,
                headers=list(response.headers.items()),
            )
            _record_entry(runtime, req, "send-request", sent)
        _record_send_request(
            runtime,
            {
                "url": url,
                "method": method,
                "status_code": response.status_code,
                "response_variable_name": response_variable_name,
            },
        )
        return None


def _parse_set_backend_service(el: Element) -> SetBackendService:
    service_fabric = sorted(name for name in el.attrib if name.startswith("sf-"))
    if service_fabric:
        raise HTTPException(
            status_code=500,
            detail=f"set-backend-service Service Fabric attributes are unsupported: {service_fabric[0]}",
        )
    base_url = el.attrib.get("base-url")
    backend_id = el.attrib.get("backend-id")
    if not base_url and not backend_id:
        raise HTTPException(status_code=500, detail="set-backend-service requires backend-id or base-url")
    return SetBackendService(base_url=base_url, backend_id=backend_id)


def _parse_forward_request(el: Element) -> ForwardRequest:
    timeout = el.attrib.get("timeout")
    timeout_ms = el.attrib.get("timeout-ms")
    if timeout is not None and timeout_ms is not None:
        raise HTTPException(status_code=500, detail="forward-request cannot specify both timeout and timeout-ms")
    return ForwardRequest(
        timeout=timeout,
        timeout_ms=timeout_ms,
        follow_redirects=el.attrib.get("follow-redirects"),
        buffer_request_body=el.attrib.get("buffer-request-body"),
        buffer_response=el.attrib.get("buffer-response"),
        fail_on_error_status_code=el.attrib.get("fail-on-error-status-code"),
        http_version=el.attrib.get("http-version"),
    )


def _required_send_request_child(el: Element, tag: str) -> None:
    child = el.find(tag)
    if child is None or not _text_or_empty(child):
        raise HTTPException(status_code=500, detail="send-request mode=new requires set-url and set-method")


def _validate_send_request_shape(el: Element, mode: str) -> None:
    if not is_apim_expression(mode) and mode.lower() not in {"new", "copy"}:
        raise HTTPException(status_code=500, detail="send-request mode must be new or copy")
    if not is_apim_expression(mode) and mode.lower() == "new":
        _required_send_request_child(el, "set-url")
        _required_send_request_child(el, "set-method")
    if el.find("proxy") is not None:
        # Learn specifies that proxy routes the callout but not how a shared
        # client should apply per-policy proxy credentials; reject rather than
        # silently dropping the documented child.
        raise HTTPException(status_code=500, detail="send-request proxy is unsupported by the simulator")
    auth_cert_el = el.find("authentication-certificate")
    if auth_cert_el is not None and not auth_cert_el.attrib.get("thumbprint"):
        raise HTTPException(status_code=500, detail="send-request authentication-certificate requires thumbprint")
    auth_mi_el = el.find("authentication-managed-identity")
    if auth_mi_el is not None and not auth_mi_el.attrib.get("resource"):
        raise HTTPException(status_code=500, detail="send-request authentication-managed-identity requires resource")


def _parse_send_request(el: Element) -> SendRequest:
    response_variable_name = (el.attrib.get("response-variable-name") or "").strip()
    if not response_variable_name:
        raise HTTPException(status_code=500, detail="send-request missing response-variable-name")
    mode = str(el.attrib.get("mode") or "new").strip()
    _validate_send_request_shape(el, mode)
    auth_cert_el = el.find("authentication-certificate")
    auth_mi_el = el.find("authentication-managed-identity")
    return SendRequest(
        mode=mode,
        response_variable_name=response_variable_name,
        timeout=el.attrib.get("timeout"),
        ignore_error=str(el.attrib.get("ignore-error") or "false").lower() == "true",
        url=_text_or_empty(el.find("set-url")) if el.find("set-url") is not None else None,
        method=_text_or_empty(el.find("set-method")) if el.find("set-method") is not None else None,
        headers=[_parse_set_header(item) for item in el.findall("set-header")],
        body=(_parse_set_body(body_el).value if (body_el := el.find("set-body")) is not None else None),
        authentication_certificate_thumbprint=(
            str(auth_cert_el.attrib.get("thumbprint"))
            if auth_cert_el is not None and auth_cert_el.attrib.get("thumbprint")
            else None
        ),
        authentication_managed_identity_resource=(
            str(auth_mi_el.attrib.get("resource"))
            if auth_mi_el is not None and auth_mi_el.attrib.get("resource")
            else None
        ),
        authentication_managed_identity_client_id=(
            _static_policy_name(auth_mi_el, "client-id", "send-request authentication-managed-identity")
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_output_token_variable_name=(
            _static_policy_name(
                auth_mi_el,
                "output-token-variable-name",
                "send-request authentication-managed-identity",
            )
            if auth_mi_el is not None
            else None
        ),
        authentication_managed_identity_ignore_error=(
            str(auth_mi_el.attrib.get("ignore-error") or "false").lower() == "true" if auth_mi_el is not None else False
        ),
    )
