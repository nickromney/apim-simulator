"""Operation metadata and JSON schemas.

Finding the schema an operation declares, checking a value against it, saying
where in the body a violation is, and making a sample from it. The validation
policies and mock-response read this.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft4Validator, FormatChecker, SchemaError

from app.policy_model import PolicyRequest, PolicyRuntime


def _declared_response(operation: Any, status_code: int | None) -> Any | None:
    responses = list(getattr(operation, "responses", []) or [])
    return next(
        (item for item in responses if item.status_code == status_code),
        next((item for item in responses if item.status_code == "default"), None),
    )


def _schema_definition(schema: Any, schema_id: str) -> Any | None:
    definitions = getattr(schema, "definitions", {})
    if schema_id in definitions:
        return definitions[schema_id]
    components = getattr(schema, "components", {})
    component_schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
    return component_schemas.get(schema_id)


def _schema_composite_sample(schema: dict[str, Any], definitions: dict[str, Any], seen: set[str]) -> Any | None:
    for key in ("oneOf", "anyOf", "allOf"):
        options = schema.get(key)
        if isinstance(options, list) and options:
            return _schema_sample(options[0], definitions, seen)
    enum = schema.get("enum")
    return enum[0] if isinstance(enum, list) and enum else None


def _schema_structured_sample(schema: dict[str, Any], definitions: dict[str, Any], seen: set[str]) -> Any | None:
    schema_type = schema.get("type")
    if schema_type == "object" or "properties" in schema:
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            return {}
        return {name: _schema_sample(value, definitions, seen) for name, value in properties.items()}
    if schema_type == "array":
        item = _schema_sample(schema.get("items", {}), definitions, seen)
        return [] if item is None else [item]
    return None


def _schema_scalar_sample(schema_type: Any) -> Any | None:
    return {
        "string": "",
        "integer": 0,
        "number": 0,
        "boolean": False,
    }.get(schema_type)


def _schema_sample(schema: Any, definitions: dict[str, Any], seen: set[str]) -> Any | None:
    """Generate a sample for the simple JSON Schema shapes modeled locally.

    APIM supports richer schema dialects and XML representations. The local
    adaptation handles simple JSON object/array/scalar schemas; unsupported
    constructs produce no body.
    """
    if not isinstance(schema, dict):
        return None
    if "example" in schema:
        return schema["example"]
    if "default" in schema:
        return schema["default"]
    if "$ref" in schema:
        reference = str(schema["$ref"]).rsplit("/", 1)[-1]
        if reference in seen:
            return None
        return _schema_sample(definitions.get(reference), definitions, seen | {reference})
    composite = _schema_composite_sample(schema, definitions, seen)
    if composite is not None:
        return composite
    structured = _schema_structured_sample(schema, definitions, seen)
    return structured if structured is not None else _schema_scalar_sample(schema.get("type"))


def _operation_request_metadata(req: PolicyRequest, runtime: PolicyRuntime | None) -> Any:
    if runtime is None or runtime.gateway_config is None:
        return None
    api = runtime.gateway_config.apis.get(str(req.variables.get("api_id") or ""))
    if api is None:
        return None
    operation = api.operations.get(str(req.variables.get("operation_id") or ""))
    if operation is None:
        return None
    return operation


@dataclass(frozen=True)
class _SchemaResolution:
    schema: dict[str, Any] | None
    definition_name: str
    error_rule: str | None = None
    error_details: str | None = None
    error_type: str | None = None


def _json_schema_document(api_schema: Any) -> dict[str, Any] | None:
    raw = getattr(api_schema, "value", None)
    if raw:
        try:
            value = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None
    definitions = getattr(api_schema, "definitions", {})
    components = getattr(api_schema, "components", {})
    if definitions or components:
        return {"definitions": definitions, "components": components}
    return None


def _schema_map(document: dict[str, Any], api_schema: Any) -> dict[str, Any]:
    definitions = document.get("definitions")
    if not isinstance(definitions, dict):
        definitions = getattr(api_schema, "definitions", {})
    components = document.get("components")
    component_schemas = components.get("schemas", {}) if isinstance(components, dict) else {}
    if not isinstance(component_schemas, dict):
        component_schemas = {}
    return {**(definitions if isinstance(definitions, dict) else {}), **component_schemas}


def _json_pointer(document: Any, reference: str) -> Any | None:
    if reference == "#":
        return document
    if not reference.startswith("#/"):
        return None
    current = document
    for token in reference[2:].split("/"):
        if not isinstance(current, dict):
            return None
        current = current.get(token.replace("~1", "/").replace("~0", "~"))
    return current


def _schema_node_from_document(document: dict[str, Any], api_schema: Any, *, wanted: str | None) -> _SchemaResolution:
    definitions = _schema_map(document, api_schema)

    def with_registry(node: dict[str, Any]) -> dict[str, Any]:
        return {
            **node,
            **{key: document[key] for key in ("definitions", "components") if key in document},
        }

    if wanted and wanted in definitions and isinstance(definitions[wanted], dict):
        return _SchemaResolution(with_registry(definitions[wanted]), wanted)
    if wanted and definitions:
        return _SchemaResolution(
            None,
            wanted,
            error_rule="MissingDefinition",
            error_details=f"API's schema does not contain definition {wanted}.",
        )
    if definitions:
        name, node = next(iter(definitions.items()))
        if isinstance(node, dict):
            return _SchemaResolution(with_registry(node), str(name))
    schema_keywords = {"type", "properties", "$ref", "allOf", "anyOf", "oneOf", "enum"}
    if schema_keywords.intersection(document):
        return _SchemaResolution(document, wanted or "root")
    return _SchemaResolution(None, wanted or "", error_details="API's schema does not specify definitions.")


def _resolve_schema_node(
    api_schema: Any,
    *,
    schema_id: str | None,
    schema_ref: str | None,
    definition_name: str | None,
) -> _SchemaResolution:
    document = _json_schema_document(api_schema)
    wanted = definition_name or schema_id
    if document is None:
        return _SchemaResolution(
            None,
            wanted or "",
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    if schema_ref:
        node = _json_pointer(document, schema_ref)
        return (
            _SchemaResolution(
                {
                    **node,
                    **{key: document[key] for key in ("definitions", "components") if key in document},
                },
                schema_ref,
            )
            if isinstance(node, dict)
            else _SchemaResolution(
                None,
                schema_ref,
                error_rule="MissingDefinition",
                error_details=f"API's schema does not contain definition {schema_ref}.",
            )
        )
    return _schema_node_from_document(document, api_schema, wanted=wanted)


def _global_schema_resolution(schema: Any, *, schema_id: str, schema_ref: str | None) -> _SchemaResolution:
    """A service-level schema is one whole document; schema-ref may point inside it."""
    document = _json_schema_document(schema)
    if document is None:
        return _SchemaResolution(
            None,
            schema_id,
            error_details=f"Schema {schema_id} does not exist or it could not be resolved.",
            error_type="Schema",
        )
    if schema_ref:
        return _resolve_schema_node(schema, schema_id=schema_id, schema_ref=schema_ref, definition_name=None)
    return _SchemaResolution(document, schema_id)


def _operation_representation(req: PolicyRequest, runtime: PolicyRuntime | None, content_type: str) -> Any | None:
    operation = _operation_request_metadata(req, runtime)
    if operation is None:
        return None
    if req.in_outbound:
        response = _declared_response(operation, req.response_status_code)
        representations = getattr(response, "representations", []) if response is not None else []
    else:
        request = getattr(operation, "request", None)
        representations = getattr(request, "representations", []) if request is not None else []
    return next(
        (item for item in representations if item.content_type.casefold() == content_type.casefold()),
        None,
    )


def _content_schema(
    req: PolicyRequest,
    runtime: PolicyRuntime | None,
    *,
    content_type: str,
    schema_id: str | None,
    schema_ref: str | None,
) -> _SchemaResolution | None:
    if runtime is None or runtime.gateway_config is None:
        return None
    # schema-id names a schema added to the service (APIM's /schemas); API
    # schemas with the same ID remain a local fallback.
    global_schema = runtime.gateway_config.global_schemas.get(schema_id) if schema_id else None
    if global_schema is not None:
        return _global_schema_resolution(global_schema, schema_id=str(schema_id), schema_ref=schema_ref)
    api = runtime.gateway_config.apis.get(str(req.variables.get("api_id") or ""))
    if api is None:
        return None
    return _api_content_schema(req, runtime, api, content_type=content_type, schema_id=schema_id, schema_ref=schema_ref)


def _api_content_schema(
    req: PolicyRequest,
    runtime: PolicyRuntime,
    api: Any,
    *,
    content_type: str,
    schema_id: str | None,
    schema_ref: str | None,
) -> _SchemaResolution:
    """Resolve the schema from the API definition: named schema, then the operation's representation."""
    representation = _operation_representation(req, runtime, content_type)
    selected_id = schema_id or getattr(representation, "schema_id", None)
    type_name = getattr(representation, "type_name", None)
    if selected_id is None and type_name is None and representation is None:
        return _SchemaResolution(
            None,
            content_type,
            error_rule="MissingDefinition",
            error_details=(
                f"API's schema does not contain definition {content_type}, which is associated with the content type "
                f"{content_type}."
            ),
        )
    if selected_id is None:
        selected_id = next(
            (
                key
                for key, value in api.schemas.items()
                if getattr(value, "content_type", "").casefold() == content_type.casefold()
            ),
            None,
        )
    if not api.schemas:
        return _SchemaResolution(
            None,
            selected_id or type_name or "",
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    if selected_id is None:
        return _SchemaResolution(
            None,
            type_name or content_type,
            error_rule="MissingDefinition",
            error_details=(
                f"API's schema does not contain definition {type_name or content_type}, which is associated with the "
                f"content type {content_type}."
            ),
        )
    api_schema = api.schemas.get(selected_id)
    if api_schema is None:
        return _SchemaResolution(
            None,
            selected_id,
            error_details="API's schema does not exist or it could not be resolved.",
            error_type="ApiSchema",
        )
    return _resolve_schema_node(
        api_schema,
        schema_id=selected_id,
        schema_ref=schema_ref,
        definition_name=type_name,
    )


def _normalise_schema_object(
    value: dict[str, Any], *, allow_additional: bool | None, case_insensitive: bool
) -> dict[str, Any]:
    out = {
        key: _normalise_json_schema(item, allow_additional=allow_additional, case_insensitive=case_insensitive)
        for key, item in value.items()
    }
    if case_insensitive and isinstance(out.get("properties"), dict):
        out["properties"] = {str(name).casefold(): schema for name, schema in out["properties"].items()}
        if isinstance(out.get("required"), list):
            out["required"] = [str(name).casefold() for name in out["required"]]
    if allow_additional is not None and (
        "additionalProperties" in out
        or "properties" in out
        or "patternProperties" in out
        or out.get("type") == "object"
    ):
        out["additionalProperties"] = allow_additional
    if out.get("nullable") is True:
        out.pop("nullable", None)
        schema_type = out.get("type")
        if isinstance(schema_type, str):
            out["type"] = [schema_type, "null"]
        elif "type" not in out:
            out["anyOf"] = [{"type": "null"}, dict(out)]
    return out


def _normalise_json_schema(value: Any, *, allow_additional: bool | None, case_insensitive: bool) -> Any:
    if isinstance(value, list):
        return [
            _normalise_json_schema(item, allow_additional=allow_additional, case_insensitive=case_insensitive)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    return _normalise_schema_object(
        value,
        allow_additional=allow_additional,
        case_insensitive=case_insensitive,
    )


def _normalise_json_value(value: Any, *, case_insensitive: bool) -> Any:
    if isinstance(value, list):
        return [_normalise_json_value(item, case_insensitive=case_insensitive) for item in value]
    if not isinstance(value, dict):
        return value
    return {
        (key.casefold() if case_insensitive else key): _normalise_json_value(item, case_insensitive=case_insensitive)
        for key, item in value.items()
    }


@dataclass(frozen=True)
class SchemaViolation:
    message: str
    path: tuple[Any, ...] = ()


def _first_schema_error(schema: dict[str, Any], value: Any) -> SchemaViolation | None:
    try:
        validator = Draft4Validator(schema, format_checker=FormatChecker())
        error = next(iter(sorted(validator.iter_errors(value), key=lambda item: list(item.path))), None)
    except SchemaError as exc:
        return SchemaViolation(f"schema is invalid: {exc.message}")
    return SchemaViolation(error.message, tuple(error.path)) if error is not None else None


_JSON_DECODER = json.JSONDecoder()


def _skip_json_whitespace(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _json_object_member(text: str, index: int, key: str, case_insensitive: bool) -> int | None:
    """Index of the value for `key` in the object starting at `index`, if present."""
    index = _skip_json_whitespace(text, index + 1)
    while index < len(text) and text[index] == '"':
        name, index = json.decoder.scanstring(text, index + 1)  # ty: ignore[missing-attribute]  # typeshed omits json.decoder.scanstring
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
        matches = name.casefold() == str(key).casefold() if case_insensitive else name == key
        if matches:
            return index
        _, index = _JSON_DECODER.raw_decode(text, index)
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
    return None


def _json_array_item(text: str, index: int, position: int) -> int | None:
    """Index of item `position` in the array starting at `index`, if present."""
    index = _skip_json_whitespace(text, index + 1)
    for _ in range(position):
        if index >= len(text) or text[index] == "]":
            return None
        _, index = _JSON_DECODER.raw_decode(text, index)
        index = _skip_json_whitespace(text, _skip_json_whitespace(text, index) + 1)
    return index if index < len(text) and text[index] != "]" else None


def _json_value_index(text: str, path: tuple[Any, ...], case_insensitive: bool) -> int:
    """Where the value at `path` starts in the JSON text; the root when it can't be found."""
    index = _skip_json_whitespace(text, 0)
    for step in path:
        if index >= len(text):
            return 0
        found = (
            _json_array_item(text, index, step)
            if isinstance(step, int) and text[index] == "["
            else _json_object_member(text, index, step, case_insensitive)
            if text[index] == "{"
            else None
        )
        if found is None:
            return index
        index = found
    return index


def _json_line_position(text: str, path: tuple[Any, ...], case_insensitive: bool = False) -> tuple[int, int]:
    """1-based line and column of the value the schema rejected."""
    index = _json_value_index(text, path, case_insensitive)
    line = text.count("\n", 0, index) + 1
    return line, index - (text.rfind("\n", 0, index) + 1) + 1


def _validation_message(error: SchemaViolation, position: tuple[int, int] = (1, 1)) -> str:
    # Learn documents the Message, LineNumber and LinePosition placeholders but
    # not APIM's exact .NET validator messages or position convention. Bodies
    # report the line and column where the rejected value starts; a parameter
    # or header value is a single value, so it starts at line 1, column 1.
    line, column = position
    return f"{error.message} Line: {line}, Position: {column}"
