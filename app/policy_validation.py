"""The validation policies.

validate-content, validate-parameters, validate-headers and
validate-status-code, with their parsers. Schemas are resolved and checked in
`app.policy_schema`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from xml.etree.ElementTree import Element

from fastapi import HTTPException

from app.policy_model import PolicyNode, PolicyRequest, PolicyRuntime, ResponseSpec
from app.policy_schema import (
    _body_violation,
    _content_schema,
    _declared_response,
    _empty_body_violation,
    _first_schema_error,
    _normalise_json_schema,
    _normalise_json_value,
    _operation_representation,
    _operation_request_metadata,
    _readable_json,
    _SchemaResolution,
    _unreadable_json,
    _validation_message,
)
from app.policy_values import (
    _json_error_response,
    _record_step,
    _reject_unknown_attributes,
    _required_attr,
    evaluate_policy_value,
)

VALIDATION_ACTIONS = ("ignore", "prevent", "detect")


def _validation_action(value: str | None, *, default: str) -> str:
    action = (value or default).strip().lower()
    if action not in VALIDATION_ACTIONS:
        raise HTTPException(status_code=500, detail=f"Unsupported validation action: {action}")
    return action


def _boolean_attribute(value: str | None, *, name: str) -> bool | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized not in {"true", "false"}:
        raise HTTPException(status_code=500, detail=f"Unsupported {name}: {value}")
    return normalized == "true"


# LastError.Reason as a live gateway gave it (tests/fixtures/azure_capture/traces.jsonl).
_VALIDATION_REASONS = {
    ("validate-content", "Unspecified"): "ContentTypeNotDefined",
    ("validate-content", "SizeLimit"): "PayloadTooLarge",
    ("validate-parameters", "Unspecified"): "OperationParameterNotDefined",
    ("validate-headers", "Unspecified"): "ResponseHeaderNotDefined",
    ("validate-status-code", "Unspecified"): "StatusCodeNotDefined",
}


def _header_as_sent(name: str) -> str:
    """A header name with each word capitalised, as a live gateway names it in a refusal."""
    return "-".join(part.capitalize() for part in name.split("-"))


def _record_validation_error(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    policy: str,
    errors_variable_name: str | None,
    name: str,
    error_type: str,
    validation_rule: str,
    details: str,
    action: str,
) -> None:
    error = {
        "Name": name,
        "Type": error_type,
        "ValidationRule": validation_rule,
        "Details": details,
        "Action": action,
    }
    # https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
    # https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
    # The validation docs distinguish private Details in LastError from the
    # public response, and use a different Reason for response validation.
    req.variables["_policy_error_detail"] = details
    req.variables["_policy_error_reason"] = _VALIDATION_REASONS.get(
        (policy, validation_rule), "Response not allowed" if req.in_outbound else "Bad request"
    )
    if errors_variable_name:
        existing = req.variables.get(errors_variable_name)
        errors = existing if isinstance(existing, list) else []
        errors.append(error)
        req.variables[errors_variable_name] = errors
    _record_step(runtime, policy, {"error": error})


def _parameter_values(values: Any, name: str) -> list[str]:
    get_list = getattr(values, "get_list", None)
    if callable(get_list):
        return get_list(name, [])
    if isinstance(values, Mapping):
        value = values.get(name)
        return [] if value is None else [str(value)]
    return []


def _parameter_schema(
    req: PolicyRequest, runtime: PolicyRuntime | None, parameter: Any
) -> tuple[dict[str, Any] | None, _SchemaResolution | None]:
    schema_id = getattr(parameter, "schema_id", None)
    if schema_id:
        resolution = _content_schema(req, runtime, content_type="", schema_id=schema_id, schema_ref=None)
        if resolution is None or resolution.schema is None:
            return None, resolution
        return resolution.schema, None
    return {"type": getattr(parameter, "type", "string")}, None


def _single_parameter_value(value: str | list[str]) -> str:
    """A scalar parameter cannot take repeated values."""
    if isinstance(value, list):
        raise ValueError("Scalar parameters cannot take repeated values")
    return value


_SCALAR_CASTS: dict[str, Callable[[str], Any]] = {"integer": int, "number": float}


def _coerce_parameter_value(value: str | list[str], schema: dict[str, Any]) -> Any:
    value_type = schema.get("type")
    if isinstance(value_type, list):
        value_type = next((item for item in value_type if item != "null"), value_type[0] if value_type else None)
    if value_type == "array":
        if not isinstance(value, list):
            raise ValueError("Array parameters require repeated query values")
        return [_coerce_parameter_value(item, schema.get("items", {})) for item in value]
    # str(): a malformed schema can give an unhashable type, which falls through as before.
    if cast := _SCALAR_CASTS.get(str(value_type)):
        return cast(_single_parameter_value(value))
    if value_type == "boolean":
        lowered = _single_parameter_value(value).casefold()
        if lowered not in {"true", "false"}:
            raise ValueError(f"'{value}' is not a valid boolean")
        return lowered == "true"
    return value


def _typed_parameter_enum(values: list[str], schema: dict[str, Any]) -> list[Any]:
    """ARM metadata stores enum values as strings, even for numeric parameters."""
    typed: list[Any] = []
    for value in values:
        try:
            typed.append(_coerce_parameter_value(value, schema))
        except (TypeError, ValueError):
            # Keep an invalid authored enum member unmatchable rather than
            # turning a metadata error into a failure to parse the caller.
            typed.append(value)
    return typed


# Public response for a validation failure on a response
# https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
_INTERNAL_ERROR_PUBLIC_MESSAGE = "The request could not be processed due to an internal error. Contact the API owner."


@dataclass(frozen=True)
class ValidateContentType:
    content_type: str | None
    validate_as: str
    action: str
    schema_id: str | None = None
    schema_ref: str | None = None
    allow_additional_properties: bool | None = None
    case_insensitive_property_names: bool = False


@dataclass(frozen=True)
class ContentTypeMap:
    any_content_type_value: str | None = None
    missing_content_type_value: str | None = None
    types: tuple[tuple[str | None, str, str | None], ...] = ()


def _json_syntax_details(noun: str, resolution: Any, content_type: str, text: str, exc: json.JSONDecodeError) -> str:
    if resolution is not None and resolution.schema is not None:
        return f"{_nonconforming(noun, resolution.definition_name, content_type)} {_unreadable_json(text, exc)}"
    return (
        f"Body of the {noun} is not valid JSON for content type {content_type}. "
        f"{exc.msg} Line: {exc.lineno}, Position: {exc.colno}"
    )


def _nonconforming(noun: str, definition: str, content_type: str) -> str:
    named = f"the definition {definition}, which" if definition else "the definition which"
    return f"Body of the {noun} does not conform to {named} is associated with the content type {content_type}."


@dataclass(frozen=True)
class ValidateContent(PolicyNode):
    unspecified_content_type_action: str
    max_size: int
    size_exceeded_action: str
    errors_variable_name: str | None = None
    content_types: tuple[ValidateContentType, ...] = ()
    content_type_map: ContentTypeMap | None = None

    @staticmethod
    def _message(req: PolicyRequest) -> tuple[bytes, str, str]:
        """The body, content type and noun this policy validates in this section.

        https://learn.microsoft.com/en-us/azure/api-management/validate-content-policy
        Inbound validates the request; outbound validates the response.
        """
        if req.in_outbound:
            headers = req.response_headers if req.response_headers is not None else req.headers
            content_type = _header_value(headers, "content-type") or req.response_media_type or ""
            return req.response_body, content_type, "Response"
        return req.body, _header_value(req.headers, "content-type"), "Request"

    def _size_failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, body: bytes, noun: str
    ) -> ResponseSpec | None:
        if len(body) <= self.max_size:
            return None
        error_type = f"{noun}Body"
        details = f"{noun} body size {len(body)} exceeds the configured limit of {self.max_size} bytes."
        public = details
        return self._fail(
            req,
            runtime,
            action=self.size_exceeded_action,
            name="",
            error_type=error_type,
            validation_rule="SizeLimit",
            details=details,
            public_message=public,
            status_code=400 if not req.in_outbound else 502,
        )

    def _json_failure(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, *, matched: Any, body: bytes, content_type: str
    ) -> ResponseSpec | None:
        if matched.validate_as != "json" or self._has_no_schema(req, runtime, matched, content_type):
            return None
        noun = "response" if req.in_outbound else "request"
        resolution = _content_schema(
            req,
            runtime,
            content_type=content_type,
            schema_id=matched.schema_id,
            schema_ref=matched.schema_ref,
        )
        try:
            text = _readable_json(body.decode("utf-8"))
            value = json.loads(text) if text else None
        except UnicodeDecodeError:
            details = f"Body of the {noun} is not valid JSON for content type {content_type}"
            return self._nonconforming_body(req, runtime, matched, content_type, details)
        except json.JSONDecodeError as exc:
            details = _json_syntax_details(noun, resolution, content_type, text, exc)
            return self._nonconforming_body(req, runtime, matched, content_type, details)
        if resolution is None:
            return None
        if resolution.schema is None:
            return self._fail(
                req,
                runtime,
                action=matched.action,
                name=content_type if resolution.error_rule == "MissingDefinition" else "",
                error_type=resolution.error_type or ("ResponseBody" if req.in_outbound else "RequestBody"),
                validation_rule=resolution.error_rule or "",
                details=resolution.error_details or "API's schema cannot be resolved.",
                public_message=_INTERNAL_ERROR_PUBLIC_MESSAGE,
            )
        violation = self._schema_violation(matched, resolution.schema, value, text)
        if violation is None:
            return None
        details = f"{_nonconforming(noun, resolution.definition_name, content_type)} {violation}"
        return self._nonconforming_body(req, runtime, matched, content_type, details)

    @staticmethod
    def _schema_violation(matched: Any, schema: dict[str, Any], value: Any, text: str) -> str | None:
        if not text:
            return _empty_body_violation(schema)
        case_insensitive = matched.case_insensitive_property_names
        error = _first_schema_error(
            _normalise_json_schema(
                schema, allow_additional=matched.allow_additional_properties, case_insensitive=case_insensitive
            ),
            _normalise_json_value(value, case_insensitive=case_insensitive),
        )
        return None if error is None else _body_violation(error, text, case_insensitive)

    def _nonconforming_body(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, matched: Any, content_type: str, details: str
    ) -> ResponseSpec | None:
        return self._fail(
            req,
            runtime,
            action=matched.action,
            name=content_type,
            error_type="ResponseBody" if req.in_outbound else "RequestBody",
            validation_rule="IncorrectMessage",
            details=details,
            public_message=details,
        )

    @staticmethod
    def _representation(req: PolicyRequest, runtime: PolicyRuntime | None, content_type: str) -> tuple[bool, Any]:
        """Whether an API operation says which request bodies it takes, and its entry for this content type."""
        if req.in_outbound or runtime is None or runtime.gateway_config is None:
            return False, None
        if runtime.gateway_config.apis.get(str(req.variables.get("api_id") or "")) is None:
            return False, None
        return True, _operation_representation(req, runtime, content_type)

    def _has_no_schema(
        self, req: PolicyRequest, runtime: PolicyRuntime | None, matched: Any, content_type: str
    ) -> bool:
        """With no schema to hold a body to, a live gateway does not read it, so even broken JSON passes."""
        if matched.schema_id or matched.schema_ref or runtime is None or runtime.gateway_config is None:
            return False
        api = runtime.gateway_config.apis.get(str(req.variables.get("api_id") or ""))
        if api is None or api.schemas:
            return False
        declared, representation = self._representation(req, runtime, content_type)
        return declared and not (
            getattr(representation, "schema_id", None) or getattr(representation, "type_name", None)
        )

    def _specified(self, req: PolicyRequest, runtime: PolicyRuntime | None, matched: Any, content_type: str) -> bool:
        """Whether a content type is one the API takes.

        A live gateway goes by the operation's representations. A `content`
        element does not add a type, even with a schema-id, and a declared type
        needs no `content` element.
        """
        declared, representation = self._representation(req, runtime, content_type)
        if not declared or (matched is not None and matched.validate_as != "json"):
            return matched is not None
        return representation is not None

    def _mapped_content_type(self, req: PolicyRequest, runtime: PolicyRuntime | None, content_type: str) -> str:
        mapping = self.content_type_map
        if mapping is None:
            return content_type
        incoming = content_type
        for source, target, condition in mapping.types:
            if source is not None and source.casefold() == incoming.casefold():
                return target
            if condition and bool(evaluate_policy_value(condition, req, runtime)):
                return target
        if mapping.any_content_type_value:
            return mapping.any_content_type_value
        if not incoming and mapping.missing_content_type_value:
            return mapping.missing_content_type_value
        return incoming

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Validate the request (inbound) or response (outbound) body.

        An empty request body is held only to a schema, and only when the caller
        gives its content type. A content type the policy does not declare is
        handled by unspecified-content-type-action, which may well be to ignore it.
        """
        body, raw_content_type, noun = self._message(req)
        if not body and (req.in_outbound or not raw_content_type):
            return None

        outcome = self._size_failure(req, runtime, body=body, noun=noun)
        if outcome is not None:
            return outcome

        content_type = self._mapped_content_type(req, runtime, raw_content_type.split(";", 1)[0].strip()).lower()
        matched = next(
            (
                item
                for item in self.content_types
                if not item.content_type or item.content_type.casefold() == content_type
            ),
            None,
        )
        if not self._specified(req, runtime, matched, content_type):
            if body and self.unspecified_content_type_action != "ignore":
                return self._fail(
                    req,
                    runtime,
                    action=self.unspecified_content_type_action,
                    name=content_type,
                    error_type="ResponseBody" if req.in_outbound else "RequestBody",
                    validation_rule="Unspecified",
                    details=f"Unspecified content type {content_type} is not allowed.",
                    public_message=(
                        _INTERNAL_ERROR_PUBLIC_MESSAGE
                        if req.in_outbound
                        else f"Unspecified content type {content_type} is not allowed."
                    ),
                )
            return None
        if matched is None or matched.action == "ignore":
            return None

        outcome = self._json_failure(req, runtime, matched=matched, body=body, content_type=content_type)
        if outcome is not None:
            return outcome

        _record_step(runtime, "validate-content", {"content_type": content_type, "valid": True})
        return None

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        action: str,
        name: str,
        error_type: str,
        validation_rule: str,
        details: str,
        public_message: str,
        status_code: int = 400,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        _record_validation_error(
            req,
            runtime,
            policy="validate-content",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type=error_type,
            validation_rule=validation_rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        if req.in_outbound:
            # 502 in outbound, with the detail withheld from the client.
            return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)
        return _json_error_response(status_code, public_message)


def _header_value(headers: Mapping[str, str], name: str) -> str:
    wanted = name.casefold()
    return next((value for key, value in headers.items() if key.casefold() == wanted), "")


def _templated_query_parameters(operation: Any, declared: set[str]) -> list[Any]:
    """The parameters an operation's URL template takes from the query string, where an import puts required ones."""
    path, _, query = str(getattr(operation, "url_template", "") or "").partition("?")
    in_path = set(re.findall(r"\{\*?([^{}]+)\}", path))
    in_query = set(re.findall(r"\{([^{}]+)\}", query)) - in_path - declared
    return [item for item in getattr(operation, "template_parameters", []) or [] if item.name in in_query]


@dataclass(frozen=True)
class ValidateParameters(PolicyNode):
    specified_parameter_action: str
    unspecified_parameter_action: str
    errors_variable_name: str | None = None
    headers_specified_action: str | None = None
    headers_unspecified_action: str | None = None
    query_specified_action: str | None = None
    query_unspecified_action: str | None = None
    path_specified_action: str | None = None
    overrides: tuple[tuple[str, str, str], ...] = ()

    def _action_for(
        self,
        *,
        kind: str,
        name: str,
        specified: bool,
        group_action: str | None,
    ) -> str:
        normalised = name.casefold() if kind == "header" else name
        for override_kind, override_name, action in self.overrides:
            if override_kind == kind and override_name == normalised:
                return action
        if group_action is not None:
            return group_action
        return self.specified_parameter_action if specified else self.unspecified_parameter_action

    def _failure(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        kind: str,
        name: str,
        rule: str,
        details: str,
        action: str,
        error_type: str | None = None,
        public_message: str | None = None,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        resolved_error_type = (
            error_type
            or {
                "header": "RequestHeader",
                "query": "QueryParameter",
                "path": "PathParameter",
            }[kind]
        )
        return self._fail(
            req,
            runtime,
            action=action,
            name=name,
            error_type=resolved_error_type,
            validation_rule=rule,
            details=details,
            public_message=public_message,
        )

    def _check_kind(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        kind: str,
        declared: list[Any],
        present: set[str],
        normalise: Any,
        specified_action: str | None,
        unspecified_action: str | None,
    ) -> ResponseSpec | None:
        declared_names = {normalise(param.name) for param in declared}
        for param in declared:
            name = normalise(param.name)
            if param.required and name not in present:
                outcome = self._failure(
                    req,
                    runtime,
                    kind=kind,
                    name=param.name,
                    rule="Required",
                    details=f"Required {kind} parameter {param.name} is missing",
                    action=self._action_for(kind=kind, name=param.name, specified=True, group_action=specified_action),
                )
                if outcome is not None:
                    return outcome
            if name not in present:
                continue
            values = self._values_for_kind(req, kind, param.name)
            outcome = self._validate_parameter(req, runtime, kind, param, values, specified_action)
            if outcome is not None:
                return outcome
        return self._check_unspecified(req, runtime, kind, sorted(present - declared_names), unspecified_action)

    def _check_unspecified(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        kind: str,
        names: list[str],
        unspecified_action: str | None,
    ) -> ResponseSpec | None:
        for name in names:
            outcome = self._failure(
                req,
                runtime,
                kind=kind,
                name=name,
                rule="Unspecified",
                details=(
                    f"Unspecified header {_header_as_sent(name)} is not allowed."
                    if kind == "header"
                    else f"Unspecified {kind} parameter {name} is not allowed."
                ),
                action=self._action_for(kind=kind, name=name, specified=False, group_action=unspecified_action),
            )
            if outcome is not None:
                return outcome
        return None

    @staticmethod
    def _values_for_kind(req: PolicyRequest, kind: str, name: str) -> list[str]:
        sources = {
            "header": req.headers,
            "query": req.query,
            "path": req.variables.get("_matched_parameters", {}),
        }
        return _parameter_values(sources[kind], name)

    def _validate_parameter(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        kind: str,
        parameter: Any,
        values: list[str],
        specified_action: str | None,
    ) -> ResponseSpec | None:
        action = self._action_for(
            kind=kind,
            name=parameter.name,
            specified=True,
            group_action=specified_action,
        )
        if not values:
            return None
        schema, resolution = _parameter_schema(req, runtime, parameter)
        if resolution is not None and resolution.schema is None:
            return self._failure(
                req,
                runtime,
                kind=kind,
                name="",
                rule=resolution.error_rule or "",
                details=resolution.error_details or "API's schema cannot be resolved.",
                action=action,
                error_type="ApiSchema" if resolution.error_rule is None else None,
                public_message=_INTERNAL_ERROR_PUBLIC_MESSAGE,
            )
        if schema is None:
            return None
        if len(values) > 1 and schema.get("type") != "array":
            return self._failure(
                req,
                runtime,
                kind=kind,
                name=parameter.name,
                rule="IncorrectMessage",
                details=f"Request cannot contain multiple values for the {kind} parameter {parameter.name}.",
                action=action,
            )
        if getattr(parameter, "values", None):
            schema = {**schema, "enum": _typed_parameter_enum(parameter.values, schema)}
        value = values if schema.get("type") == "array" else values[0]
        return self._validate_parameter_value(req, runtime, kind, parameter.name, value, schema, action)

    def _validate_parameter_value(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        kind: str,
        name: str,
        value: str | list[str],
        schema: dict[str, Any],
        action: str,
    ) -> ResponseSpec | None:
        try:
            coerced = _coerce_parameter_value(value, schema)
        except (TypeError, ValueError) as exc:
            details = f"Value of the {kind} parameter {name} cannot be parsed according to the definition. {exc}"
            return self._failure(
                req,
                runtime,
                kind=kind,
                name=name,
                rule="IncorrectMessage",
                details=details,
                action=action,
                public_message=details.replace("cannot be parsed", "couldn't be parsed"),
            )
        error = _first_schema_error(schema, coerced)
        if error is None:
            return None
        details = (
            f"Value of the {kind} parameter {name} does not conform to the definition.{_validation_message(error)}"
        )
        return self._failure(
            req,
            runtime,
            kind=kind,
            name=name,
            rule="IncorrectMessage",
            details=details,
            action=action,
            public_message=f"The value of the {kind} parameter {name} does not conform to the definition."
            f"{_validation_message(error)}",
        )

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        """Check headers, query, and path parameters against the operation contract."""
        operation = _operation_request_metadata(req, runtime)
        request_meta = getattr(operation, "request", None)
        query_declared = list(getattr(request_meta, "query_parameters", []) or [])
        query_declared += _templated_query_parameters(operation, {item.name for item in query_declared})
        checks = (
            # A live gateway reports an unspecified query parameter before an unspecified header.
            (
                "query",
                query_declared,
                set(req.query),
                lambda name: name,
                self.query_specified_action,
                self.query_unspecified_action,
            ),
            (
                "header",
                list(getattr(request_meta, "headers", []) or []),
                {name.casefold() for name in req.headers},
                str.casefold,
                self.headers_specified_action,
                self.headers_unspecified_action,
            ),
            (
                "path",
                list(getattr(operation, "template_parameters", []) or []),
                set((req.variables.get("_matched_parameters") or {}).keys()),
                lambda name: name,
                self.path_specified_action,
                None,
            ),
        )
        for kind, declared, present, normalise, specified_action, unspecified_action in checks:
            outcome = self._check_kind(
                req,
                runtime,
                kind=kind,
                declared=declared,
                present=present,
                normalise=normalise,
                specified_action=specified_action,
                unspecified_action=unspecified_action,
            )
            if outcome is not None:
                return outcome
        return None

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        action: str,
        name: str,
        error_type: str,
        validation_rule: str,
        details: str,
        public_message: str | None = None,
    ) -> ResponseSpec | None:
        _record_validation_error(
            req,
            runtime,
            policy="validate-parameters",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type=error_type,
            validation_rule=validation_rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        if req.in_outbound:
            return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)
        return _json_error_response(400, public_message or details)


@dataclass(frozen=True)
class ValidateStatusCode(PolicyNode):
    unspecified_status_code_action: str
    errors_variable_name: str | None = None
    status_codes: tuple[tuple[int, str], ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        status = req.response_status_code
        if status is None:
            return None
        # A status declared for the operation is valid; the per-code override
        # "doesn't take effect" for it.
        # https://learn.microsoft.com/en-us/azure/api-management/validate-status-code-policy
        operation = _operation_request_metadata(req, runtime)
        declared = {resp.status_code for resp in getattr(operation, "responses", []) or []}
        if status in declared or "default" in declared:
            _record_step(runtime, "validate-status-code", {"status_code": status, "declared": True})
            return None
        action = dict(self.status_codes).get(status, self.unspecified_status_code_action)
        if action == "ignore":
            return None
        details = f"Response status code {status} is not allowed."
        _record_validation_error(
            req,
            runtime,
            policy="validate-status-code",
            errors_variable_name=self.errors_variable_name,
            name=str(status),
            error_type="StatusCode",
            validation_rule="Unspecified",
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        # prevent in outbound answers 502 and never leaks the backend response.
        return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)


@dataclass(frozen=True)
class ValidateHeaders(PolicyNode):
    specified_header_action: str
    unspecified_header_action: str
    errors_variable_name: str | None = None
    overrides: tuple[tuple[str, str], ...] = ()

    def _action_for(self, name: str, *, specified: bool) -> str:
        normalised = name.casefold()
        for override_name, action in self.overrides:
            if override_name == normalised:
                return action
        return self.specified_header_action if specified else self.unspecified_header_action

    def _fail(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        *,
        name: str,
        action: str,
        rule: str,
        details: str,
    ) -> ResponseSpec | None:
        if action == "ignore":
            return None
        _record_validation_error(
            req,
            runtime,
            policy="validate-headers",
            errors_variable_name=self.errors_variable_name,
            name=name,
            error_type="ResponseHeader",
            validation_rule=rule,
            details=details,
            action=action,
        )
        if action != "prevent":
            return None
        return _json_error_response(502, _INTERNAL_ERROR_PUBLIC_MESSAGE)

    def _validate_value(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        header: Any,
        values: list[str],
        action: str,
    ) -> ResponseSpec | None:
        if len(values) > 1:
            return self._fail(
                req,
                runtime,
                name=header.name,
                action=action,
                rule="IncorrectMessage",
                details=f"Response cannot contain multiple values for the header {header.name}.",
            )
        schema, resolution = _parameter_schema(req, runtime, header)
        if resolution is not None and resolution.schema is None:
            return self._fail(
                req,
                runtime,
                name="",
                action=action,
                rule=resolution.error_rule or "ValidationError",
                details=resolution.error_details or "API's schema cannot be resolved.",
            )
        if schema is None or not values:
            return None
        if getattr(header, "values", None):
            schema = {**schema, "enum": _typed_parameter_enum(header.values, schema)}
        try:
            coerced = _coerce_parameter_value(values[0], schema)
        except (TypeError, ValueError) as exc:
            return self._fail(
                req,
                runtime,
                name=header.name,
                action=action,
                rule="IncorrectMessage",
                details=f"Value of the header {header.name} couldn't be parsed according to the definition. {exc}",
            )
        error = _first_schema_error(schema, coerced)
        if error is None:
            return None
        return self._fail(
            req,
            runtime,
            name=header.name,
            action=action,
            rule="IncorrectMessage",
            details=(
                f"Value of the header {header.name} does not conform to the definition.{_validation_message(error)}"
            ),
        )

    def _check_declared_headers(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        declared: list[Any],
        headers: Any,
    ) -> ResponseSpec | None:
        present_names = {name.casefold() for name in headers}
        for header in declared:
            if header.required and header.name.casefold() not in present_names:
                outcome = self._fail(
                    req,
                    runtime,
                    name=header.name,
                    action=self._action_for(header.name, specified=True),
                    rule="Required",
                    details=f"Required response header {header.name} is missing.",
                )
                if outcome is not None:
                    return outcome
            if header.name.casefold() in present_names:
                outcome = self._validate_value(
                    req,
                    runtime,
                    header,
                    _parameter_values(headers, header.name),
                    self._action_for(header.name, specified=True),
                )
                if outcome is not None:
                    return outcome
        return None

    def _check_unspecified_headers(
        self,
        req: PolicyRequest,
        runtime: PolicyRuntime | None,
        headers: Any,
        declared_names: set[str],
    ) -> ResponseSpec | None:
        for name in headers:  # in the order received, as a live gateway reports the first
            if name.casefold() in declared_names:
                continue
            outcome = self._fail(
                req,
                runtime,
                name=name,
                action=self._action_for(name, specified=False),
                rule="Unspecified",
                details=f"Unspecified header {_header_as_sent(name)} is not allowed.",
            )
            if outcome is not None:
                return outcome
        return None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        if not req.in_outbound:
            return None
        operation = _operation_request_metadata(req, runtime)
        response = _declared_response(operation, req.response_status_code)
        declared = list(getattr(response, "headers", []) or [])
        declared_names = {header.name.casefold() for header in declared}
        headers = req.response_headers or {}
        declared_outcome = self._check_declared_headers(req, runtime, declared, headers)
        if declared_outcome is not None:
            return declared_outcome
        return self._check_unspecified_headers(req, runtime, headers, declared_names)


def _parse_validate_content(el: Element) -> ValidateContent:
    _reject_unknown_attributes(
        el,
        {"id", "unspecified-content-type-action", "max-size", "size-exceeded-action", "errors-variable-name"},
        "validate-content",
    )
    max_size_raw = _required_attr(el, "max-size", "validate-content").strip()
    content_types: list[ValidateContentType] = []
    for child in el.findall("content"):
        _reject_unknown_attributes(
            child,
            {
                "type",
                "validate-as",
                "schema-id",
                "schema-ref",
                "action",
                "allow-additional-properties",
                "case-insensitive-property-names",
            },
            "validate-content content",
        )
        content_type = (child.attrib.get("type") or "").strip()
        validate_as = (child.attrib.get("validate-as") or "json").strip().lower()
        if validate_as != "json":
            raise HTTPException(status_code=500, detail=f"Unsupported validate-as: {validate_as}")
        content_types.append(
            ValidateContentType(
                content_type=content_type or None,
                validate_as=validate_as,
                action=_validation_action(child.attrib.get("action"), default="prevent"),
                schema_id=(child.attrib.get("schema-id") or "").strip() or None,
                schema_ref=(child.attrib.get("schema-ref") or "").strip() or None,
                allow_additional_properties=_boolean_attribute(
                    child.attrib.get("allow-additional-properties"),
                    name="allow-additional-properties",
                ),
                case_insensitive_property_names=(
                    _boolean_attribute(
                        child.attrib.get("case-insensitive-property-names"),
                        name="case-insensitive-property-names",
                    )
                    or False
                ),
            )
        )
    map_el = el.find("content-type-map")
    content_type_map = None
    if map_el is not None:
        _reject_unknown_attributes(
            map_el,
            {"any-content-type-value", "missing-content-type-value"},
            "validate-content content-type-map",
        )
        mappings: list[tuple[str | None, str, str | None]] = []
        for child in map_el.findall("type"):
            _reject_unknown_attributes(child, {"from", "when", "to"}, "validate-content content-type-map type")
            source = (child.attrib.get("from") or "").strip() or None
            condition = (child.attrib.get("when") or "").strip() or None
            target = (child.attrib.get("to") or "").strip()
            if (source is None) == (condition is None) or not target:
                raise HTTPException(
                    status_code=500,
                    detail="validate-content content-type-map type requires exactly one of from or when and to",
                )
            mappings.append((source, target, condition))
        content_type_map = ContentTypeMap(
            any_content_type_value=(map_el.attrib.get("any-content-type-value") or "").strip() or None,
            missing_content_type_value=(map_el.attrib.get("missing-content-type-value") or "").strip() or None,
            types=tuple(mappings),
        )
    return ValidateContent(
        unspecified_content_type_action=_validation_action(
            _required_attr(el, "unspecified-content-type-action", "validate-content"), default="ignore"
        ),
        max_size=int(max_size_raw),
        size_exceeded_action=_validation_action(
            _required_attr(el, "size-exceeded-action", "validate-content"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        content_types=tuple(content_types),
        content_type_map=content_type_map,
    )


def _parse_validate_parameters(el: Element) -> ValidateParameters:
    _reject_unknown_attributes(
        el,
        {"id", "specified-parameter-action", "unspecified-parameter-action", "errors-variable-name"},
        "validate-parameters",
    )
    headers_el = el.find("headers")
    query_el = el.find("query")
    path_el = el.find("path")

    def _child_action(child: Element | None, attr: str) -> str | None:
        if child is None or child.attrib.get(attr) is None:
            return None
        return _validation_action(child.attrib.get(attr), default="ignore")

    def _overrides(child: Element | None, kind: str) -> list[tuple[str, str, str]]:
        if child is None:
            return []
        allowed = {"specified-parameter-action", "unspecified-parameter-action"}
        if kind == "path":
            allowed = {"specified-parameter-action"}
        _reject_unknown_attributes(child, allowed, f"validate-parameters {kind}")
        overrides = []
        for parameter in child.findall("parameter"):
            _reject_unknown_attributes(parameter, {"name", "action"}, f"validate-parameters {kind} parameter")
            name = _required_attr(parameter, "name", f"validate-parameters {kind} parameter").strip()
            action = _validation_action(
                _required_attr(parameter, "action", f"validate-parameters {kind} parameter"), default="ignore"
            )
            overrides.append((kind, name.casefold() if kind == "header" else name, action))
        return overrides

    return ValidateParameters(
        specified_parameter_action=_validation_action(
            _required_attr(el, "specified-parameter-action", "validate-parameters"), default="ignore"
        ),
        unspecified_parameter_action=_validation_action(
            _required_attr(el, "unspecified-parameter-action", "validate-parameters"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        headers_specified_action=_child_action(headers_el, "specified-parameter-action"),
        headers_unspecified_action=_child_action(headers_el, "unspecified-parameter-action"),
        query_specified_action=_child_action(query_el, "specified-parameter-action"),
        query_unspecified_action=_child_action(query_el, "unspecified-parameter-action"),
        path_specified_action=_child_action(path_el, "specified-parameter-action"),
        overrides=tuple(_overrides(headers_el, "header") + _overrides(query_el, "query") + _overrides(path_el, "path")),
    )


def _parse_validate_status_code(el: Element) -> ValidateStatusCode:
    _reject_unknown_attributes(
        el,
        {"id", "unspecified-status-code-action", "errors-variable-name"},
        "validate-status-code",
    )
    status_codes: list[tuple[int, str]] = []
    for child in el.findall("status-code"):
        _reject_unknown_attributes(child, {"code", "action"}, "validate-status-code status-code")
        code_raw = (child.attrib.get("code") or "").strip()
        if not code_raw:
            raise HTTPException(status_code=500, detail="validate-status-code status-code element missing code")
        status_codes.append(
            (
                int(code_raw),
                _validation_action(
                    _required_attr(child, "action", "validate-status-code status-code"), default="ignore"
                ),
            )
        )
    return ValidateStatusCode(
        unspecified_status_code_action=_validation_action(
            _required_attr(el, "unspecified-status-code-action", "validate-status-code"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        status_codes=tuple(status_codes),
    )


def _parse_validate_headers(el: Element) -> ValidateHeaders:
    _reject_unknown_attributes(
        el,
        {"id", "specified-header-action", "unspecified-header-action", "errors-variable-name"},
        "validate-headers",
    )
    overrides: list[tuple[str, str]] = []
    for child in el.findall("header"):
        _reject_unknown_attributes(child, {"name", "action"}, "validate-headers header")
        name = _required_attr(child, "name", "validate-headers header").strip()
        action = _validation_action(_required_attr(child, "action", "validate-headers header"), default="ignore")
        overrides.append((name.casefold(), action))
    return ValidateHeaders(
        specified_header_action=_validation_action(
            _required_attr(el, "specified-header-action", "validate-headers"), default="ignore"
        ),
        unspecified_header_action=_validation_action(
            _required_attr(el, "unspecified-header-action", "validate-headers"), default="ignore"
        ),
        errors_variable_name=el.attrib.get("errors-variable-name"),
        overrides=tuple(overrides),
    )
