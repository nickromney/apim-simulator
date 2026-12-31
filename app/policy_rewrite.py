"""The policies that change the message.

set-header, set-query-parameter, set-body, set-variable and rewrite-uri, with
their parsers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from xml.etree.ElementTree import Element, tostring

from fastapi import HTTPException

from app import liquid_template, trace_entries
from app.apim_expr import is_apim_expression
from app.policy_errors import GatewayFailure
from app.policy_model import (
    MultiValueMap,
    PolicyNode,
    PolicyRequest,
    PolicyRuntime,
    ResponseSpec,
    blank_header_value,
)
from app.policy_values import (
    _policy_value_or_empty,
    _policy_values,
    _record_entry,
    _record_expression,
    _record_step,
    _record_variable_write,
    _reject_unknown_attributes,
    _stringify_policy_value,
    evaluate_policy_value,
    render_policy_value,
)

_SET_HEADER_ACTIONS = {"override", "skip", "append", "delete"}


_IMMUTABLE_HEADERS = {"connection", "content-length", "keep-alive", "transfer-encoding"}
# Names a live gateway refused to save in set-header (2026-12-11); Host, Date, Via, Expect and
# X-Forwarded-For were accepted.
_REFUSED_AT_SAVE = frozenset({"connection", "content-length", "transfer-encoding"})


def _render_exists_action(value: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> str:
    action = render_policy_value(value or "override", req, runtime).lower()
    if action not in _SET_HEADER_ACTIONS:
        raise HTTPException(status_code=500, detail=f"unsupported exists-action: {action}")
    return action


def _protected_header_action(req: PolicyRequest, name: str, action: str) -> bool:
    # Learn specifies these mutation limitations, but not whether a forbidden
    # mutation is ignored or raises; preserve the existing header locally.
    lowered = name.lower()
    if lowered in _IMMUTABLE_HEADERS:
        return True
    # A live gateway removed Server when outbound deleted it (2026-12-11).
    return action == "delete" and lowered == "x-forwarded-for"


def _sync_expression_header(req: PolicyRequest, name: str, values: list[str] | None) -> None:
    expression_headers = req.variables.get("_request_headers")
    if not isinstance(expression_headers, MultiValueMap) or expression_headers is req.headers:
        return
    # A value a policy set is read back whole (a live gateway, 2026-12-18).
    set_by_policy = req.variables.setdefault("_policy_set_headers", set())
    if values is None:
        expression_headers.pop(name, None)
        set_by_policy.discard(name.lower())
    else:
        set_by_policy.add(name.lower())
        expression_headers.set_list(name, values)
        # A name a policy brings in is shown as the policy spells it (a live gateway, 2026-12-17).
        req.variables.setdefault("_caller_header_spellings", {}).setdefault(name.lower(), name)


def _unusable_header_value(value: str) -> str | None:
    """What the gateway says of a value no header can hold, by .NET's check of each character's low byte.

    A value of whitespace alone was not checked (a live gateway, 2026-12-18).
    """
    if blank_header_value(value):
        return None
    # An ASCII character is its own low byte.
    low_bytes = value if value.isascii() else "".join(chr(ord(character) & 0xFF) for character in value)
    folded = _FOLDED_LINE.sub("", low_bytes)
    if "\r" in folded or "\n" in folded:
        return "Specified value has invalid CRLF characters."
    if _CONTROL_CHARACTER.search(folded):
        return "Specified value has invalid Control characters."
    return None


_FOLDED_LINE = re.compile(r"\r\n(?=[ \t])")
# Below a space other than tab, or DEL.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")


def _checked_header_value(value: str) -> str:
    if problem := _unusable_header_value(value):
        raise GatewayFailure(f"Expression value is invalid. {problem}", reason="ExpressionValueValidationFailure")
    return value


@dataclass(frozen=True)
class SetHeader(PolicyNode):
    name: str
    value: str
    exists_action: str = "override"
    values: tuple[str, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        key = render_policy_value(self.name, req, runtime).strip()
        action = _render_exists_action(self.exists_action, req, runtime)
        rendered_values = tuple(
            _checked_header_value(render_policy_value(value, req, runtime)) for value in (self.values or (self.value,))
        )
        if action == "delete":
            if _protected_header_action(req, key, action):
                return None
            req.headers.pop(key, None)
            _sync_expression_header(req, key, None)
            _record_step(runtime, "set-header", {"name": key, "action": "delete"})
            return None

        if action == "skip" and req.headers.get_list(key) is not None:
            _record_step(runtime, "set-header", {"name": key, "action": "skip"})
            return None

        if _protected_header_action(req, key, action):
            return None
        if action == "append" and req.headers.get_list(key) is not None:
            values = req.headers.get_list(key, []) + list(rendered_values)
            req.headers.set_list(key, values)
        else:
            values = list(rendered_values)
            req.headers.set_list(key, values)
        _sync_expression_header(req, key, values)

        _record_step(runtime, "set-header", {"name": key, "action": action, "value": ",".join(rendered_values)})
        if action == "override" and len(rendered_values) == 1:
            _record_expression(runtime, req, "set-header", (self.values or (self.value,))[0], rendered_values[0])
            _record_entry(runtime, req, "set-header", trace_entries.header_assigned(key, rendered_values[0]))
        return None


_REWRITE_URI_PARAMETER = re.compile(r"\{(\*?[^{}]+)\}")


def _rewrite_uri_target(template: str, req: PolicyRequest) -> tuple[str, list[tuple[str, str]]]:
    parsed = urlsplit(template)
    matched = {str(name): str(value) for name, value in req.variables.get("_matched_parameters", {}).items()}
    missing: set[str] = set()

    def replace_parameter(match: re.Match[str]) -> str:
        name = match.group(1).removeprefix("*")
        if name not in matched:
            missing.add(name)
            return match.group(0)
        return matched[name]

    path = _REWRITE_URI_PARAMETER.sub(replace_parameter, parsed.path or "/")
    query = [
        (_REWRITE_URI_PARAMETER.sub(replace_parameter, name), _REWRITE_URI_PARAMETER.sub(replace_parameter, value))
        for name, value in parse_qsl(parsed.query, keep_blank_values=True)
    ]
    if missing:
        # The policy reference says extra template path parameters cannot be
        # added, but does not define the gateway's exact configuration/runtime
        # error for an unmatched placeholder.
        names = ", ".join(sorted(missing))
        raise HTTPException(status_code=500, detail=f"rewrite-uri unmatched template parameter: {names}")
    return path, query


def _rewrite_uri_copies_unmatched(value: str, req: PolicyRequest, runtime: PolicyRuntime | None) -> bool:
    rendered = render_policy_value(value, req, runtime).strip().lower()
    if rendered not in {"true", "false"}:
        raise HTTPException(status_code=500, detail="rewrite-uri copy-unmatched-params must be true or false")
    return rendered == "true"


@dataclass(frozen=True)
class RewriteUri(PolicyNode):
    template: str
    copy_unmatched_params: str = "true"

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        rendered = render_policy_value(self.template, req, runtime)
        req.path, template_query = _rewrite_uri_target(rendered, req)
        original_query = req.query.as_dict_lists()
        req.query.clear()
        for name, value in template_query:
            req.query.set_list(name, req.query.get_list(name, []) + [value])
        if _rewrite_uri_copies_unmatched(self.copy_unmatched_params, req, runtime):
            matched_names = {str(name).casefold() for name in req.variables.get("_matched_query_parameters", set())}
            # A caller's parameter with a name the template also sets was dropped on a live gateway (2026-12-11).
            template_names = {name for name, _ in template_query}
            for name, values in original_query.items():
                if name.casefold() in matched_names or name in template_names:
                    continue
                req.query.set_list(name, req.query.get_list(name, []) + list(values))
        req.variables["_rewrite_uri_applied"] = True
        _record_step(runtime, "rewrite-uri", {"path": req.path})
        return None


@dataclass(frozen=True)
class SetVariable(PolicyNode):
    name: str
    value: str

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        rendered = evaluate_policy_value(self.value, req, runtime)
        req.policy_variables[self.name] = rendered
        _record_variable_write(runtime, self.name, rendered, "set-variable")
        if isinstance(rendered, str):
            _record_expression(runtime, req, "set-variable", self.value, rendered)
            _record_entry(runtime, req, "set-variable", trace_entries.variable_set(self.name, rendered))
        return None


@dataclass(frozen=True)
class SetQueryParameter(PolicyNode):
    name: str
    value: str
    exists_action: str = "override"
    values: tuple[str, ...] = ()

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        key = render_policy_value(self.name, req, runtime).strip()
        action = _render_exists_action(self.exists_action, req, runtime)
        rendered_values = tuple(render_policy_value(value, req, runtime) for value in (self.values or (self.value,)))
        # A value this policy writes is sent encoded afresh, even one equal to what the caller wrote (2026-12-11).
        req.variables.setdefault("_query_pairs_set_by_policy", set()).update((key, value) for value in rendered_values)
        if action == "delete":
            req.query.pop(key, None)
            _record_step(runtime, "set-query-parameter", {"name": key, "action": "delete"})
            return None

        if action == "skip" and req.query.get_list(key) is not None:
            _record_step(runtime, "set-query-parameter", {"name": key, "action": "skip"})
            return None

        if action == "append" and req.query.get_list(key) is not None:
            req.query.set_list(key, req.query.get_list(key, []) + list(rendered_values))
        else:
            req.query.set_list(key, list(rendered_values))

        _record_step(
            runtime, "set-query-parameter", {"name": key, "action": action, "value": ",".join(rendered_values)}
        )
        return None


@dataclass(frozen=True)
class SetBody(PolicyNode):
    value: str
    # The parsed template of `template="liquid"`; see app/liquid_template.py.
    liquid: tuple[Any, ...] | None = None

    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        # https://learn.microsoft.com/en-us/azure/api-management/set-body-policy
        # In the outbound section set-body sets the response body.
        if self.liquid is not None:
            body = self._render_liquid(req).encode("utf-8")
        else:
            body = render_policy_value(self.value, req, runtime).encode("utf-8")
        if req.section in {"outbound", "on-error"}:
            req.response_body = body
        else:
            req.body = body
        _record_step(runtime, "set-body", {"length": len(body)})
        _record_entry(runtime, req, "set-body", trace_entries.BODY_SET)
        return None

    def _render_liquid(self, req: PolicyRequest) -> str:
        from app.apim_expr import build_expression_context

        response = req.section in {"outbound", "on-error"}
        if response:
            headers = {key.lower(): value for key, value in (req.response_headers or {}).items()}
            source = req.response_body
        else:
            headers = {key.lower(): value for key, value in req.headers.items()}
            source = req.body
        context = build_expression_context(req)
        variables = {
            "body": liquid_template.body_value(source, str(headers.get("content-type") or "")),
            # Only the message: a live gateway rendered context.Api.Name and context.Operation.Name empty.
            "context": {"Request": context.Request, "Response": context.Response},
        }
        return liquid_template.render(list(self.liquid or ()), variables, _stringify_policy_value)


def _parse_exists_action(el: Element, policy_name: str) -> str:
    action = el.attrib.get("exists-action", "override").strip()
    if not is_apim_expression(action) and action.lower() not in _SET_HEADER_ACTIONS:
        # Learn lists the allowed values but not the configuration-error
        # status or message for an invalid value.
        raise HTTPException(status_code=500, detail=f"{policy_name} unsupported exists-action: {action}")
    return action


def _parse_set_header(el: Element) -> SetHeader:
    name = el.attrib.get("name")
    if not name:
        raise HTTPException(status_code=500, detail="set-header missing name")
    if name.strip().lower() in _REFUSED_AT_SAVE:
        raise HTTPException(
            status_code=500,
            detail="Error in element 'set-header': Header name is invalid or restricted from modification.",
        )
    exists_action = _parse_exists_action(el, "set-header")
    values = _policy_values(el)
    for value in values:
        if not is_apim_expression(value) and (problem := _unusable_header_value(value)):
            raise HTTPException(status_code=500, detail=f"Error in element 'set-header': {problem}")
    return SetHeader(name=name.strip(), value=values[0], exists_action=exists_action, values=values)


def _parse_set_variable(el: Element) -> SetVariable:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="set-variable missing name")
    if "value" not in el.attrib:
        raise HTTPException(status_code=500, detail="set-variable requires value")
    return SetVariable(name=name, value=_policy_value_or_empty(el))


def _parse_set_query_parameter(el: Element) -> SetQueryParameter:
    name = (el.attrib.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=500, detail="set-query-parameter missing name")
    exists_action = _parse_exists_action(el, "set-query-parameter")
    values = _policy_values(el)
    return SetQueryParameter(name=name, value=values[0], exists_action=exists_action, values=values)


def _parse_set_body(el: Element) -> SetBody:
    template = (el.attrib.get("template") or "").strip()
    if template and template.lower() != "liquid":
        raise HTTPException(status_code=500, detail=f"set-body template {template} is unsupported")
    for attribute in ("xsi-nil", "parse-date"):
        if attribute in el.attrib:
            raise HTTPException(status_code=500, detail=f"set-body {attribute} is unsupported")
    value = _policy_value_or_empty(el)
    if not template:
        return SetBody(value=value)
    if len(el):
        # A template of markup, such as `<r><a>{{body.r.a}}</a></r>`, is its inner XML.
        value = (el.text or "") + "".join(tostring(child, encoding="unicode") for child in el)
    try:
        nodes = liquid_template.parse(value)
    except liquid_template.LiquidError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return SetBody(value=value, liquid=tuple(nodes))


def _parse_rewrite_uri(el: Element) -> RewriteUri:
    _reject_unknown_attributes(el, {"id", "template", "copy-unmatched-params"}, "rewrite-uri")
    template = el.attrib.get("template")
    if not template:
        raise HTTPException(status_code=500, detail="rewrite-uri missing template")
    stripped_template = template.strip()
    has_expression = "@(" in stripped_template or "@{" in stripped_template
    if has_expression and not is_apim_expression(stripped_template):
        raise HTTPException(status_code=500, detail="rewrite-uri template must be a complete policy expression")
    if is_apim_expression(stripped_template) and not stripped_template.endswith((")", "}")):
        raise HTTPException(status_code=500, detail="rewrite-uri template must be a complete policy expression")
    copy_unmatched_params = el.attrib.get("copy-unmatched-params", "true").strip()
    if not is_apim_expression(copy_unmatched_params) and copy_unmatched_params.lower() not in {"true", "false"}:
        # Learn defines the accepted values but not the policy-validation
        # status or message for an invalid value.
        raise HTTPException(status_code=500, detail="rewrite-uri copy-unmatched-params must be true or false")
    return RewriteUri(template=template, copy_unmatched_params=copy_unmatched_params)
